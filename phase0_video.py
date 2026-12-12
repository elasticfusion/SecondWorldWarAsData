#!/usr/bin/env python3
"""Phase 0 (video): transcribe a video + identify speakers -> chapter-structure
markdown, so video joins the same parse -> extract -> enrich lifecycle as every
other source.

Runs in the SEPARATE video container (Dockerfile.video: ffmpeg + these modules),
demand-launched by the trigger with the target key in VIDEO_KEY (never a standing
service). Pipeline:

  1. download VIDEO_KEY from S3 (the SOURCE OF TRUTH — retained for re-processing)
  2. ffmpeg: extract audio (for STT) + sample frames at speaker boundaries
  3. GrokTranscriber (STT, diarized) -> timecoded TranscriptSegments
  4. build the tiered candidate roster (video_roster / 9c)
  5. perceive each segment's frame (video_perception / 9b: caption + headshot)
  6. resolve speakers deterministically (speaker_id / 9a: caption-primary,
     headshot review-gated, narrator role, cross-signal agreement)
  7. render transcript markdown with RESOLVED names + roles + provenance
     (source_video_key + speaker_id_version) -> contentrepository/{book}/chapter1/
     chapter1-{meta.yaml,content.md} (mirrors ocr_merge / phase0_convert) -> parse

The heavy externals (ffmpeg, Grok STT/vision, roster HTTP) are injected/guarded
so the orchestration is unit-testable without binaries or network.
"""

from __future__ import annotations

import logging
import os
import subprocess  # nosec B404 - trusted, code-constructed ffmpeg command
import sys
import tempfile
from pathlib import Path
from typing import List, Optional

import boto3


from src.ingestion.book_slug import book_slug

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
logger = logging.getLogger("phase0_video")

REGION = os.getenv("AWS_DEFAULT_REGION", "us-east-1")
BUCKET = os.getenv("S3_BUCKET", "")
SPEAKER_ID_VERSION = "1"  # bump when the vision/roster/resolver logic changes
_VIDEO_EXTS = (".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v")


def _observe(event: str, *, loud: bool = False, **fields) -> None:
    """Emit one ``OBSERV`` line (mirrors phase0_convert.py). Fail-safe: never
    raises into the phase. ``loud=True`` emits at WARNING (anomaly/empty/failure);
    otherwise INFO (a normal, non-anomalous decision)."""
    try:
        parts = " ".join(f"{k}={v}" for k, v in fields.items())
        line = f"OBSERV {event} {parts}".rstrip()
        (logger.warning if loud else logger.info)(line)
    except Exception:  # noqa: BLE001 - observability must never break the phase
        pass


def _book_from_key(key: str) -> str:
    """Converged, SAFE book slug for the source key (P1-S4/P1-C2). Delegates to
    the shared :func:`src.ingestion.book_slug.book_slug` so this task's derivation
    matches the convert / OCR-merge paths exactly."""
    return book_slug(key)


def _load_grok_key() -> None:
    """Load GROK_API_KEY into the env from Secrets Manager (SECRETS_ID) so
    GrokTranscriber + GrokVisionAnalyzer (which read GROK_API_KEY) work in the
    container. No-op if the key is already set or no SECRETS_ID is configured."""
    if os.getenv("GROK_API_KEY"):
        return
    secret_id = os.getenv("SECRETS_ID", "")
    if not secret_id:
        logger.warning("No SECRETS_ID/GROK_API_KEY — transcription will fail")
        return
    try:
        sm = boto3.client("secretsmanager", region_name=REGION)
        os.environ["GROK_API_KEY"] = sm.get_secret_value(SecretId=secret_id)[
            "SecretString"
        ]
        logger.info("Loaded GROK_API_KEY from Secrets Manager")
    except Exception as e:  # pragma: no cover
        logger.error("Failed to load GROK_API_KEY from %s: %s", secret_id, e)


def _extract_audio(video_path: str, out_wav: str) -> bool:
    """ffmpeg: extract mono 16kHz audio for STT. Returns True on success."""
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        video_path,
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-f",
        "wav",
        out_wav,
    ]
    try:
        subprocess.run(cmd, check=True, capture_output=True, timeout=3600)  # nosec B603
        return os.path.exists(out_wav) and os.path.getsize(out_wav) > 0
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        logger.error("ffmpeg audio extraction failed for %s: %s", video_path, e)
        return False


def _frame_sampler(video_path: str):
    """Return a FrameSampler (video_perception protocol) backed by ffmpeg — grabs
    one JPEG frame at a given second."""

    class _FF:
        def sample(self, video_path: str, mid_seconds: float) -> Optional[bytes]:
            fd, tmp = tempfile.mkstemp(suffix=".jpg")
            os.close(fd)
            cmd = [
                "ffmpeg",
                "-y",
                "-ss",
                str(max(0.0, mid_seconds)),
                "-i",
                video_path,
                "-frames:v",
                "1",
                "-q:v",
                "3",
                tmp,
            ]
            try:
                subprocess.run(
                    cmd, check=True, capture_output=True, timeout=120
                )  # nosec B603
                with open(tmp, "rb") as fh:
                    return fh.read()
            except Exception as e:  # pragma: no cover - env dependent
                logger.warning("frame sample @%.1fs failed: %s", mid_seconds, e)
                return None
            finally:
                if os.path.exists(tmp):
                    os.remove(tmp)

    return _FF()


def _segments_to_perception_inputs(segments) -> List[dict]:
    """Map transcript segments -> the per-segment dicts video_perception wants."""
    out = []
    for seg in segments:
        out.append(
            {
                "speaker_label": seg.speaker or "unknown",
                "timecode": seg.timecode,
                "start": float(seg.start),
                "end": float(seg.end),
                "transcript_context": seg.text[:500],
            }
        )
    return out


def process_video(key: str) -> str:
    """Transcribe + speaker-identify VIDEO_KEY, write the chapter structure.
    Returns the content output key, or "" on skip/failure (logged)."""
    if not BUCKET:
        raise RuntimeError("S3_BUCKET env var not configured")
    ext = Path(key).suffix.lower()
    if ext not in _VIDEO_EXTS:
        logger.warning("Unsupported video extension %s (%s) — skipping", ext, key)
        _observe(
            "phase0_video.file",
            loud=True,
            decision="skipped",
            reason="unsupported_ext",
            ext=ext,
            key=key,
        )
        return ""

    s3 = boto3.client("s3", region_name=REGION)
    book = _book_from_key(key)
    workdir = tempfile.mkdtemp(prefix="video-")
    local = os.path.join(workdir, "input" + ext)
    wav = os.path.join(workdir, "audio.wav")
    try:
        _load_grok_key()  # GrokTranscriber/vision read GROK_API_KEY from env
        # 1) download (source of truth stays in S3; local is a working copy)
        s3.download_file(BUCKET, key, local)

        # 2+3) audio -> transcribe (diarized)
        from src.ingestion.web_video import GrokTranscriber, render_transcript_markdown
        from src.ingestion.web_video import VideoAsset

        if not _extract_audio(local, wav):
            logger.error("No audio extracted for %s — cannot transcribe", key)
            _observe(
                "phase0_video.file",
                loud=True,
                decision="skipped",
                reason="no_audio",
                book=book,
                key=key,
            )
            return ""
        transcriber = GrokTranscriber(diarize=True)
        segments = transcriber.transcribe(wav)
        if not segments:
            logger.warning("Transcription produced no segments for %s", key)
            _observe(
                "phase0_video.file",
                loud=True,
                decision="skipped",
                reason="no_segments",
                book=book,
                key=key,
            )
            return ""

        # Detect the transcript's language NOW, before the paid roster/vision work: an
        # undetectable transcript defers the video (raises) while little has been spent.
        detected = _detect_transcript(segments)

        # 4) roster (9c) — transcript-derived + optional IMDB/Wikipedia by title
        from src.ingestion.video_roster import build_roster, WikipediaAppearanceLookup

        roster = build_roster(
            title=book.replace("_", " "),
            transcript_people=[],  # populated post-extraction in a later pass
            appearance_lookup=WikipediaAppearanceLookup(),
        )

        # 5+6) perceive frames (9b) -> resolve speakers (9a)
        from src.ingestion.video_perception import identify_speakers

        resolved = identify_speakers(
            video_path=local,
            segments=_segments_to_perception_inputs(segments),
            roster=roster,
            sampler=_frame_sampler(local),
            vision=_vision_analyzer(),
        )
        _apply_resolved_speakers(segments, resolved)

        # 7) render markdown w/ resolved names + roles + provenance -> chapter structure
        # Normalize to English FIRST, at the segment level, so timecodes + speaker
        # labels are never sent to the translator (only the spoken text is).
        # English/disabled leaves segments unchanged; a failed translation aborts (deferred).
        _translate_segments(segments, detected)
        asset = VideoAsset(
            asset_id=book,
            source_url=f"s3://{BUCKET}/{key}",
            segments=segments,
            transcription_status="complete",
            needs_review=any(r.get("needs_review") for r in resolved),
        )
        markdown = render_transcript_markdown(
            asset, title=book.replace("_", " "), source_url=f"s3://{BUCKET}/{key}"
        )
        return _write_chapter_structure(s3, key, book, markdown, resolved)
    except Exception as exc:  # noqa: BLE001 - alert on ANY failure (never silent)
        _alert(
            "video-processing-failed",
            f"Video {key} ({book}) failed processing: {exc}. Nothing was written; source "
            f"retained at s3://{BUCKET}/{key} and retried on the next run.",
        )
        logger.error("Video processing failed for %s: %s", key, exc)
        _observe(
            "phase0_video.file",
            loud=True,
            decision="error",
            book=book,
            key=key,
            detail=str(exc)[:120],
        )
        return ""
    finally:
        # Clean the LOCAL working copy only — the S3 source is retained.
        for p in (local, wav):
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass


def _apply_resolved_speakers(segments, resolved: List[dict]) -> None:
    """Overwrite each segment's speaker label with the resolved name (+role) so
    the rendered transcript reads with identities, not 'Speaker N'."""
    by_tc = {r["timecode"]: r for r in resolved}
    for seg in segments:
        r = by_tc.get(seg.timecode)
        if r and r.get("name"):
            role = r.get("role", "")
            suffix = f" ({role})" if role and role != "unknown" else ""
            seg.speaker = f"{r['name']}{suffix}"


def _write_chapter_structure(s3, key, book, markdown, resolved) -> str:
    meta_key = f"contentrepository/{book}/chapter1/chapter1-meta.yaml"
    content_key = f"contentrepository/{book}/chapter1/chapter1-content.md"
    n_review = sum(1 for r in resolved if r.get("needs_review"))
    # Shared chapter-meta builder (safe YAML, P2-C1). chapter_title/source_video_key/
    # speaker_id_version/speakers_needing_review are REAL derived values.
    from src.ingestion import book_metadata
    from src.ingestion.chapter_meta import build_meta_yaml

    # the transcript's opening (its title card / introduction), read by one Grok request; an
    # operator's edit of the meta is kept; no licence is decided from what is said in a video
    derived = book_metadata.for_import(markdown, transcript=True)
    title = str(derived.get("book_title", "") or "Video transcript")
    fields = book_metadata.resolve(
        book_metadata.existing(s3, BUCKET, meta_key), derived, title
    )
    title = str(fields.pop("chapter_title", "") or title)
    meta_body = build_meta_yaml(
        book,
        source_url=f"s3://{BUCKET}/{key}",
        source_url_basis="s3_object",
        source_key=key,
        chapter_title=title,
        extra={
            "source_video_key": key,
            "speaker_id_version": SPEAKER_ID_VERSION,
            "speakers_needing_review": str(n_review),
            **fields,
        },
    )
    s3.put_object(Bucket=BUCKET, Key=meta_key, Body=meta_body)
    s3.put_object(Bucket=BUCKET, Key=content_key, Body=markdown.encode("utf-8"))
    _mark_metadata_gap(
        s3,
        key,
        book,
        book_metadata.missing({**fields, "chapter_title": title}),
    )
    # The source video is now consumed (chapter written) — tag it for cold archive
    # (Glacier IR via the tag-based lifecycle rule). Fail-safe: never blocks.
    from src.ingestion.archive_tag import tag_source_cold

    tag_source_cold(s3, BUCKET, key)
    logger.info(
        "Video %s -> %s (%d segments, %d speakers need review)",
        key,
        content_key,
        len(resolved),
        n_review,
    )
    _observe(
        "phase0_video.file",
        decision="converted",
        book=book,
        key=key,
        content_key=content_key,
        segments=len(resolved),
        needs_review=n_review,
    )
    return content_key


def _mark_metadata_gap(s3, key: str, book: str, fields: tuple) -> None:
    """Record the metadata the transcript did not establish as a needs-review/metadata marker
    (an earlier one is cleared when nothing is missing). Fail-safe."""
    from src.ingestion import review_reject

    if not fields:
        review_reject.clear_metadata_gap(s3, BUCKET, book)
        return
    review_reject.mark_metadata_gap(
        s3,
        BUCKET,
        key,
        book,
        REGION,
        fields=fields,
        note=f"metadata not established by the transcript ({'/'.join(fields)} empty)",
    )


def _vision_analyzer():
    """Return a VisionAnalyzer (video_perception protocol) backed by Grok vision.
    Reads on-screen captions + ranks roster headshot matches per frame."""
    from src.ingestion.video_vision import GrokVisionAnalyzer

    return GrokVisionAnalyzer()


_DETECT = object()  # "not detected yet" (None means: nothing to translate)


def _detect_transcript(segments):
    """``(grok, language)`` when the transcript needs translating, else None (translation
    disabled, empty, or English). Detects once on the joined transcript (one cheap call), so
    ``process_video`` can defer an undetectable transcript BEFORE the paid vision work.
    ``LanguageUndetected`` propagates (already alerted by the translation module)."""
    from src.ingestion.translation import (
        translation_enabled,
        detect_language,
        is_english,
    )

    if not translation_enabled():
        return None
    joined = "\n\n".join((getattr(s, "text", "") or "").strip() for s in segments)
    if not joined.strip():
        return None
    from src.grok_client import GrokClient
    from src.utils.config import load_config, get_paths

    grok = GrokClient(get_paths(load_config())["api_cache"])
    language = detect_language(joined, grok)
    return None if is_english(language) else (grok, language)


def _translate_segments(segments, detected=_DETECT) -> None:
    """Normalize transcript segment text to English IN PLACE, preserving each segment's
    timecode + speaker. ``detected`` is :func:`_detect_transcript`'s result when the caller has
    already run it (``process_video`` does, early); otherwise it is run here. English/disabled
    leaves segments unchanged. Only the spoken text is sent to Grok - never timecodes/speakers.

    A FAILED translation raises (``TranslationRejected`` / ``LanguageUndetected``, already
    alerted by the translation module): the foreign transcript must not be rendered and
    promoted as if it were English. ``process_video`` alerts, writes nothing and leaves the
    source in S3 for the next run. Segments are replaced only when ALL translated.
    """
    from src.ingestion.translation import translate_markdown

    if detected is _DETECT:
        detected = _detect_transcript(segments)
    if detected is None:
        return
    grok, language = detected
    translated = {}
    for i, seg in enumerate(segments):
        txt = (getattr(seg, "text", "") or "").strip()
        if txt:
            translated[i] = translate_markdown(txt, language, grok)
    for i, text in translated.items():
        segments[i].text = text
    logger.info(
        "Translated %d video transcript segments from %s", len(segments), language
    )


def _alert(kind: str, message: str) -> None:
    logger.error("ANOMALY [%s]: %s", kind, message)
    topic = os.getenv("NOTIFICATION_TOPIC_ARN", "")
    if not topic:
        return
    try:
        boto3.client("sns", region_name=REGION).publish(
            TopicArn=topic, Subject=f"WWII Pipeline: {kind}", Message=message
        )
    except Exception as e:  # pragma: no cover
        logger.error("Failed to alert [%s]: %s", kind, e)


def main() -> int:
    key = os.getenv("VIDEO_KEY", "")
    if not key:
        logger.error("VIDEO_KEY env var not set — nothing to process")
        _observe(
            "phase0_video.summary",
            loud=True,
            files_in=0,
            converted=0,
            skipped=0,
            rejected=0,
            errors=1,
            status="anomaly",
        )
        return 2
    content_key = process_video(key)
    converted = 1 if content_key else 0
    # A single-file phase: a non-converted result is an anomaly (the one input
    # yielded nothing) — never reported as a neutral ok. process_video has
    # already emitted the specific per-file decision (skipped/error) loudly.
    anomaly = converted == 0
    _observe(
        "phase0_video.summary",
        loud=anomaly,
        files_in=1,
        converted=converted,
        skipped=0,
        rejected=0,
        errors=0,
        status="anomaly" if anomaly else "ok",
    )
    return 0 if content_key else 1


if __name__ == "__main__":
    from src.utils import stop_cause

    # a Grok outage / no credit during translation (required: an untranslated document must
    # not go on) exits 81/80; the wrapper's alert says what to repeat (owner 2026-11-20)
    sys.exit(stop_cause.run_main(main))
