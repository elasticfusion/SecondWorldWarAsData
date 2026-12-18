"""Grok-vision captioner for document still-images (photos / diagrams).

The intake VISION step (``MAP_IMAGE_AV_INGESTION.md``): a still image that carries
no extractable text — a photograph or diagram pulled from source material — is
*identified*, not OCR'd. Given the image bytes plus the surrounding context the
extractor already linked (sub-event summary, place, date, alt/caption text), ask
Grok vision for a factual description + a content classification + a confidence.

Reliability policy (mirrors the speaker-id resolver): deterministic context is
the prior; Grok fills the semantic residual; low confidence is flagged for human
review; the model must NEVER fabricate identities/places it cannot support from
the image + context. On any error the result is "unknown" (empty description,
needs_review=True), never a crash and never a made-up caption.

Separate from ``video_vision`` (that identifies speakers against a roster); this
identifies a historical photo/diagram. Both share the low-level
``extract_json_with_image_base64`` primitive only.
"""

from __future__ import annotations

import base64
import logging
import math
from dataclasses import dataclass
from typing import Optional
from src.grok_client import BatchModeCollecting
from src.utils.observe import error_site, observe_warn_counted

logger = logging.getLogger(__name__)

CLASSIFICATIONS = ("photograph", "diagram", "map", "unknown")

# Below this confidence the caption is kept but flagged for human review.
AUTO_ACCEPT_CONFIDENCE = 0.75

_SYSTEM = (
    "You identify a single still image from a World War II source document (an "
    "after-action report, unit history, or official history). Using the image AND "
    "the provided surrounding context, describe factually what the image shows: "
    "people (by role/unit if evident), place, equipment, action, or diagram "
    "content. Prefer the context when the image is ambiguous. NEVER invent names, "
    "units, places, or dates you cannot support from the image or context — say "
    "what is actually visible. Classify the image and give a 0..1 confidence. "
    "Return strict JSON."
)


@dataclass
class ImageCaption:
    """Result of a vision captioning pass over one document image."""

    description: str
    classification: str  # "photograph" | "diagram" | "map" | "unknown"
    confidence: float
    needs_review: bool
    method: str  # "grok-vision" | "context-only" | "error"
    # a date WRITTEN in the image (a stamp, a sign, a hand-written note), verbatim; "" when none.
    # Never the date the photo was taken from memory (owner 2026-12-16: no provenance, a guess).
    date_written: str = ""

    def to_dict(self) -> dict:
        return {
            "description": self.description,
            "classification": self.classification,
            "caption_confidence": self.confidence,
            "needs_review": self.needs_review,
            "caption_method": self.method,
        }


def _prompt(context: dict) -> str:
    alt = (context.get("alt_text") or "").strip()
    printed = (context.get("caption") or "").strip()
    sub_event = (context.get("sub_event_name") or "").strip()
    place = (context.get("place_name") or "").strip()
    date = (context.get("date") or "").strip()
    book = (context.get("book") or "").strip()
    ctx_lines = "\n".join(
        f"- {label}: {val}"
        for label, val in (
            ("Source document", book),
            ("Printed caption (from the source page)", printed),
            ("Caption / alt text", alt),
            ("Nearby event", sub_event),
            ("Linked place", place),
            ("Linked date", date),
        )
        if val
    )
    return (
        "Identify this WWII source image.\n\n"
        f"Surrounding context (use as a prior; do not contradict it without clear "
        f"visual evidence):\n{ctx_lines or '(no linked context)'}\n\n"
        "Return JSON:\n"
        "{\n"
        '  "description": "<factual description of what the image shows, grounded '
        'in the image + context; empty if nothing can be said>",\n'
        '  "classification": "photograph|diagram|map|unknown",\n'
        '  "confidence": 0.0,\n'
        '  "date_written": "<a date that is WRITTEN in the image itself (a stamp, sign, label or '
        "note), copied exactly as written; empty when no date is written in the image. Do NOT "
        'give the date the photo was taken from knowledge or from the context>"\n'
        "}"
    )


def _valid_classification(raw: object) -> tuple:
    """(classification, ok): the model's value when it is one of ``CLASSIFICATIONS``, else
    ("unknown", False)."""
    value = str(raw or "").strip().lower()
    return (value, True) if value in CLASSIFICATIONS else ("unknown", False)


def _valid_confidence(raw: object) -> tuple:
    """(confidence, ok): a finite number clamped to 0..1; NaN / inf / non-numbers are (0.0, False)
    (NaN would compare below no threshold and be auto-accepted)."""
    try:
        conf = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0, False
    if not math.isfinite(conf):
        return 0.0, False
    return min(1.0, max(0.0, conf)), True


def _unusable_field(context: dict, result: dict, cls_ok: bool, conf_ok: bool) -> None:
    observe_warn_counted(
        "images",
        "caption_field_unusable",
        key=("classification" if not cls_ok else "confidence",),
        note="the vision answer's classification (photograph|diagram|map|unknown) or confidence "
        "(0..1) was not usable, so the image is flagged needs_review; if this repeats check "
        "the vision prompt/model",
        image_id=str(context.get("image_id") or "")[:40],
        classification=str(result.get("classification"))[:30],
        confidence=str(result.get("confidence"))[:30],
    )


def _context_caption(context: dict, classification: str, method: str) -> ImageCaption:
    """A needs_review caption from the linked context text alone (no vision description)."""
    return ImageCaption(
        description=(context.get("alt_text") or "").strip(),
        classification=classification,
        confidence=0.0,
        needs_review=True,
        method=method,
    )


def _caption_from_result(result: dict, context: dict) -> ImageCaption:
    """The caption of a usable vision ``result``; a field that is not a real value is alerted and
    sends the caption to review."""
    desc = str(result.get("description", "")).strip()
    cls, cls_ok = _valid_classification(result.get("classification"))
    conf, conf_ok = _valid_confidence(result.get("confidence"))
    if not (cls_ok and conf_ok):
        _unusable_field(context, result, cls_ok, conf_ok)
    # Needs review if low confidence OR no description OR a field is not a real value.
    needs_review = conf < AUTO_ACCEPT_CONFIDENCE or not desc or not (cls_ok and conf_ok)
    return ImageCaption(
        description=desc,
        classification=cls,
        confidence=conf,
        needs_review=needs_review,
        method="grok-vision",
        date_written=str(result.get("date_written") or "").strip()[:80],
    )


class ImageCaptioner:  # pylint: disable=too-few-public-methods
    """Captions document still-images via Grok vision (injectable client)."""

    def __init__(self, grok_client=None) -> None:
        self._client = grok_client

    def _get_client(self):
        if self._client is not None:
            return self._client
        from src.grok_client import GrokClient
        from src.utils.config import load_config, get_paths

        return GrokClient(get_paths(load_config())["api_cache"])

    def caption(self, image_bytes: Optional[bytes], context: dict) -> ImageCaption:
        """Caption one image. Empty/unknown (needs_review) on any failure —
        never fabricate, never raise."""
        if not image_bytes:
            # No image to look at — fall back to the linked context text only.
            return _context_caption(
                context, context.get("classification", "unknown"), "context-only"
            )
        try:
            client = self._get_client()
            b64 = base64.b64encode(image_bytes).decode("ascii")
            result = client.extract_json_with_image_base64(
                prompt=_prompt(context),
                image_base64=b64,
                system_prompt=_SYSTEM,
                cache_type="default",
            )
            if not isinstance(result, dict):
                raise ValueError("non-dict vision result")
            return _caption_from_result(result, context)
        except BatchModeCollecting:
            raise  # queued for the batch, not a failure: no "error" caption may be recorded
        except Exception as e:  # noqa: BLE001 - vision failure -> unknown, not crash
            observe_warn_counted(
                "images",
                "caption_failed",
                key=(type(e).__name__,),
                note="vision captioning failed for an image, which is flagged needs_review with "
                "no vision description; check the Grok key/credit and the image bytes",
                image_id=str(context.get("image_id") or "")[:40],
                url=str(context.get("url") or "")[:120],
                err=type(e).__name__,
                at=error_site(e),
            )
            return _context_caption(context, "unknown", "error")
