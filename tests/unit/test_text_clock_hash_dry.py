"""Fix 8 (DRY): clock, hashing, text cleaning, ULID minting, stub generation, entity-dir lists."""

import hashlib
import re
from datetime import datetime, timezone
from pathlib import Path

from src.utils import clock, hashing, ids
from src.utils.text_utils import CONTROL_RE, collapse_text, safe_path_segment


class TestClock:
    def test_now_iso_is_utc_aware(self):
        text = clock.utc_now_iso()
        parsed = datetime.fromisoformat(text)
        assert parsed.tzinfo is not None and parsed.utcoffset().total_seconds() == 0
        assert text.endswith("+00:00")

    def test_now_iso_z_suffix_and_parseable(self):
        text = clock.utc_now_iso_z()
        assert text.endswith("Z") and "+00:00" not in text
        assert datetime.fromisoformat(text.replace("Z", "+00:00")).tzinfo is not None

    def test_today_is_utc_date_not_host_local(self, monkeypatch):
        class Fixed(datetime):
            @classmethod
            def now(cls, tz=None):
                assert tz is timezone.utc
                return cls(2026, 1, 2, 23, 59, 59, tzinfo=timezone.utc)

        monkeypatch.setattr(clock, "datetime", Fixed)
        assert clock.utc_today_iso() == "2026-01-02"
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", clock.utc_today_iso())

    def test_from_epoch(self):
        assert clock.utc_iso_from_epoch(0) == "1970-01-01T00:00:00+00:00"

    def test_no_naive_utcnow_left_in_src(self):
        root = Path(__file__).resolve().parents[2] / "src"
        offenders = [
            str(p)
            for p in root.rglob("*.py")
            if "utcnow(" in p.read_text() and p.name != "clock.py"
        ]
        # clock.py only mentions it in its docstring
        assert not [o for o in offenders if not o.endswith("clock.py")]


class TestHashing:
    def test_formats(self, tmp_path):
        data = b"abc"
        hexd = hashlib.sha256(data).hexdigest()
        assert hashing.sha256_hex(data) == hexd
        assert hashing.sha256_hex("abc") == hexd
        assert hashing.sha256_tagged(data) == "sha256:" + hexd
        f = tmp_path / "f.bin"
        f.write_bytes(data * 1000)
        assert hashing.sha256_file(f) == hashlib.sha256(data * 1000).hexdigest()
        assert hashing.sha256_file(str(f)) == hashing.sha256_file(f)

    def test_file_is_chunked(self, tmp_path, monkeypatch):
        monkeypatch.setattr(hashing, "_CHUNK", 7)
        f = tmp_path / "f.bin"
        f.write_bytes(b"x" * 100)
        assert hashing.sha256_file(f) == hashlib.sha256(b"x" * 100).hexdigest()

    def test_stored_formats_unchanged(self):
        from src.ingestion.title_uniqueness import content_checksum
        from src.utils.find_pages import content_sha256

        assert content_sha256(b"q") == "sha256:" + hashlib.sha256(b"q").hexdigest()
        assert content_checksum(b"q") == content_sha256(b"q")


class TestTextCleaning:
    def test_json_validators_keep_whitespace_strip_other_controls(self):
        from src.utils.custom_validators import sanitize_json_response
        from src.utils.json_validator import sanitize_json_string

        raw = '{"a":\r\n\t"x\x00y\x1f"}'
        out = sanitize_json_string(raw)
        assert "\n" in out and "\t" in out and "\r" in out
        assert "\x00" not in out and "\x1f" not in out
        out2 = sanitize_json_response(raw)
        assert "\n" in out2 and "\t" in out2 and "\x00" not in out2

    def test_collapse_text(self):
        assert collapse_text("  a \n\t b\x00c  d ") == "a b c d"
        assert (
            collapse_text("a\u202eb\u200bc") == "abc"
        )  # bidi override / zero width dropped
        assert collapse_text("x" * 50, 10) == "x" * 10
        assert collapse_text(None) == ""
        assert collapse_text(123, 2) == "12"

    def test_collapse_text_users(self):
        from src.enrichment.book_editions import _publishers
        from src.extraction.map_features import _text as mf_text

        assert mf_text("a\nb\x7fc") == "a b c"
        assert mf_text(5) is None and mf_text("\x00") is None
        assert _publishers(["  Pub\u202e  House\x00 "]) == "Pub House"

    def test_control_re(self):
        assert CONTROL_RE.search("a\x00") and CONTROL_RE.search("a\x7f")
        assert not CONTROL_RE.search("a b")

    def test_safe_path_segment(self):
        assert safe_path_segment("a/b c") == "a_b_c"
        assert safe_path_segment("../..") == "unknown"
        assert safe_path_segment("", "fb") == "fb"
        assert safe_path_segment("x" * 300) == "x" * 128
        assert safe_path_segment("a  b") == "a_b"
        assert safe_path_segment("a  b", collapse=False) == "a__b"

    def test_safe_path_segment_callers_keep_their_format(self):
        from src.extraction.corpus_links import _segment

        assert _segment("vol 1/x") == "vol_1_x"
        assert _segment("") == "_"
        assert _segment("a" * 300) == "a" * 120

    def test_duplicate_constants_gone(self):
        root = Path(__file__).resolve().parents[2]
        for rel in (
            "phase3_enrich_data.py",
            "src/extraction/entity_writers.py",
            "src/extraction/map_features.py",
            "src/utils/geocode_context.py",
            "src/utils/json_validator.py",
            "src/utils/custom_validators.py",
        ):
            assert "[\\x00-\\x1f" not in (root / rel).read_text(), rel


class TestUlidMinting:
    def test_new_ulid(self):
        value = ids.new_ulid()
        assert re.fullmatch(r"[0-9A-HJKMNP-TV-Z]{26}", value)

    def test_no_direct_ulid_new_in_src(self):
        root = Path(__file__).resolve().parents[2] / "src"
        bad = [
            str(p)
            for p in root.rglob("*.py")
            if re.search(r"\bulid\.new\(\)", p.read_text())
            and p.name not in ("ids.py", "deterministic_ids.py")
        ]
        # comments/docstrings may mention it; code must not call it
        for path in bad:
            code = [
                ln
                for ln in Path(path).read_text().splitlines()
                if "ulid.new()" in ln and not ln.lstrip().startswith("#")
            ]
            assert not code, path

    def test_users_mint_through_ids(self, monkeypatch):
        from src.enrichment import copy_issues

        monkeypatch.setattr(copy_issues, "new_ulid", lambda: "FIXED")
        assert copy_issues.new_ulid() == "FIXED"


class TestSchemasAndStubs:
    def test_geography_types_single_owner(self):
        from src.extraction import batch_parallel
        from src.schemas.places_output import GEOGRAPHY_TYPES, PLACES_OUTPUT_SCHEMA

        assert batch_parallel._VALID_GEO_TYPES == frozenset(GEOGRAPHY_TYPES)
        assert batch_parallel._GEO_TYPES == "|".join(GEOGRAPHY_TYPES)
        # the stored schema stays a free string (no enum)
        assert "enum" not in PLACES_OUTPUT_SCHEMA["properties"]["geography_type"]

    def test_stale_schemas_removed(self):
        from src import json_schemas

        for name in (
            "DATE_SCHEMA",
            "PLACE_SCHEMA",
            "PEOPLE_SCHEMA",
            "PEOPLE_GROUPS_SCHEMA",
            "EQUIPMENT_SCHEMA",
            "MAP_SCHEMA",
            "CASUALTIES_SCHEMA",
        ):
            assert not hasattr(json_schemas, name)
        for name in ("EVENT_SCHEMA", "SUPPLEMENTAL_SCHEMA", "CASUALTY_ITEM_SCHEMA"):
            assert hasattr(json_schemas, name)

    def test_generate_type_stubs_runs_from_registry(self, tmp_path):
        import importlib.util

        root = Path(__file__).resolve().parents[2]
        spec = importlib.util.spec_from_file_location(
            "generate_type_stubs", root / "scripts" / "generate_type_stubs.py"
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        out = tmp_path / "types.py"
        assert mod.main(out) == 0
        text = out.read_text()
        compile(text, str(out), "exec")
        from src.schemas.entity_registry import ENTITY_REGISTRY

        assert "class Places(TypedDict)" in text
        assert len(mod.registry_schemas()) == len(ENTITY_REGISTRY)

    def test_entity_dir_lists(self, monkeypatch):
        monkeypatch.setenv("S3_BUCKET", "test-bucket")
        import ecs_entrypoint
        from src.schemas.entity_registry import (
            PHASE3_COUNTED_ENTITY_DIRS,
            PHASE23_ENTITY_DIRS,
        )

        assert ecs_entrypoint._PHASE23_ENTITY_DIRS is PHASE23_ENTITY_DIRS
        assert set(PHASE3_COUNTED_ENTITY_DIRS) < set(PHASE23_ENTITY_DIRS)
        assert "images" not in PHASE3_COUNTED_ENTITY_DIRS
