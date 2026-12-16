"""U8: every PHASE23 entity dir has a registry schema; supplemental / narrative_notes accept the
writers' shapes; supplemental_advanced writes through the guard; the raw-write gate is an allow-list.
"""

import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import jsonschema
import pytest

from src.schemas import entity_registry as er
from src.schemas.narrative_notes_output import NARRATIVE_NOTES_OUTPUT_SCHEMA
from src.schemas.supplemental_output import SUPPLEMENTAL_OUTPUT_SCHEMA
from src.utils.ids import new_ulid

REPO = Path(__file__).resolve().parents[2]
GATE = REPO / "scripts" / "check_raw_writes.sh"


# --- registry ------------------------------------------------------------------------------


def test_every_phase23_entity_dir_has_a_registry_schema():
    names = {s.name for s in er.ENTITY_REGISTRY}
    missing = [d for d in er.PHASE23_ENTITY_DIRS if d not in names]
    assert not missing, f"PHASE23_ENTITY_DIRS without a registry schema: {missing}"
    assert er.UNENFORCED_ENTITIES == []
    for d in ("supplemental", "narrative_notes"):
        spec = next(s for s in er.ENTITY_REGISTRY if s.name == d)
        er.load_schema(spec)  # imports and returns the schema dict


def test_registry_names_are_unique():
    names = [s.name for s in er.ENTITY_REGISTRY]
    assert len(names) == len(set(names))


# --- narrative_notes -----------------------------------------------------------------------


def _note(**over):
    from src.extraction.footnote_notes import pointer_record

    ulid = new_ulid()
    row = {
        "id": ulid,
        "number": "7",
        "ref_type": "footnote",
        "text": "see text",
        "kind": "prose",
        "annotated": new_ulid(),
        "bib_ids": [new_ulid()],
        "paragraph_number": 3,
        "page_number": 12,
        "url": "",
    }
    ctx = {
        "book": "B",
        "chapter": "chapter3full",
        "notes_event_id": new_ulid(),
        "narrative_event_id": new_ulid(),
    }
    rec = pointer_record(row, ctx)
    rec.update(over)
    return rec


def test_narrative_note_writer_output_validates():
    jsonschema.validate(_note(), NARRATIVE_NOTES_OUTPUT_SCHEMA)
    # a note placed in no narrative sub-event (only its own) also validates
    from src.extraction.footnote_notes import pointer_record

    rec = pointer_record(
        {
            "id": new_ulid(),
            "number": "1",
            "ref_type": "footnote",
            "text": "t",
            "kind": "citation",
            "annotated": "",
            "bib_ids": [],
            "paragraph_number": None,
            "page_number": None,
            "url": "",
        },
        {
            "book": "B",
            "chapter": "c",
            "notes_event_id": new_ulid(),
            "narrative_event_id": "",
        },
    )
    jsonschema.validate(rec, NARRATIVE_NOTES_OUTPUT_SCHEMA)


@pytest.mark.parametrize(
    "bad",
    [{"NarrativeNoteID": "not-a-ulid"}, {"text": 5}, {"mentions": "x"}],
)
def test_narrative_note_rejects_bad_identity_or_types(bad):
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(_note(**bad), NARRATIVE_NOTES_OUTPUT_SCHEMA)


def test_narrative_note_requires_its_id():
    rec = _note()
    del rec["NarrativeNoteID"]
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(rec, NARRATIVE_NOTES_OUTPUT_SCHEMA)


def test_narrative_notes_pk_is_settled_by_the_guard():
    spec = next(s for s in er.ENTITY_REGISTRY if s.name == "narrative_notes")
    assert spec.required_id == "NarrativeNoteID"


# --- supplemental --------------------------------------------------------------------------


def _material(**over):
    m = {
        "MaterialID": new_ulid(),
        "EventID": new_ulid(),
        "Sub-eventID": new_ulid(),
        "citation": {"title": "T"},
        "source_metadata": None,
        "copyright_status": {"status": "unknown"},
    }
    m.update(over)
    return m


@pytest.mark.parametrize(
    "data",
    [
        {"materials": [_material()], "_schema_version": "2.26"},
        {"materials": []},
        [{"EventID": new_ulid(), "Supplemental_Material": [_material()]}],
        [{"Supplemental_Materials": [_material()], "extra": 1}],
        {"EventID": new_ulid(), "Supplemental_Material": [_material()]},
    ],
)
def test_supplemental_accepts_every_shape_the_reader_handles(data):
    jsonschema.validate(data, SUPPLEMENTAL_OUTPUT_SCHEMA)


@pytest.mark.parametrize(
    "data",
    [
        {"materials": "x"},
        {"materials": ["x"]},
        {"EventID": 5},
        "string",
    ],
)
def test_supplemental_rejects_bad_container_types(data):
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(data, SUPPLEMENTAL_OUTPUT_SCHEMA)


# --- the guard resolves both new entities ---------------------------------------------------


def test_guard_validates_narrative_notes_and_supplemental(tmp_path):
    from src.utils.file_lock import write_json_with_lock

    notes = tmp_path / "narrative_notes"
    good = _note()
    assert write_json_with_lock(notes / "a.json", good, entity="narrative_notes")
    bad = _note(NarrativeNoteID="legacy-fragment")
    with patch("src.utils.file_lock._alert_refused"):
        assert not write_json_with_lock(notes / "b.json", bad, entity="narrative_notes")
    assert not (notes / "b.json").exists()

    supp = tmp_path / "supplemental" / "c.json"
    assert write_json_with_lock(
        supp, {"materials": [_material()]}, entity="supplemental"
    )
    with patch("src.utils.file_lock._alert_refused"):
        assert not write_json_with_lock(
            tmp_path / "supplemental" / "d.json",
            {"materials": "x"},
            entity="supplemental",
        )


# --- supplemental_advanced writes through the guard with entity= ---------------------------


def test_supplemental_advanced_container_write_passes_entity(tmp_path):
    from src.extraction import supplemental_advanced as sa

    target = tmp_path / "supplemental" / "x.json"
    with patch("src.utils.file_lock.write_json_with_lock", return_value=True) as w:
        assert sa._save_enriched_data(target, {"materials": []}, 1)
    w.assert_called_once()
    assert w.call_args.kwargs["entity"] == "supplemental"


def test_supplemental_advanced_blocked_write_is_alerted(tmp_path):
    from src.extraction import supplemental_advanced as sa

    with (
        patch("src.utils.file_lock.write_json_with_lock", return_value=False),
        patch("src.extraction.supplemental_advanced.observe_error") as err,
    ):
        assert not sa._save_enriched_data(tmp_path / "x.json", {}, 1)
    assert err.call_args.args[1] == "enrichment_write_blocked"


# --- the raw-write gate --------------------------------------------------------------------


def _run_gate(root: Path, *args: str):
    return subprocess.run(
        ["bash", str(root / "scripts" / "check_raw_writes.sh"), *args],
        capture_output=True,
        text=True,
        timeout=60,
    )


@pytest.fixture
def mini(tmp_path):
    (tmp_path / "scripts").mkdir()
    shutil.copy(GATE, tmp_path / "scripts" / "check_raw_writes.sh")
    (tmp_path / "src").mkdir()
    return tmp_path


def _allow(root: Path, *rows: str):
    (root / "scripts" / ".raw_writes_allowlist").write_text(
        "# header\n\n" + "".join(r + "\n" for r in rows), encoding="utf-8"
    )


def test_real_repo_passes_and_lists_every_site():
    r = _run_gate(REPO)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "all listed" in r.stdout
    assert "!" not in r.stdout, f"stale allow-list entries: {r.stdout}"


def test_every_real_allowlist_entry_has_a_reason():
    rows = [
        line.split("\t")
        for line in (REPO / "scripts/.raw_writes_allowlist").read_text().splitlines()
        if line.strip() and not line.startswith("#")
    ]
    assert rows and all(len(r) >= 3 and r[2].strip() for r in rows)


@pytest.mark.parametrize(
    "line",
    [
        "json.dump(rec, f)",
        "p.write_text(s)",
        "p.write_bytes(b)",
        "os.replace(tmp, dest)",
        "s3.put_object(Bucket=b, Key=k, Body=x)",
        'with open(path, "w", encoding="utf-8") as f:',
        "with open(path, 'ab') as f:",
        'with os.fdopen(fd, "w") as f:',
        'with open(path, mode="w") as f:',
        'with p.open("w") as f:',
        'with p.open("a", encoding="utf-8") as f:',
        "p.write_text (s)",
        "json.dump (rec, f)",
        "f.write(json.dumps(rec) + '\\n')",
        "os.rename(a, b)",
        "shutil.copy(a, b)",
        "shutil.copy2(a, b)",
        "shutil.move(a, b)",
        "s3.upload_file(a, b, c)",
        "s3.upload_fileobj(fh, b, c)",
        "from json import dump",
        "dump(rec, f)",
        "from json import loads, dump as d",
    ],
)
def test_gate_fails_on_new_unlisted_site_of_every_pattern(mini, line):
    (mini / "src" / "m.py").write_text(f"def f():\n    {line}\n", encoding="utf-8")
    _allow(mini)
    r = _run_gate(mini)
    assert r.returncode == 1, r.stdout
    assert "src/m.py" in r.stdout and "NOT in" in r.stdout


def test_gate_ignores_reads_and_the_sanctioned_writers(mini):
    (mini / "src" / "utils").mkdir()
    (mini / "src" / "utils" / "file_lock.py").write_text("json.dump(a, b)\n")
    (mini / "src" / "m.py").write_text('open(p, "r")\nx.read_text()\njson.dumps(a)\n')
    _allow(mini)
    assert _run_gate(mini).returncode == 0


def test_gate_passes_when_listed_and_counts_duplicates(mini):
    (mini / "src" / "m.py").write_text(
        "def f():\n    p.write_text(s)\n\ndef g():\n    p.write_text(s)\n"
    )
    _allow(mini, "src/m.py\tp.write_text(s)\tcache file")
    r = _run_gate(mini)  # two identical lines, one entry: the second is NEW
    assert r.returncode == 1
    _allow(mini, "src/m.py\tp.write_text(s)\tcache a", "src/m.py\tp.write_text(s)\tb")
    assert _run_gate(mini).returncode == 0


def test_gate_survives_line_number_changes(mini):
    (mini / "src" / "m.py").write_text("\n\n\nx = 1\np.write_text(s)\n")
    _allow(mini, "src/m.py\tp.write_text(s)\tcache")
    assert _run_gate(mini).returncode == 0


def test_stale_entry_fails_and_names_the_entry(mini):
    (mini / "src" / "m.py").write_text("p.write_bytes(b)\n")
    _allow(
        mini,
        "src/m.py\tp.write_bytes(b)\tok",
        "src/gone.py\tp.write_text(s)\tcache",
    )
    r = _run_gate(mini)
    assert r.returncode == 1
    assert (
        "stale" in r.stdout
        and "src/gone.py" in r.stdout
        and "p.write_text(s)" in r.stdout
    )


def test_stale_entry_cannot_mask_a_new_identical_line(mini):
    (mini / "src" / "m.py").write_text("p.write_text(s)\n")
    _allow(
        mini,
        "src/m.py\tp.write_text(s)\tcache",
        "src/m.py\tp.write_text(s)\tstale twin",
    )
    r = _run_gate(mini)
    assert r.returncode == 1 and "stale" in r.stdout


def test_multiline_open_with_mode_on_next_line_is_matched(mini):
    (mini / "src" / "m.py").write_text(
        'with open(\n    path, "w", encoding="utf-8"\n) as f:\n    pass\n'
    )
    (mini / "src" / "n.py").write_text("with open(\n    path,\n) as f:\n    pass\n")
    (mini / "src" / "o.py").write_text('x = open(\n    "wide.txt"\n)\n')
    _allow(mini)
    r = _run_gate(mini)
    assert r.returncode == 1
    assert "src/m.py" in r.stdout
    assert "src/n.py" not in r.stdout and "src/o.py" not in r.stdout


def test_phase_root_scripts_and_openserp_worker_are_in_scope(mini):
    for name in (
        "phase0_x.py",
        "phase2_retry.py",
        "phase3_enqueue_openserp.py",
        "openserp_worker.py",
    ):
        (mini / name).write_text("p.write_text(s)\n")
        _allow(mini)
        r = _run_gate(mini)
        assert r.returncode == 1 and name in r.stdout, name
        (mini / name).unlink()


def test_grep_error_fails_instead_of_passing(mini, tmp_path):
    (mini / "src" / "m.py").write_text("x = 1\n")
    _allow(mini)
    shim = tmp_path / "shim"
    shim.mkdir()
    real = shutil.which("grep")
    (shim / "grep").write_text(
        f'#!/bin/bash\ncase "$*" in *-nHE*) echo boom >&2; exit 2;; esac\nexec {real} "$@"\n'
    )
    (shim / "grep").chmod(0o755)
    env = {**os.environ, "PATH": f"{shim}:{os.environ['PATH']}"}
    r = subprocess.run(
        ["bash", str(mini / "scripts" / "check_raw_writes.sh")],
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )
    assert r.returncode == 1
    assert "grep failed" in r.stderr + r.stdout


def test_no_sites_with_nonempty_allowlist_fails(mini):
    (mini / "src" / "m.py").write_text("x = 1\n")
    _allow(mini, "src/m.py\tp.write_text(s)\tcache")
    r = _run_gate(mini)
    assert r.returncode == 1 and "NO raw-write sites" in r.stdout


def test_empty_scope_fails(mini):
    (mini / "src").rmdir()
    _allow(mini)
    r = _run_gate(mini)
    assert r.returncode == 1


def test_docstring_prose_with_dump_word_is_not_a_site(mini):
    (mini / "src" / "m.py").write_text("# a whole-book dump (many titles) is fine\n")
    _allow(mini)
    assert _run_gate(mini).returncode == 0


def test_entry_without_reason_and_missing_allowlist_fail_closed(mini):
    (mini / "src" / "m.py").write_text("p.write_text(s)\n")
    r = _run_gate(mini)  # no allow-list at all
    assert r.returncode == 1 and "missing" in r.stdout
    _allow(mini, "src/m.py\tp.write_text(s)")
    r = _run_gate(mini)
    assert r.returncode == 1 and "reason" in r.stdout
    _allow(mini, "src/m.py\tp.write_text(s)\t   ")
    assert _run_gate(mini).returncode == 1


def test_lookalike_filename_is_not_excluded(mini):
    (mini / "src" / "utils").mkdir()
    (mini / "src" / "utils" / "xfile_lock.py").write_text("json.dump(a, b)\n")
    _allow(mini)
    assert _run_gate(mini).returncode == 1


def test_print_sites_lists_path_and_line(mini):
    (mini / "src" / "m.py").write_text("    p.write_bytes(b)  \n")
    r = _run_gate(mini, "--print-sites")
    assert r.returncode == 0
    assert r.stdout == "src/m.py\tp.write_bytes(b)\n"


def test_stored_container_with_legacy_ids_is_writable(tmp_path):
    """M1: output/supplemental had no schema before, so stored ids may be "" / placeholder /
    lower-case; such a container must stay writable."""
    from src.utils.file_lock import write_json_with_lock

    legacy = {
        "EventID": "",
        "materials": [
            _material(
                MaterialID="", EventID="<COPY the EventID>", **{"Sub-eventID": None}
            ),
            _material(MaterialID=new_ulid().lower()),
        ],
    }
    assert write_json_with_lock(
        tmp_path / "supplemental" / "legacy.json", legacy, entity="supplemental"
    )


def test_resolve_reference_id_replaces_non_ulid_echo():
    from src.extraction.supplemental import _resolve_reference_id

    real = new_ulid()
    for echo in ("", "<COPY the EventID>", "junk", 5):
        m = {"EventID": echo}
        _resolve_reference_id(m, "EventID", real, material_id="m")
        assert m["EventID"] == real
    m = {"EventID": real.lower()}
    _resolve_reference_id(m, "EventID", "OTHER", material_id="m")
    assert m["EventID"] == real  # valid lower-case is upper-cased, not replaced
    m = {"EventID": real}
    _resolve_reference_id(m, "EventID", "OTHER", material_id="m")
    assert m["EventID"] == real
    m = {}
    _resolve_reference_id(m, "EventID", real, material_id="m")
    assert m["EventID"] == real


def test_resolve_reference_id_counts_a_replaced_echo():
    from src.extraction import supplemental as sup

    with patch.object(sup, "observe_warn_counted") as warn:
        sup._resolve_reference_id(
            {"EventID": ""}, "EventID", new_ulid(), material_id="m"
        )
        sup._resolve_reference_id(
            {"EventID": None}, "EventID", new_ulid(), material_id="m"
        )
    assert warn.call_count == 1
    assert warn.call_args.args[:2] == ("supplemental", "reference_id_echo_replaced")
