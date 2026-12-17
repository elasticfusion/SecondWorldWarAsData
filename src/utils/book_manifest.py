"""Per-book entity manifest — tracks which entity files belong to which book.

DynamoDB (AWS mode): key = book_manifest#{book}#{entity_type}, value = list of filenames
Local (filesystem mode): output/.manifests/{book}/{entity_type}.json = list of filenames

Used by Phase 3 scoped downloads to avoid fetching the entire entity corpus.
"""

import json
import logging
import threading
from pathlib import Path
from typing import Dict, List, Optional

from src.ingestion.book_slug import is_safe_slug
from src.utils.file_lock import locked_json
from src.utils.text_utils import safe_path_segment

logger = logging.getLogger(__name__)

# The entity types whose files are registered per book (batch_parallel._register_entity; images:
# images._extract_one_image) - what a book-scoped Phase 3 download takes from the manifest. Shared
# (cross-book) types are not here: Phase 3 downloads them in full (ecs_entrypoint._PHASE3_CROSS_BOOK_DIRS).
MANIFESTED_ENTITY_TYPES = (
    "people",
    "people_groups",
    "places",
    "dates",
    "equipment",
    "weather",
    "logistics",
    "casualties",
    "bibliography",
    "images",
)


def _manifest_error(event: str, book: str, entity_type: str, exc: Exception) -> None:
    """A manifest read/write that failed: the book's scoped Phase 3 download would miss files
    (one alert per book per 300 s)."""
    from src.utils.observe import observe_error

    observe_error(
        "book_manifest",
        event,
        book=book,
        entity=entity_type,
        error=type(exc).__name__,
        note="the book manifest is incomplete, so its Phase 3 download can miss entity files. "
        "Check DynamoDB access (CACHE_TABLE / IAM) or the output/.manifests file, then re-run "
        "Phase 2 for the book: registering its entities rebuilds the manifest",
    )


def _segment(name: str) -> str:
    """``name`` as ONE local path segment. A safe slug (immutable, never renamed) is returned as it
    is; anything else (a separator, ``..``, control characters) is reduced so it cannot leave
    ``.manifests``."""
    if is_safe_slug(name):
        return name
    return safe_path_segment(name, "unknown", strip="", collapse=False).replace(
        "..", "_"
    )


class BookManifest:
    """Track entity files per book."""

    def __init__(self, dynamo_table=None, local_dir: Optional[Path] = None):
        self._table = dynamo_table
        self._local_dir = local_dir

    def register(self, book: str, entity_type: str, filename: str) -> None:
        """Register an entity file as belonging to a book."""
        if self._table:
            self._register_dynamo(book, entity_type, filename)
        elif self._local_dir:
            self._register_local(book, entity_type, filename)

    def get_files(self, book: str, entity_type: str) -> List[str]:
        """Get all entity filenames for a book + entity type."""
        if self._table:
            return self._get_dynamo(book, entity_type)
        if self._local_dir:
            return self._get_local(book, entity_type)
        return []

    def get_all_files(self, book: str) -> dict:
        """Get all entity filenames for a book, keyed by entity type."""
        result = {}
        for et in MANIFESTED_ENTITY_TYPES:
            files = self.get_files(book, et)
            if files:
                result[et] = files
        return result

    def books_listing(self, entity_type: str, names: List[str]) -> Dict[str, List[str]]:
        """``{file name: [books whose manifest of entity_type lists it]}`` for ``names`` (only the
        names some book lists). Read BEFORE a merge so its undo can list the merged-away file in
        those books again. Raises on a store error (the caller reports it)."""
        wanted = {n for n in names if n}
        found: Dict[str, List[str]] = {}
        if not wanted:
            return found
        for book, listed in self._manifests_of(entity_type):
            for name in wanted & listed:
                found.setdefault(name, []).append(book)
        return found

    def _manifests_of(self, entity_type: str):
        """(book, listed file names) of every book's manifest of ``entity_type``."""
        if self._table:
            from src.utils.ddb_scan import scan_prefix

            head, suffix = "book_manifest#", f"#{entity_type}"
            for item in scan_prefix(self._table, head):
                key = str(item["cache_key"])
                if key.endswith(suffix):
                    names = {str(n) for n in item.get("filenames") or ()}
                    yield key[len(head) : -len(suffix)], names
        elif self._local_dir:
            for path in sorted(
                (self._local_dir / ".manifests").glob(f"*/{entity_type}.json")
            ):
                data = json.loads(path.read_text(encoding="utf-8"))
                yield path.parent.name, set(data) if isinstance(data, list) else set()

    def repoint(self, entity_type: str, moves: Dict[str, str]) -> int:
        """Replace each merged-away file name (a key of ``moves``) by its survivor in EVERY book's
        manifest of ``entity_type`` (D26-3). Returns how many manifests changed. The survivor is
        added first, so a failure part-way never leaves a book with neither. Raises on a store
        error (the caller reports it)."""
        moves = {o: n for o, n in moves.items() if o and n and o != n}
        if not moves:
            return 0
        if self._table:
            return self._repoint_dynamo(entity_type, moves)
        if self._local_dir:
            return self._repoint_local(entity_type, moves)
        return 0

    def _repoint_dynamo(self, entity_type: str, moves: Dict[str, str]) -> int:
        from src.utils.ddb_scan import scan_prefix

        table = self._table
        if table is None:
            raise RuntimeError("_repoint_dynamo needs a DynamoDB table")
        changed = 0
        suffix = f"#{entity_type}"
        for item in scan_prefix(table, "book_manifest#"):
            key = str(item["cache_key"])
            if not key.endswith(suffix):
                continue
            names = {str(n) for n in item.get("filenames") or ()}
            hit = {o: moves[o] for o in names if o in moves}
            if not hit:
                continue
            table.update_item(  # survivor first: never a moment with neither
                Key={"cache_key": key},
                UpdateExpression="ADD filenames :n",
                ExpressionAttributeValues={":n": set(hit.values())},
            )
            table.update_item(
                Key={"cache_key": key},
                UpdateExpression="DELETE filenames :o",
                ExpressionAttributeValues={":o": set(hit)},
            )
            changed += 1
        return changed

    def _repoint_local(self, entity_type: str, moves: Dict[str, str]) -> int:
        if self._local_dir is None:
            raise RuntimeError("_repoint_local needs a local directory")
        changed = 0
        for path in sorted(
            (self._local_dir / ".manifests").glob(f"*/{entity_type}.json")
        ):
            with locked_json(path) as (data, save):
                names = set(data) if isinstance(data, list) else set()
                hit = {o: moves[o] for o in names if o in moves}
                if hit:
                    save(sorted((names - set(hit)) | set(hit.values())))
                    changed += 1
        return changed

    # --- DynamoDB ---

    def _make_key(self, book: str, entity_type: str) -> str:
        return f"book_manifest#{book}#{entity_type}"

    def _register_dynamo(self, book: str, entity_type: str, filename: str) -> None:
        key = self._make_key(book, entity_type)
        try:
            self._table.update_item(
                Key={"cache_key": key},
                UpdateExpression="ADD filenames :f",
                ExpressionAttributeValues={":f": {filename}},
            )
        except Exception as e:
            _manifest_error("register_failed", book, entity_type, e)

    def _get_dynamo(self, book: str, entity_type: str) -> List[str]:
        key = self._make_key(book, entity_type)
        try:
            resp = self._table.get_item(Key={"cache_key": key}, ConsistentRead=True)
            item = resp.get("Item")
            if item:
                return list(item.get("filenames", set()))
        except Exception as e:
            _manifest_error("read_failed", book, entity_type, e)
        return []

    # --- Local filesystem ---

    def _local_path(self, book: str, entity_type: str) -> Path:
        if self._local_dir is None:
            raise RuntimeError("_local_path needs a local directory")
        d = self._local_dir / ".manifests" / _segment(book)
        d.mkdir(parents=True, exist_ok=True)
        return d / f"{_segment(entity_type)}.json"

    def _register_local(self, book: str, entity_type: str, filename: str) -> None:
        """Add ``filename`` under the file's lock, so concurrent threads (or processes) never lose
        an entry to a read-modify-write race."""
        path = self._local_path(book, entity_type)
        try:
            with locked_json(path) as (data, save):
                names = set(data) if isinstance(data, list) else set()
                names.add(filename)
                save(sorted(names))
        except Exception as e:  # noqa: BLE001 - observed; the entry is not recorded
            _manifest_error("register_failed", book, entity_type, e)

    def _get_local(self, book: str, entity_type: str) -> List[str]:
        path = self._local_path(book, entity_type)
        if not path.exists():
            return []
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (
            Exception
        ) as e:  # noqa: BLE001 - observed: an empty list means "no files"
            _manifest_error("read_failed", book, entity_type, e)
            return []


def get_book_manifest(output_dir: Optional[Path] = None) -> BookManifest:
    """Factory: returns DynamoDB-backed manifest in AWS mode, local otherwise."""
    from src.utils.aws_clients import cache_table_or_none
    from src.utils.config import load_config

    table = cache_table_or_none(load_config())
    if table is not None:
        return BookManifest(dynamo_table=table)

    return BookManifest(local_dir=output_dir or Path("output"))


# --- merges noted while a phase runs, applied once (D26-3) ---------------------------------------
# A merge deletes the merged-away entity file; a book's manifest still lists it, so that book's
# scoped Phase 3 download would ask for a deleted file and never get the survivor. The merge sites
# note (entity, old file, surviving file); one flush applies them all with one scan of the table.
_moves: Dict[str, Dict[str, str]] = {}
_moves_lock = threading.Lock()


def note_move(entity_type: str, old_name: str, new_name: str) -> None:
    """Note that ``old_name`` was merged into ``new_name``. A chain (A into B, then B into C) ends
    at C."""
    if not old_name or not new_name or old_name == new_name:
        return
    with _moves_lock:
        moves = _moves.setdefault(entity_type, {})
        new_name = moves.get(
            new_name, new_name
        )  # the survivor was itself merged away already
        for o, n in moves.items():
            if n == old_name:
                moves[o] = new_name
        moves[old_name] = new_name


def discard_moves() -> None:
    """Forget the noted moves (the merge that noted them was not completed)."""
    with _moves_lock:
        _moves.clear()


def _sample(pending: Dict[str, Dict[str, str]], limit: int = 5) -> str:
    """The first noted pairs, 'entity:old>new', for the failure alert."""
    pairs = [f"{e}:{o}>{n}" for e, m in sorted(pending.items()) for o, n in m.items()]
    return ";".join(pairs[:limit])[:600]


def _apply_moves(
    manifest: Optional[BookManifest], pending: Dict[str, Dict[str, str]]
) -> int:
    manifest = manifest or get_book_manifest()
    return sum(manifest.repoint(e, m) for e, m in pending.items())


def _drop_applied(pending: Dict[str, Dict[str, str]]) -> None:
    with _moves_lock:
        for entity, moves in pending.items():
            current = _moves.get(entity, {})
            for old, target in moves.items():
                if (
                    current.get(old) == target
                ):  # re-noted to a new survivor meanwhile: keep it
                    del current[old]


def flush_moves(manifest: Optional[BookManifest] = None) -> int:
    """Apply the noted moves to every book's manifest. Returns the manifests changed. A failure is
    an error alert and the moves stay noted (a later flush in this process retries them).
    """
    from src.utils.observe import observe, observe_error

    with _moves_lock:
        pending = {e: dict(m) for e, m in _moves.items() if m}
    if not pending:
        return 0
    count = sum(len(m) for m in pending.values())
    try:
        changed = _apply_moves(manifest, pending)
    except Exception as e:  # noqa: BLE001 - alerted with the way out
        observe_error(
            "book_manifest",
            "repoint_failed",
            note=f"a merge could not be applied to the book manifests ({type(e).__name__}); a "
            "book that listed a merged-away record will fail its Phase 3 download of it. Check "
            "DynamoDB access, then repoint each pair with `python3 scripts/repoint_manifest.py "
            "<entity> <merged-away file> <surviving file>` (the pairs are in moves_sample)",
            moves=count,
            moves_sample=_sample(pending),
            error=type(e).__name__,
        )
        return 0
    _drop_applied(pending)
    observe("book_manifest", "repointed", moves=count, manifests_changed=changed)
    return changed
