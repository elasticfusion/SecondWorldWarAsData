#!/usr/bin/env python3
"""Generate TypedDict stubs (src/types.py) from the enforced output schemas.

The source is ``src/schemas/entity_registry`` (the schemas the central write guard enforces, i.e.
the real corpus contract), not the pre-refactor ``src/json_schemas`` shapes.
"""

import sys
from pathlib import Path
from typing import Any, Dict

# Repo root on sys.path so `src.*` imports work when run as `python3 scripts/<name>.py`.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.schemas.entity_registry import ENTITY_REGISTRY, load_schema  # noqa: E402
from src.utils.type_stub_generator import generate_all_stubs  # noqa: E402

OUTPUT_PATH = Path(__file__).parent.parent / "src" / "types.py"


def registry_schemas() -> Dict[str, Dict[str, Any]]:
    """Entity name -> its enforced output schema, for every registered entity type."""
    return {spec.name: load_schema(spec) for spec in ENTITY_REGISTRY}


def main(output_path: Path = OUTPUT_PATH) -> int:
    """Generate type stubs."""
    schemas = registry_schemas()
    output_path.write_text(generate_all_stubs(schemas))
    print(f"✓ Generated type stubs: {output_path}")
    print(f"  Classes: {len(schemas)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
