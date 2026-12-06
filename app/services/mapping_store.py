"""
Mapping store.

Album -> hierarchical-tag mappings live in a small SQLite database
(`/config/mappings.db`, overridable via MAPPING_DB) instead of JSON files, so
each tag can carry metadata (currently: when it was added and last changed).

Model
-----
* A **mapping set** is one named tree of tags. Set names are the same strings
  `mapping_file` uses in user_config.json (e.g. `mapping.json`,
  `mapping-alice.json`), so existing configs keep working unchanged. Absent a
  `mapping_file`, a user gets the set named after MAPPING_FILE's basename.
* A **tag** row has a parent (NULL = top level) and a `position` among its
  siblings. Sibling order matters: album matching walks the tree in order and
  the first match wins (see immich_service.find_hierarchical_tag).

Migration from JSON
-------------------
The first time a set is read and it isn't in the database yet, the JSON file
of the same name is imported (if it exists). After that the database is the
source of truth and the JSON file is no longer read; it's left in place as a
backup. JSON is still accepted/produced at the API edge (import/export).

Saving
------
Saves take a whole tree. Nodes that carry an `id` update the existing row
(so renames and moves keep `created_at`); nodes without one are inserted;
rows missing from the tree are deleted. Everything runs in one transaction.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
from contextlib import closing
from datetime import datetime, timezone

logger = logging.getLogger("MappingStore")

MAPPING_FILE = os.environ.get("MAPPING_FILE", os.path.join("/config", "mapping.json"))
DB_FILE = os.environ.get(
    "MAPPING_DB", os.path.join(os.path.dirname(MAPPING_FILE) or ".", "mappings.db")
)
DEFAULT_SET = os.path.basename(MAPPING_FILE)

# Bump and append to _MIGRATIONS to evolve the schema (e.g. new tag metadata
# columns). Each entry upgrades from version i to i + 1.
_MIGRATIONS = [
    """
    CREATE TABLE mapping_sets (
        name          TEXT PRIMARY KEY,
        created_at    TEXT NOT NULL,
        imported_from TEXT
    );
    CREATE TABLE tags (
        id         INTEGER PRIMARY KEY,
        set_name   TEXT NOT NULL REFERENCES mapping_sets(name) ON DELETE CASCADE,
        parent_id  INTEGER REFERENCES tags(id) ON DELETE CASCADE,
        name       TEXT NOT NULL,
        position   INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE INDEX tags_by_parent ON tags(set_name, parent_id, position);
    """,
]

_migrate_lock = threading.Lock()
_migrated_path = None


class MappingError(ValueError):
    """A submitted tree (or imported JSON) is structurally invalid."""


class MappingSetNotFound(LookupError):
    """Neither the database nor a JSON file has this set."""


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_label(value):
    # Same rule as immich_service._normalize_label (kept local to avoid an
    # import cycle): sibling names may not collide case/whitespace-insensitively.
    return " ".join(str(value).strip().split()).casefold()


def _connect():
    global _migrated_path
    directory = os.path.dirname(DB_FILE)
    if directory:
        os.makedirs(directory, exist_ok=True)
    # isolation_level=None: we issue BEGIN/COMMIT ourselves so writes can take
    # the lock up front (BEGIN IMMEDIATE) and re-check state inside it.
    conn = sqlite3.connect(DB_FILE, timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    if _migrated_path != DB_FILE:
        with _migrate_lock:
            _migrate(conn)
            _migrated_path = DB_FILE
    return conn


def _migrate(conn):
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    for target, script in enumerate(_MIGRATIONS[version:], start=version + 1):
        logger.info(f"Migrating mapping database to schema v{target}: {DB_FILE}")
        conn.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {target};\nCOMMIT;")


def _set_exists(conn, name):
    return conn.execute("SELECT 1 FROM mapping_sets WHERE name = ?", (name,)).fetchone() is not None


# ---------------------------------------------------------------------------
# JSON <-> tree conversion
# ---------------------------------------------------------------------------

def nodes_from_json(data, path=""):
    """
    Convert the legacy JSON shape (nested objects with `{}` or `[list]`
    leaves) into editor-style nodes: [{"name", "children": [...]}].
    """
    if not isinstance(data, dict):
        raise MappingError(
            f"Value at '{path}' must be an object." if path
            else "Mapping must be a JSON object at the top level."
        )
    nodes = []
    for key, value in data.items():
        here = f"{path}/{key}" if path else key
        if isinstance(value, dict):
            children = nodes_from_json(value, here)
        elif isinstance(value, list):
            if not all(isinstance(c, str) for c in value):
                raise MappingError(f"List entries under '{here}' must be strings.")
            children = [{"name": c, "children": []} for c in value]
        else:
            raise MappingError(
                f"Value at '{here}' must be an object or a list of strings, "
                f"got {type(value).__name__}."
            )
        nodes.append({"name": key, "children": children})
    return nodes


def _tree_to_json(nodes):
    return {n["name"]: _tree_to_json(n["children"]) for n in nodes}


# ---------------------------------------------------------------------------
# Read
# ---------------------------------------------------------------------------

def _read_tree(conn, name):
    rows = conn.execute(
        "SELECT id, parent_id, name, position, created_at, updated_at "
        "FROM tags WHERE set_name = ? ORDER BY position, id",
        (name,),
    ).fetchall()
    by_parent = {}
    for r in rows:
        by_parent.setdefault(r["parent_id"], []).append(r)

    def build(parent_id):
        return [
            {
                "id": r["id"],
                "name": r["name"],
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
                "children": build(r["id"]),
            }
            for r in by_parent.get(parent_id, [])
        ]

    return build(None)


def _import_json_if_needed(conn, name, source_path):
    """Import `source_path` as set `name` if the set doesn't exist yet."""
    if _set_exists(conn, name) or not source_path or not os.path.isfile(source_path):
        return False
    try:
        with open(source_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except ValueError as e:
        raise MappingError(f"Can't import {source_path}: invalid JSON ({e})") from e
    nodes = nodes_from_json(data)
    try:
        _validate_nodes(nodes)
    except MappingError as e:
        raise MappingError(f"Can't import {source_path}: {e}") from e
    conn.execute("BEGIN IMMEDIATE")
    try:
        if _set_exists(conn, name):  # someone else imported it meanwhile
            conn.execute("ROLLBACK")
            return False
        _write_tree(conn, name, nodes, imported_from=source_path)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    logger.info(
        f"Imported mapping set '{name}' from {source_path}. The database is now the "
        f"source of truth; that JSON file is kept as a backup but no longer read."
    )
    return True


def get_set(name, source_path=None):
    """
    Return {"name", "exists", "created_at", "imported_from", "tags"} for the
    editor. Imports from `source_path` on first access. A set that exists
    nowhere comes back empty with exists=False (it's created on first save).
    """
    with closing(_connect()) as conn:
        _import_json_if_needed(conn, name, source_path)
        row = conn.execute(
            "SELECT created_at, imported_from FROM mapping_sets WHERE name = ?", (name,)
        ).fetchone()
        return {
            "name": name,
            "exists": row is not None,
            "created_at": row["created_at"] if row else None,
            "imported_from": row["imported_from"] if row else None,
            "tags": _read_tree(conn, name) if row else [],
        }


def load_mapping(name, source_path=None):
    """
    The nested-dict shape find_hierarchical_tag() walks. Raises
    MappingSetNotFound if the set exists neither in the DB nor as JSON, so a
    typo'd `mapping_file` fails loudly instead of silently mapping nothing.
    """
    with closing(_connect()) as conn:
        _import_json_if_needed(conn, name, source_path)
        if not _set_exists(conn, name):
            raise MappingSetNotFound(
                f"Mapping set '{name}' not found in {DB_FILE}"
                + (f" and no JSON file at {source_path}" if source_path else "")
            )
        return _tree_to_json(_read_tree(conn, name))


def export_json(name, source_path=None):
    """Legacy nested-JSON view of a set ({} if it doesn't exist yet)."""
    return _tree_to_json(get_set(name, source_path)["tags"])


def list_sets():
    with closing(_connect()) as conn:
        return [r["name"] for r in conn.execute("SELECT name FROM mapping_sets ORDER BY name")]


# ---------------------------------------------------------------------------
# Write
# ---------------------------------------------------------------------------

def _validate_nodes(nodes, path=""):
    if not isinstance(nodes, list):
        raise MappingError(f"Children of '{path}' must be a list." if path else "Tags must be a list.")
    seen = {}
    for node in nodes:
        if not isinstance(node, dict):
            raise MappingError(f"Every tag under '{path or '(top level)'}' must be an object.")
        name = node.get("name")
        if not isinstance(name, str) or not name.strip():
            raise MappingError(f"A tag under '{path or '(top level)'}' has an empty name.")
        name = name.strip()
        here = f"{path}/{name}" if path else name
        if "/" in name:
            raise MappingError(f"Tag name '{here}' contains '/', which separates tag levels.")
        key = _normalize_label(name)
        if key in seen:
            raise MappingError(
                f"'{seen[key]}' and '{name}' under '{path or '(top level)'}' are the same name."
            )
        seen[key] = name
        node_id = node.get("id")
        if node_id is not None and (not isinstance(node_id, int) or isinstance(node_id, bool)):
            raise MappingError(f"Tag '{here}' has an invalid id.")
        _validate_nodes(node.get("children", []), here)


def _write_tree(conn, name, nodes, imported_from=None):
    """Diff-apply `nodes` to set `name`. Caller owns the transaction."""
    now = _now()
    if not _set_exists(conn, name):
        conn.execute(
            "INSERT INTO mapping_sets (name, created_at, imported_from) VALUES (?, ?, ?)",
            (name, now, imported_from),
        )
    existing = {
        r["id"]: r
        for r in conn.execute(
            "SELECT id, parent_id, name, position FROM tags WHERE set_name = ?", (name,)
        )
    }
    kept = set()

    def apply(children, parent_id):
        for position, node in enumerate(children):
            tag_name = node["name"].strip()
            node_id = node.get("id")
            # An id we don't know (deleted elsewhere, or from another set) is
            # treated as a new tag rather than an error.
            row = existing.get(node_id) if node_id not in kept else None
            if row is None:
                cur = conn.execute(
                    "INSERT INTO tags (set_name, parent_id, name, position, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (name, parent_id, tag_name, position, now, now),
                )
                node_id = cur.lastrowid
            else:
                renamed_or_moved = row["name"] != tag_name or row["parent_id"] != parent_id
                if renamed_or_moved:
                    conn.execute(
                        "UPDATE tags SET name = ?, parent_id = ?, position = ?, updated_at = ? WHERE id = ?",
                        (tag_name, parent_id, position, now, node_id),
                    )
                elif row["position"] != position:  # reordering isn't an edit of the tag
                    conn.execute("UPDATE tags SET position = ? WHERE id = ?", (position, node_id))
            kept.add(node_id)
            apply(node.get("children", []), node_id)

    apply(nodes, None)

    # Deletes go last: children that moved out from under a deleted parent
    # have already been re-parented, so the cascade only removes true orphans.
    for stale in set(existing) - kept:
        conn.execute("DELETE FROM tags WHERE id = ?", (stale,))


def save_set(name, nodes):
    """Replace set `name` with the given tree (diff-applied). Returns get_set()."""
    _validate_nodes(nodes)
    with closing(_connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _write_tree(conn, name, nodes)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    logger.info(f"Saved mapping set '{name}'.")
    return get_set(name)


def import_json(name, data, source_path=None):
    """
    Replace set `name` from legacy nested JSON. Tags whose full path already
    exists keep their id and dates; anything else counts as new.
    """
    nodes = nodes_from_json(data)
    current = get_set(name, source_path)["tags"]
    ids_by_path = {}

    def index(tags, prefix):
        for t in tags:
            path = f"{prefix}/{t['name']}" if prefix else t["name"]
            ids_by_path[path] = t["id"]
            index(t["children"], path)

    def attach(tags, prefix):
        for t in tags:
            path = f"{prefix}/{t['name'].strip()}" if prefix else t["name"].strip()
            t["id"] = ids_by_path.get(path)
            attach(t["children"], path)

    index(current, "")
    attach(nodes, "")
    return save_set(name, nodes)
