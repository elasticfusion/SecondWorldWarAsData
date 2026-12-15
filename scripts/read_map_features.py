#!/usr/bin/env python3
"""Read ONE map image with Grok vision into a GeoJSON FeatureCollection (D23). Operator tool.

    python3 scripts/read_map_features.py output/maps/files/map_III.jpg [--out features.json] [--yes]

This is the production reader (``src/extraction/map_features``) run on a local image: the legend
call, then the tile calls, merged into one FeatureCollection and checked against the map_features
schema. It links nothing and creates no records, so it is the safe way to judge the reading of a
map. Each run costs Grok credit (2 to 5 vision calls; answers are cached), so it asks first unless
``--yes`` is given.
"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _check(fc) -> bool:
    """Say whether the collection fits the map_features schema (and warn of cut features)."""
    from src.schemas.schema_contract import _first_error

    if getattr(fc, "features_cut", 0):
        print(
            f"WARNING: {fc.features_cut} features past the cap were dropped "
            "(the production step would not mark this map read)"
        )
    problem = _first_error("map_features", fc)
    print(
        f"schema: INVALID -> {problem}; nothing written" if problem else "schema: valid"
    )
    return not problem


def _kind_counts(fc) -> dict:
    kinds: dict = {}
    for f in fc["features"]:
        k = f["properties"]["feature_kind"]
        kinds[k] = kinds.get(k, 0) + 1
    return kinds


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("image", type=Path)
    ap.add_argument("--out", type=Path, help="default: <image>.features.json")
    ap.add_argument(
        "--map-id",
        help="the Map record's MapID (a ULID); default: a new ULID, for a throwaway reading",
    )
    ap.add_argument("--yes", action="store_true", help="do not ask before spending")
    args = ap.parse_args(argv)
    if not args.image.is_file():
        print(f"no such image: {args.image}")
        return 1

    from dotenv import load_dotenv

    load_dotenv(dotenv_path=".env")
    from src.extraction import map_features
    from src.grok_client import GrokClient
    from src.schemas import is_ulid
    from src.utils.ids import new_ulid

    map_id = args.map_id or new_ulid()
    if not is_ulid(map_id):
        print(f"--map-id is not a ULID: {map_id}")
        return 1

    img = map_features.open_image(args.image)
    if img is None:
        return 1
    calls = 1 + len(map_features.tile_grid(img))
    print(f"{args.image}: {img.size[0]}x{img.size[1]} -> {calls} vision call(s)")
    if not args.yes and input("Spend that much Grok credit? [y/N] ").lower() != "y":
        return 0
    read = map_features.read_map(
        GrokClient(cache_dir=Path("cache/api")), img
    )  # the map pipeline's cache (map_link_source)
    if read is None:
        print(
            "no answer for at least one call; nothing written (answered calls are cached)"
        )
        return 1
    fc = map_features.to_feature_collection(
        map_id, read, image_url=str(args.image), found_in=None
    )
    if not _check(fc):
        return 1
    out = args.out or args.image.with_suffix(".features.json")
    out.write_text(json.dumps(fc, indent=2, ensure_ascii=False), encoding="utf-8")
    kinds = _kind_counts(fc)
    print(
        f"map: {fc['map_number']} {fc['map_title']}\nlegend items: {len(fc['legend'])}"
    )
    print(f"features: {kinds}\nwritten: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
