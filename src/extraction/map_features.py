"""The interior of a map as GeoJSON, read with Grok vision and linked to our entities (D23).

``map_link_source`` asks Grok once what each map is about (the ``depicted`` text). This step reads
what is DRAWN on a map that vision judged relevant and legible: its legend, then its places, units,
lines (front lines, boundaries, routes, movement arrows) and areas. The answer is merged into one
GeoJSON FeatureCollection (``src/schemas/map_features_output``) at ``output/map_features/<MapID>.json``
and linked to the entity records it names (``map_feature_links``): places, units (people_groups) and
dates get a ``map_mentions`` entry; a feature carries their ids.

Honest coordinates: vision reads printed labels, never positions. A line or arrow lists the printed
places it passes through, in order; its geometry is built from those places' own coordinates once
they are geocoded (``map_feature_links.fill_coordinates``).

Cost: one legend call plus one call (a small image) or four (a large one, in tiles) per map, once -
a map with ``features_provenance`` is never read again. Calls go through the batch queue: the legend
first, then the tiles, so a batch run needs two rounds. Nothing is stored for a partial read.
"""

from __future__ import annotations

import base64
import io
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image

from src.grok_client import BatchModeCollecting, book_scope
from src.schemas import is_ulid
from src.utils.batch_pending import Pending
from src.utils.clock import utc_now_iso
from src.utils.entity_records import load_json
from src.utils.observe import (
    error_site,
    observe,
    observe_warn,
    observe_warn_counted,
    observe_warn_every,
)
from src.utils.text_utils import collapse_text

logger = logging.getLogger(__name__)

KIND_LEGEND = "map_features_legend"
KIND_TILE = "map_features_tile"
DEFAULT_MAX_MAPS_PER_RUN = (
    100  # each is 2-5 paid vision calls: capped, and said when hit
)
MAX_IMAGE_PIXELS = (
    40_000_000  # a larger image is not decoded (memory; decompression bomb)
)
MAX_FEATURES = 400  # per map: a real map has far fewer; more is a runaway answer
MAX_LEGEND_ITEMS = 40
MAX_TEXT = 200
SEND_EDGE_PX = 1600  # the long edge of each image sent (small labels must stay legible)
SINGLE_CALL_MAX_EDGE = 1600  # at most this long an edge: one call, else a 2x2 tile grid
TILE_OVERLAP = 0.12
_LINE_KINDS = ("front_line", "unit_boundary", "route", "movement")
_AFFILIATIONS = ("friend", "hostile", "unknown")


# --- eligibility -----------------------------------------------------------------------------


def needs_features(record: Any) -> bool:
    """A Map record vision judged a legible, relevant map and whose interior has not been read."""
    from src.extraction import map_depicted

    if not isinstance(record, dict) or not is_ulid(record.get("MapID")):
        return False  # the MapID names the features file
    if record.get("features_provenance"):
        return False  # read once, never again
    prov = record.get("depicted_provenance")
    if not isinstance(prov, dict) or prov.get("verdict") != map_depicted.DEPICTED:
        return False
    depicted = record.get("depicted")
    return isinstance(depicted, dict) and map_depicted.is_legible(depicted)


def image_path(maps_dir: Path, record: Dict[str, Any]) -> Optional[Path]:
    """The map's image file under ``<maps_dir>/files`` (the record's own name only), or None."""
    name = Path(str(record.get("local_image_path") or "")).name
    if not name:
        return None
    path = maps_dir / "files" / name
    return path if path.is_file() else None


# --- images ----------------------------------------------------------------------------------


def image_from_bytes(body: bytes, name: str = "") -> Optional[Image.Image]:
    """``open_image`` for bytes already read (a book figure): the same limits."""
    try:
        with Image.open(io.BytesIO(body)) as im:
            w, h = im.size
            if w * h > MAX_IMAGE_PIXELS:
                observe_warn(
                    "map_features",
                    "image_too_large",
                    note="the map image is larger than the decode limit, so it is not read; "
                    "downscale or replace the image",
                    map_file=name[-120:],
                    pixels=w * h,
                )
                return None
            im.load()
            return im.convert("RGB")
    except Exception as e:  # noqa: BLE001 - any decoder error: this image is not read
        observe_warn(
            "map_features",
            "image_unreadable",
            note="the map image could not be opened, so it is not read",
            map_file=name[-120:],
            error=type(e).__name__,
        )
        return None


def open_image(path: Path) -> Optional[Image.Image]:
    """The image file, or None (said) when it is unreadable or too large to decode safely."""
    try:
        body = path.read_bytes()
    except OSError as e:
        observe_warn(
            "map_features",
            "image_unreadable",
            note="the map image could not be read, so its interior is not read",
            map_file=path.name,
            error=type(e).__name__,
        )
        return None
    return image_from_bytes(body, path.name)


def to_base64(img: Image.Image) -> str:
    """A JPEG of ``img`` (long edge at most ``SEND_EDGE_PX``), base64."""
    send = img.copy()
    if max(send.size) > SEND_EDGE_PX:
        send.thumbnail((SEND_EDGE_PX, SEND_EDGE_PX))
    buf = io.BytesIO()
    send.save(buf, format="JPEG", quality=85)
    return base64.b64encode(buf.getvalue()).decode()


def tile_grid(img: Image.Image) -> List[Tuple[str, Image.Image]]:
    """The whole image as one tile when small, else a 2x2 grid with overlapping edges."""
    w, h = img.size
    if max(w, h) <= SINGLE_CALL_MAX_EDGE:
        return [("full", img)]
    tw, th = w // 2, h // 2
    ox, oy = int(tw * TILE_OVERLAP), int(th * TILE_OVERLAP)
    out = []
    for iy in range(2):
        for ix in range(2):
            box = (
                max(0, ix * tw - ox),
                max(0, iy * th - oy),
                min(w, (ix + 1) * tw + ox),
                min(h, (iy + 1) * th + oy),
            )
            out.append((f"r{iy}c{ix}", img.crop(box)))
    return out


# --- vision ----------------------------------------------------------------------------------


@dataclass
class Read:
    """What vision said about one map: the legend, every tile's answer, and where it came from."""

    legend: Dict[str, Any]
    tiles: List[Tuple[str, Dict[str, Any]]]
    request_ids: List[str] = field(default_factory=list)
    model: Optional[str] = None


def legend_prompt() -> str:
    from src.utils.prompt_loader import render_prompt

    return render_prompt("map_features_legend")


def tile_prompt(legend: Dict[str, Any], tile_id: str) -> str:
    from src.utils.prompt_loader import render_prompt

    scope = (
        "This is the whole map."
        if tile_id == "full"
        else f"This is one tile ({tile_id}) of a larger map; read only what is in it."
    )
    items = json.dumps(legend.get("legend") or [], ensure_ascii=False)[:1500]
    # text read off the map cannot close the <legend> fence (or open a tag of its own)
    items = (
        items.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
    )
    return render_prompt("map_features_tile", scope=scope, legend=items)


def _system_prompt(kind: str) -> Optional[str]:
    from src.utils.prompt_loader import get_system_prompt

    return get_system_prompt(kind)


def _ask(
    client: Any, prompt: str, img: Image.Image, kind: str
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """(answer, RequestID). A batch-queued request raises ``BatchModeCollecting`` (not an answer);
    any other failure is (None, None) and nothing is recorded, so the map is asked again.
    """
    data = to_base64(img)
    try:
        answer = client.extract_json_with_image_base64(
            prompt=prompt,
            image_base64=data,
            system_prompt=_system_prompt(kind),
            cache_type=kind,
            temperature=0.0,
            use_cache=True,
        )
    except BatchModeCollecting:
        raise
    except Exception as e:  # noqa: BLE001 - one bad call must not stop the other maps
        observe_warn_every(
            "map_features",
            "vision_error",
            key=(type(e).__name__,),
            kind=kind,
            error=type(e).__name__,
            at=error_site(e),
            note="no answer: nothing is recorded, so the map is read again next run",
        )
        return None, None
    if not isinstance(answer, dict):
        from src.extraction import map_depicted

        map_depicted.warn_non_dict_answer(
            "map_features",
            kind,
            answer,
            lambda: map_depicted.evict_vision(
                client, prompt, kind, image_base64=data, temperature=0.0
            ),
        )
        return None, None
    rid = None
    try:
        rid = client.vision_base64_request_id(prompt, data, kind, _system_prompt(kind))
    except Exception:  # noqa: BLE001 - provenance field: unknown is recorded as null
        rid = None
    return answer, rid


def read_map(client: Any, img: Image.Image) -> Optional[Read]:
    """Ask for the legend, then for each tile. None when any call has no answer (the answered ones
    are cached: the next run asks only for the rest). Raises ``BatchModeCollecting`` while a batch
    holds a request."""
    legend, rid = _ask(client, legend_prompt(), img, KIND_LEGEND)
    if legend is None:
        return None
    ids = [rid] if rid else []
    pending, tiles, grid = Pending(), [], tile_grid(img)
    for tid, tile in grid:
        got = pending.call(_ask, client, tile_prompt(legend, tid), tile, KIND_TILE)
        if got is None:
            continue  # queued (raised below) - an error is counted by the length check
        answer, trid = got
        if answer is not None:
            tiles.append((tid, answer))
        if trid:
            ids.append(trid)
    pending.raise_if_queued()
    if len(tiles) != len(grid):
        return None
    from src.extraction import map_depicted

    model = map_depicted.model_for(client, KIND_TILE)
    all_ids = len(ids) == len(grid) + 1  # the legend call and one per tile
    map_depicted.warn_provenance_unknown(
        "map_features", KIND_TILE, ids[0] if all_ids else None, model
    )
    return Read(legend, tiles, ids, model)


# --- assembling the FeatureCollection --------------------------------------------------------


def _text(value: Any, limit: int = MAX_TEXT) -> Optional[str]:
    """Untrusted model text: a short single line, or None."""
    if not isinstance(value, str):
        return None
    return collapse_text(value, limit) or None


def _norm(value: Optional[str]) -> str:
    """A label's identity: letters and digits of any script, case-folded ("Lüttich" != "Luttich")."""
    return re.sub(r"[\W_]", "", (value or "").casefold())


def _labels(raw: Any) -> List[str]:
    """The text labels of a list the model returned (strings, or objects with a ``label``)."""
    out = []
    for item in raw if isinstance(raw, list) else []:
        label = _text(item.get("label") if isinstance(item, dict) else item)
        if label:
            out.append(label)
    return out


def clean_legend(raw: Dict[str, Any]) -> Dict[str, Any]:
    """The legend answer reduced to the schema's fields (model output is untrusted)."""
    items = []
    for item in _items(raw, "legend")[:MAX_LEGEND_ITEMS]:
        if not isinstance(item, dict):
            continue
        items.append(
            {
                "symbol_description": _text(item.get("symbol_description")),
                "meaning": _text(item.get("meaning")),
                "meaning_en": _text(item.get("meaning_en")),
                "date_text": _text(item.get("date_text"), 80),
                "DateID": None,
                "confidence": None,
            }
        )
    return {
        "map_number": _text(raw.get("map_number"), 80),
        "title": _text(raw.get("title")),
        "title_en": _text(raw.get("title_en")),
        "elevation_scale": _text(raw.get("elevation_scale")),
        "distance_scale": _text(raw.get("distance_scale")),
        "legend": items,
    }


def _items(answer: Dict[str, Any], key: str) -> List[Any]:
    value = answer.get(key)
    return value if isinstance(value, list) else []


class _Collected:
    """The features of every tile, merged by name (a label in two overlapping tiles is one)."""

    def __init__(self) -> None:
        self.places: Dict[str, Dict[str, Any]] = {}
        self.units: Dict[str, Dict[str, Any]] = {}
        self.lines: Dict[str, Dict[str, Any]] = {}
        self.areas: Dict[str, Dict[str, Any]] = {}
        self.others: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.dropped = 0

    @staticmethod
    def _add(table: Dict[Any, Dict[str, Any]], key: Any, rec: Dict[str, Any], tid: str):
        if not key:
            return
        kept = table.setdefault(key, {**rec, "tiles": set()})
        for (
            k,
            v,
        ) in rec.items():  # what another tile read that the first did not (a commander)
            if v and not kept.get(k):
                kept[k] = v
        kept["tiles"].add(tid)

    def take(self, tid: str, answer: Dict[str, Any]) -> None:
        for p in _items(answer, "places"):
            self._take_place(tid, p)
        for u in _items(answer, "units"):
            if isinstance(u, dict):
                self._take_unit(tid, u)
        for family, key in (("line", "lines"), ("area", "areas")):
            for item in _items(answer, key):
                if isinstance(item, dict):
                    self._take_line(tid, family, item)
        self._take_others(tid, answer)

    def _take_place(self, tid: str, p: Any) -> None:
        label = _text(p.get("label") if isinstance(p, dict) else p)
        name_en = _text(p.get("name_en")) if isinstance(p, dict) else None
        self._add(self.places, _norm(label), {"label": label, "name_en": name_en}, tid)

    def _take_others(self, tid: str, answer: Dict[str, Any]) -> None:
        for kind, key in (
            ("fortification", "fortifications"),
            ("river", "rivers"),
            ("road", "roads_railroads"),
        ):
            for label in _labels(answer.get(key)):
                self._add(self.others, (kind, _norm(label)), {"label": label}, tid)

    def _take_unit(self, tid: str, u: Dict[str, Any]) -> None:
        label = _text(u.get("label"))
        affiliation = u.get("affiliation")
        anchor = _text(u.get("anchor"))
        date_text = _text(u.get("date_text"), 80)
        # one feature per place and date the unit is shown at
        key = (_norm(label), _norm(anchor), _norm(date_text)) if _norm(label) else None
        self._add(
            self.units,
            key,
            {
                "label": label,
                "affiliation": affiliation if affiliation in _AFFILIATIONS else None,
                "echelon": _text(u.get("echelon"), 40),
                "branch": _text(u.get("branch"), 40),
                "anchor": anchor,
                "date_text": date_text,
                "commander": _text(u.get("commander"), 80),
            },
            tid,
        )

    def _take_line(self, tid: str, family: str, item: Dict[str, Any]) -> None:
        kind = item.get("kind") if family == "line" else "area"
        if family == "line" and kind not in _LINE_KINDS:
            return
        anchors = _labels(item.get("anchors"))[:12]
        if len(anchors) < (3 if kind == "area" else 2):
            self.dropped += (
                1  # a line needs two places, an area three: no geometry, no path
            )
            return
        label, unit = _text(item.get("label")), _text(item.get("unit"))
        date_text = _text(item.get("date_text"), 80)
        rec = {
            "kind": kind,
            "label": label,
            "legend_key": _text(item.get("legend_key")),
            "unit": unit,
            "date_text": date_text,
            "anchors": anchors,
        }
        key: Tuple[str, ...] = (str(kind), _norm(label), _norm(unit), _norm(date_text))
        key += tuple(_norm(a) for a in anchors)
        self._add(self.lines if family == "line" else self.areas, key, rec, tid)


def _props(
    map_id: str, kind: str, key_label: Any, rec: Dict[str, Any]
) -> Dict[str, Any]:
    from src.utils.deterministic_ids import map_feature_id

    return {
        "FeatureID": map_feature_id(map_id, kind, key_label),
        "feature_kind": kind,
        "original_label": rec.get("label"),
        "source": "map",
        "confidence": None,
        "legend_key": rec.get("legend_key"),
        "tile_id": ",".join(sorted(rec["tiles"])),
        "coordinate_source": "none",
        "PlaceID": None,
        "GroupID": None,
        "DateID": None,
        "DateIDs": None,
        "dtg": rec.get("date_text"),  # the date or span the map states for it, verbatim
    }


def _anchors(labels: List[str]) -> List[Dict[str, Any]]:
    return [{"label": a, "PlaceID": None} for a in labels]


def _feature(props: Dict[str, Any]) -> Dict[str, Any]:
    return {"type": "Feature", "geometry": None, "properties": props}


def _fold_partial_units(units: Dict[Any, Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Overlapping tiles may read one unit with its place or date in one tile and without in the
    other: a unit read with neither is folded into the one read with them (same label), so it is
    one feature."""
    full: Dict[str, Dict[str, Any]] = {}
    for (label, anchor, date), rec in units.items():
        if anchor or date:
            full.setdefault(label, rec)
    out = []
    for (label, anchor, date), rec in units.items():
        if not (anchor or date) and label in full:
            full[label]["tiles"] |= rec["tiles"]
            if rec.get("commander") and not full[label].get("commander"):
                full[label]["commander"] = rec["commander"]
            continue
        out.append(rec)
    return out


def _boundaries(c: _Collected) -> Dict[str, set]:
    """Each unit label written on this map's boundary lines ("505|507" -> 505 and 507), with the
    places that boundary runs past."""
    out: Dict[str, set] = {}
    for rec in c.lines.values():
        if rec["kind"] != "unit_boundary" or not rec.get("label"):
            continue
        for side in str(rec["label"]).split("|"):
            if _norm(side):
                out.setdefault(_norm(side), set()).update(
                    _norm(a) for a in rec["anchors"]
                )
    return out


def _is_boundary_label(rec: Dict[str, Any], boundaries: Dict[str, set]) -> bool:
    """A "unit" that is only the number written beside a boundary line: its label is a side of a
    boundary, and it is placed nowhere or on that boundary (a regiment drawn elsewhere is kept).
    """
    along = boundaries.get(_norm(rec["label"]))
    return along is not None and (
        not rec.get("anchor") or _norm(rec["anchor"]) in along
    )


def _place_features(map_id: str, c: _Collected) -> List[Dict[str, Any]]:
    out = []
    for (
        rec
    ) in c.places.values():  # a town named like its river is kept (Vire, Orne, Douve)
        p = _props(map_id, "place", rec["label"], rec)
        p["additionalInformation"] = rec.get(
            "name_en"
        )  # place features: the English name
        out.append(_feature(p))
    return out


def _unit_features(map_id: str, c: _Collected) -> List[Dict[str, Any]]:
    boundaries = _boundaries(c)
    out, dropped = [], []
    for rec in _fold_partial_units(c.units):
        if _is_boundary_label(rec, boundaries):
            dropped.append(
                rec["label"]
            )  # the number beside a boundary line, not a unit
            continue
        key = f"{rec['label']}@{rec['anchor'] or ''}@{rec['date_text'] or ''}"
        p = _props(map_id, "unit_position", key, rec)
        commander = rec.get("commander")
        p.update(
            affiliation=rec["affiliation"],
            echelon=rec["echelon"],
            branch=rec["branch"],
            anchors=_anchors([rec["anchor"]] if rec["anchor"] else []),
            # unit features: the commander printed with it (map text, a person, not a unit)
            additionalInformation=f"commander: {commander}" if commander else None,
        )
        out.append(_feature(p))
    if dropped:
        observe(
            "map_features",
            "boundary_labels",
            status="ok",
            map=map_id,
            dropped=len(dropped),
            labels=",".join(sorted(set(dropped)))[:200],
            note="numbers written beside a boundary line, read as units",
        )
    return out


def _line_features(map_id: str, c: _Collected) -> List[Dict[str, Any]]:
    out = []
    for rec in [*c.lines.values(), *c.areas.values()]:
        parts = [rec["label"], rec["unit"], rec["date_text"], *rec["anchors"]]
        key = "|".join(str(x or "") for x in parts)
        p = _props(map_id, rec["kind"], key, rec)
        # the unit making a movement (or holding a line) is linked like a unit position
        p.update(anchors=_anchors(rec["anchors"]), uniqueDesignation=rec["unit"])
        out.append(_feature(p))
    return out


def _features(map_id: str, c: _Collected) -> List[Dict[str, Any]]:
    others = [
        _feature(_props(map_id, k, r["label"], r)) for (k, _n), r in c.others.items()
    ]
    return [
        *_place_features(map_id, c),
        *_unit_features(map_id, c),
        *_line_features(map_id, c),
        *others,
    ]


def to_feature_collection(
    map_id: str, read: Read, *, image_url: Optional[str], found_in: Optional[str]
) -> Dict[str, Any]:
    """One deduplicated FeatureCollection from the legend and every tile (ids and geometry are
    filled by ``map_feature_links``)."""
    collected = _Collected()
    for tid, answer in read.tiles:
        collected.take(tid, answer)
    legend = clean_legend(read.legend)
    every = _features(map_id, collected)
    kept = every[:MAX_FEATURES]
    cut = len(every) - len(kept)
    if cut or collected.dropped:
        observe_warn_counted(
            "map_features",
            "features_dropped",
            key=("over_cap" if cut else "no_geometry",),
            note=f"map {map_id}: kept {len(kept)} features, dropped {cut} past the cap of "
            f"{MAX_FEATURES} and {collected.dropped} lines/areas with too few anchors. "
            + (
                "The map is marked read with features_truncated=true (not re-read); raise "
                "MAX_FEATURES and clear its features_provenance, or re-read it with tiles"
                if cut
                else "Check the map's legend and tiles if lines/areas are missing"
            ),
            map_id=map_id,
            kept=len(kept),
            dropped_over_cap=cut,
            dropped_no_geometry=collected.dropped,
        )
    return {
        "type": "FeatureCollection",
        "MapID": map_id,
        "map_number": legend["map_number"],
        "map_title": legend["title"],
        "title_en": legend["title_en"],
        "legend": legend["legend"],
        "elevation_scale": legend["elevation_scale"],
        "distance_scale": legend["distance_scale"],
        "features": kept,
        "provenance": {
            "model": read.model,
            "request_ids": read.request_ids,
            "image_url": (image_url or "")[:2000] or None,
            "found_in": found_in or None,
            "read_at": utc_now_iso(),
            "tiles": len(read.tiles),
            **({"features_truncated": True, "features_dropped": cut} if cut else {}),
        },
    }


# --- the Phase 3 step ------------------------------------------------------------------------


def _read_one(
    linker: Any,
    map_file: Path,
    rec: Dict[str, Any],
    client: Any,
    summary: Dict[str, int],
) -> None:
    """Read one map and persist its features. Counts in ``summary``; a queued batch request
    propagates for the caller to collect."""
    from src.extraction import map_feature_links

    path = image_path(linker.out / "maps", rec)
    img = open_image(path) if path else None
    if img is None:
        if path is None:
            observe_warn(
                "map_features",
                "no_image",
                note="the Map record has no image file here, so its interior is not read; the "
                "Phase 3 download fetches it from S3 (check output/maps/files)",
                map_id=rec.get("MapID"),
            )
        summary["skipped"] += 1
        return
    book = str(rec.get("source_book") or "")
    with book_scope(book):
        read = read_map(client, img)
    if read is None:
        summary["skipped"] += 1
        return
    fc = to_feature_collection(
        str(rec["MapID"]), read, image_url=rec.get("source_url"), found_in=book
    )
    linker.start_map(book)
    stats = map_feature_links.persist(linker, map_file, rec, fc)
    summary["read" if stats["complete"] else "incomplete"] += 1
    summary["features"] += stats["features"]
    summary["unresolved"] += stats["unresolved"]


def _due_maps(out: Path, cap: int) -> List[Tuple[Path, Dict[str, Any]]]:
    """The maps whose interior is still to be read, at most ``cap`` (the rest wait, said)."""
    due: List[Tuple[Path, Dict[str, Any]]] = []
    for map_file in sorted((out / "maps").glob("*.json")):
        rec = load_json(map_file) if map_file.name != "index.json" else None
        if not isinstance(rec, dict) or not needs_features(rec):
            continue
        if len(due) >= cap:
            observe_warn(
                "map_features",
                "cap_hit",
                note=f"only {cap} maps are read per run (each costs 2-5 Grok vision calls); the "
                "rest are read next run. Raise map_features.max_maps_per_run to read more",
                cap=cap,
            )
            break
        due.append((map_file, rec))
    return due


def read_pending_maps(
    out: Path, grok_client: Any, config: Dict[str, Any]
) -> Dict[str, int]:
    """Phase 3 step: read the interior of every map that needs it (up to the per-run cap). Returns
    the summary. Raises ``BatchModeCollecting`` at the end while requests are queued."""
    from src.extraction.map_feature_links import Linker

    cfg = config.get("map_features", {}) if isinstance(config, dict) else {}
    keys = ("maps", "read", "incomplete", "features", "unresolved", "skipped")
    summary: Dict[str, int] = {k: 0 for k in keys}
    if not cfg.get("enabled", False):  # paid vision: on only by config (owner's go)
        observe(
            "map_features",
            "skipped",
            status="ok",
            reason="disabled",
            note=(
                "set map_features.enabled to read the interior of maps (2-5 Grok "
                "vision calls each, once)"
            ),
        )
        return summary
    due = _due_maps(out, int(cfg.get("max_maps_per_run", DEFAULT_MAX_MAPS_PER_RUN)))
    pending, linker = Pending(), Linker(
        out, grok_client=grok_client
    )  # one linker per run: indexes are read once
    for map_file, rec in due:
        summary["maps"] += 1
        pending.call(_read_one, linker, map_file, rec, grok_client, summary)
    _summarise(summary, bool(pending))
    pending.raise_if_queued()
    return summary


def _summarise(summary: Dict[str, int], queued: bool) -> None:
    if (
        summary["maps"]
        and not (summary["read"] or summary["incomplete"])
        and not queued
    ):
        observe_warn(
            "map_features",
            "none_read",
            note=f"none of the {summary['maps']} maps due were read (see the vision_error / "
            "no_image / image_unreadable lines above); they are tried again next run",
            maps=summary["maps"],
        )
    observe(
        "map_features",
        "summary",
        maps=summary["maps"],
        read=summary["read"],
        incomplete=summary["incomplete"],
        features=summary["features"],
        unresolved=summary["unresolved"],
        skipped=summary["skipped"],
    )
