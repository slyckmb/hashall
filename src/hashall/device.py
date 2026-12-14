"""
Device management for per-device file tables.

This module provides functionality for creating and managing per-device file tables
in the hashall catalog database. Each device (filesystem) gets its own table to track
files, enabling efficient incremental scanning and device-specific operations.
"""

import sqlite3
import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from datetime import datetime
from typing import Optional


def _quote_ident(name: str) -> str:
    """Return a safely quoted SQLite identifier."""
    return '"' + str(name).replace('"', '""') + '"'


_FILES_TABLE_COLUMNS = (
    "path",
    "size",
    "mtime",
    "quick_hash",
    "sha1",
    "sha256",
    "hash_source",
    "inode",
    "first_seen_at",
    "last_seen_at",
    "last_modified_at",
    "status",
    "discovered_under",
)


def _relation_type(cursor: sqlite3.Cursor, name: str) -> Optional[str]:
    row = cursor.execute(
        "SELECT type FROM sqlite_master WHERE name = ?",
        (name,),
    ).fetchone()
    return str(row[0]) if row else None


def _table_exists(cursor: sqlite3.Cursor, table_name: str) -> bool:
    return _relation_type(cursor, table_name) == "table"


def _view_exists(cursor: sqlite3.Cursor, view_name: str) -> bool:
    return _relation_type(cursor, view_name) == "view"


def _view_target(cursor: sqlite3.Cursor, view_name: str) -> Optional[str]:
    """Return the single table a files_* compat view selects from, if parseable."""
    import re

    row = cursor.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'view' AND name = ?",
        (view_name,),
    ).fetchone()
    if not row or not row[0]:
        return None
    match = re.search(r'\bFROM\s+(?:"((?:[^"]|"")+)"|([A-Za-z0-9_\-]+))', str(row[0]), re.IGNORECASE)
    if not match:
        return None
    return (match.group(1) or "").replace('""', '"') if match.group(1) else match.group(2)


def _bound_to_other_fs(cursor: sqlite3.Cursor, table_name: str, fs_uuid: Optional[str]) -> bool:
    """True when another filesystem's devices row owns ``table_name``."""
    if "files_table" not in _devices_columns(cursor):
        return False
    row = cursor.execute(
        "SELECT 1 FROM devices WHERE files_table = ? AND fs_uuid != ?",
        (table_name, str(fs_uuid or "")),
    ).fetchone()
    return row is not None


def _devices_has_files_table_column(cursor: sqlite3.Cursor) -> bool:
    try:
        columns = {row[1] for row in cursor.execute("PRAGMA table_info(devices)").fetchall()}
    except sqlite3.Error:
        return False
    return "files_table" in columns


def _devices_columns(cursor: sqlite3.Cursor) -> set[str]:
    try:
        return {row[1] for row in cursor.execute("PRAGMA table_info(devices)").fetchall()}
    except sqlite3.Error:
        return set()


def _table_columns(cursor: sqlite3.Cursor, table_name: str) -> set[str]:
    try:
        return {
            row[1]
            for row in cursor.execute(f"PRAGMA table_info({_quote_ident(table_name)})").fetchall()
        }
    except sqlite3.Error:
        return set()


def _remap_identity_table(
    cursor: sqlite3.Cursor,
    table_name: str,
    *,
    match_fs_uuid: Optional[str],
    match_device_id: Optional[int],
    target_fs_uuid: Optional[str],
    target_device_id: Optional[int],
) -> int:
    """Repair persisted identity rows after a device remap.

    The row match is fs_uuid-first when available, with device_id fallback for
    older/stale rows that never got fs_uuid populated. This keeps fs_uuid as the
    durable identity while still rescuing legacy rows on reboot.
    """
    columns = _table_columns(cursor, table_name)
    if "device_id" not in columns:
        return 0

    where_parts: list[str] = []
    params: list[object] = []
    match_fs = str(match_fs_uuid or "").strip()
    if match_fs and "fs_uuid" in columns:
        where_parts.append("fs_uuid = ?")
        params.append(match_fs)
    if match_device_id is not None:
        where_parts.append("device_id = ?")
        params.append(int(match_device_id))
    if not where_parts:
        return 0

    set_parts: list[str] = []
    set_params: list[object] = []
    if target_device_id is not None:
        set_parts.append("device_id = ?")
        set_params.append(int(target_device_id))
    if "fs_uuid" in columns and target_fs_uuid is not None:
        set_parts.append("fs_uuid = ?")
        set_params.append(str(target_fs_uuid).strip())
    if "updated_at" in columns:
        set_parts.append("updated_at = datetime('now')")
    if not set_parts:
        return 0

    sql = (
        f"UPDATE {_quote_ident(table_name)} "
        f"SET {', '.join(set_parts)} "
        f"WHERE ({' OR '.join(where_parts)})"
    )
    cursor.execute(sql, (*set_params, *params))
    return int(cursor.rowcount or 0)


def files_table_name_for_fs_uuid(fs_uuid: str) -> str:
    """Return a stable physical files table name for a filesystem UUID."""
    cleaned = "".join(ch.lower() if ch.isalnum() else "_" for ch in str(fs_uuid or ""))
    while "__" in cleaned:
        cleaned = cleaned.replace("__", "_")
    cleaned = cleaned.strip("_") or "unknown"
    return f"files_fs_{cleaned}"


def resolve_current_device_row(
    cursor: sqlite3.Cursor,
    *,
    fs_uuid: Optional[str] = None,
    device_id: Optional[int] = None,
):
    """Resolve the current devices row, preferring stable fs_uuid identity."""
    if not _table_exists(cursor, "devices"):
        return None
    device_columns = _devices_columns(cursor)
    select_cols = [
        "device_id",
        "fs_uuid" if "fs_uuid" in device_columns else "NULL AS fs_uuid",
        "device_alias" if "device_alias" in device_columns else "NULL AS device_alias",
        "mount_point" if "mount_point" in device_columns else "NULL AS mount_point",
        (
            "preferred_mount_point"
            if "preferred_mount_point" in device_columns
            else "NULL AS preferred_mount_point"
        ),
        "files_table" if "files_table" in device_columns else "NULL AS files_table",
    ]
    select_sql = ", ".join(select_cols)
    fs_text = str(fs_uuid or "").strip()
    if fs_text:
        row = cursor.execute(
            f"SELECT {select_sql} FROM devices WHERE fs_uuid = ?",
            (fs_text,),
        ).fetchone()
        if row is not None:
            return row
    if device_id is None:
        return None
    return cursor.execute(
        f"SELECT {select_sql} FROM devices WHERE device_id = ?",
        (int(device_id),),
    ).fetchone()


def _drop_compat_view(cursor: sqlite3.Cursor, device_id: int) -> None:
    view_name = f"files_{int(device_id)}"
    if not _view_exists(cursor, view_name):
        return
    cursor.execute(f"DROP VIEW IF EXISTS {_quote_ident(view_name)}")
    cursor.execute(f"DROP TRIGGER IF EXISTS {_quote_ident(f'trg_{view_name}_insert')}")
    cursor.execute(f"DROP TRIGGER IF EXISTS {_quote_ident(f'trg_{view_name}_update')}")
    cursor.execute(f"DROP TRIGGER IF EXISTS {_quote_ident(f'trg_{view_name}_delete')}")


def _create_compat_view(cursor: sqlite3.Cursor, device_id: int, table_name: str) -> None:
    """Expose the stable files table at the legacy files_<device_id> name."""
    view_name = f"files_{int(device_id)}"
    if view_name == table_name:
        return

    relation = _relation_type(cursor, view_name)
    if relation == "table":
        # A legacy physical table still owns this slot; caller must migrate it first.
        return
    if relation == "view":
        _drop_compat_view(cursor, device_id)

    cols = ", ".join(_FILES_TABLE_COLUMNS)
    cursor.execute(
        f"CREATE VIEW {_quote_ident(view_name)} AS "
        f"SELECT {cols} FROM {_quote_ident(table_name)}"
    )

    new_cols = ", ".join(f"NEW.{col}" for col in _FILES_TABLE_COLUMNS)
    update_assignments = ", ".join(f"{col} = NEW.{col}" for col in _FILES_TABLE_COLUMNS)
    cursor.execute(
        f"""
        CREATE TRIGGER {_quote_ident(f'trg_{view_name}_insert')}
        INSTEAD OF INSERT ON {_quote_ident(view_name)}
        BEGIN
            INSERT INTO {_quote_ident(table_name)} ({cols})
            VALUES ({new_cols});
        END
        """
    )
    cursor.execute(
        f"""
        CREATE TRIGGER {_quote_ident(f'trg_{view_name}_update')}
        INSTEAD OF UPDATE ON {_quote_ident(view_name)}
        BEGIN
            UPDATE {_quote_ident(table_name)}
            SET {update_assignments}
            WHERE path = OLD.path;
        END
        """
    )
    cursor.execute(
        f"""
        CREATE TRIGGER {_quote_ident(f'trg_{view_name}_delete')}
        INSTEAD OF DELETE ON {_quote_ident(view_name)}
        BEGIN
            DELETE FROM {_quote_ident(table_name)}
            WHERE path = OLD.path;
        END
        """
    )


def get_files_table_name(
    cursor: sqlite3.Cursor,
    *,
    device_id: Optional[int] = None,
    fs_uuid: Optional[str] = None,
    create: bool = False,
    legacy_device_ids: Optional[list[int]] = None,
) -> Optional[str]:
    """
    Resolve the physical files table name for a filesystem.

    Preference order:
    - devices.files_table (stable, fs_uuid-backed)
    - legacy files_<device_id> table when schema is older
    """
    legacy_ids = [int(v) for v in (legacy_device_ids or []) if v is not None]
    if device_id is not None:
        did = int(device_id)
        if did not in legacy_ids:
            legacy_ids.insert(0, did)

    device_columns = _devices_columns(cursor)
    files_table_supported = "files_table" in device_columns
    device_row = None
    if files_table_supported:
        if fs_uuid is not None:
            device_row = cursor.execute(
                "SELECT fs_uuid, device_id, files_table FROM devices WHERE fs_uuid = ?",
                (str(fs_uuid),),
            ).fetchone()
        elif device_id is not None:
            device_row = cursor.execute(
                "SELECT fs_uuid, device_id, files_table FROM devices WHERE device_id = ?",
                (int(device_id),),
            ).fetchone()

    if device_row:
        row_fs_uuid = str(device_row[0] or "").strip()
        row_device_id = int(device_row[1])
        target_table = str(device_row[2] or "").strip() or files_table_name_for_fs_uuid(row_fs_uuid)
        if create and not str(device_row[2] or "").strip():
            if "updated_at" in device_columns:
                cursor.execute(
                    "UPDATE devices SET files_table = ?, updated_at = datetime('now') WHERE fs_uuid = ?",
                    (target_table, row_fs_uuid),
                )
            else:
                cursor.execute(
                    "UPDATE devices SET files_table = ? WHERE fs_uuid = ?",
                    (target_table, row_fs_uuid),
                )

        if create and not _table_exists(cursor, target_table):
            for legacy_id in legacy_ids:
                legacy_table = f"files_{legacy_id}"
                if legacy_table == target_table:
                    continue
                if _table_exists(cursor, legacy_table) and not _bound_to_other_fs(
                    cursor, legacy_table, row_fs_uuid
                ):
                    cursor.execute(
                        f"ALTER TABLE {_quote_ident(legacy_table)} RENAME TO {_quote_ident(target_table)}"
                    )
                    break

        if create and not _table_exists(cursor, target_table):
            _create_files_table(cursor, target_table)
        if create and _table_exists(cursor, target_table):
            ensure_files_indexes(cursor, target_table, verbose=False)
            _create_compat_view(cursor, row_device_id, target_table)

        if _table_exists(cursor, target_table):
            return target_table
        for legacy_id in legacy_ids:
            legacy_table = f"files_{legacy_id}"
            if _table_exists(cursor, legacy_table):
                if _bound_to_other_fs(cursor, legacy_table, row_fs_uuid):
                    continue
                return legacy_table
            if _view_exists(cursor, legacy_table):
                # A compat view is only this filesystem's catalog if it targets
                # this row's own table. A stale view can target another
                # filesystem's table (issue #12: files_54 -> stash/home/michael
                # while device 54 is pool/backup/secrets).
                if _view_target(cursor, legacy_table) == target_table:
                    return legacy_table
        return target_table if create else None

    if device_id is None:
        return None

    legacy_table = f"files_{int(device_id)}"
    if files_table_supported:
        # No devices row holds this id, so nothing vouches for files_<id>. If a
        # registered row owns that name (directly, or as the table a compat
        # view selects from), it is another filesystem's catalog reached
        # through a stale id (#16 A6): refuse rather than read or extend it.
        owned = {
            str(row[0])
            for row in cursor.execute(
                "SELECT files_table FROM devices WHERE files_table IS NOT NULL AND trim(files_table) <> ''"
            ).fetchall()
        }
        if legacy_table in owned:
            return None
        if _view_exists(cursor, legacy_table) and _view_target(cursor, legacy_table) in owned:
            return None
    if create and not _table_exists(cursor, legacy_table):
        _create_files_table(cursor, legacy_table)
        ensure_files_indexes(cursor, legacy_table, verbose=False)
    if _table_exists(cursor, legacy_table) or _view_exists(cursor, legacy_table):
        return legacy_table
    return legacy_table if create else None


def _files_index_specs(table_name: str) -> dict[str, str]:
    """Return expected index_name -> column mapping for a files_* table."""
    return {
        f"idx_{table_name}_quick_hash": "quick_hash",
        f"idx_{table_name}_sha1": "sha1",
        f"idx_{table_name}_sha256": "sha256",
        f"idx_{table_name}_inode": "inode",
        f"idx_{table_name}_status": "status",
    }


def _create_files_table(cursor: sqlite3.Cursor, table_name: str) -> None:
    table_ident = _quote_ident(table_name)
    cursor.execute(f"""
        CREATE TABLE IF NOT EXISTS {table_ident} (
            path TEXT PRIMARY KEY,
            size INTEGER NOT NULL,
            mtime REAL NOT NULL,
            quick_hash TEXT,
            sha1 TEXT,
            sha256 TEXT,
            hash_source TEXT,
            inode INTEGER NOT NULL,
            first_seen_at TEXT DEFAULT CURRENT_TIMESTAMP,
            last_seen_at TEXT DEFAULT CURRENT_TIMESTAMP,
            last_modified_at TEXT DEFAULT CURRENT_TIMESTAMP,
            status TEXT DEFAULT 'active',
            discovered_under TEXT
        )
    """)

    try:
        cursor.execute(f"ALTER TABLE {table_ident} ADD COLUMN quick_hash TEXT")
    except Exception:
        pass
    try:
        cursor.execute(f"ALTER TABLE {table_ident} ADD COLUMN sha256 TEXT")
    except Exception:
        pass
    try:
        cursor.execute(f"ALTER TABLE {table_ident} ADD COLUMN hash_source TEXT")
    except Exception:
        pass


def ensure_files_indexes(cursor: sqlite3.Cursor, table_name: str, verbose: bool = False) -> dict:
    """
    Ensure a files_* table has the expected index set and ownership.

    Repairs two failure modes:
    - index-name conflicts where idx_files_<id>_* points at another files table
    - stale renamed indexes left behind on this table (idx_files_<oldid>_*)
    """
    expected = _files_index_specs(table_name)
    dropped_stale = 0
    dropped_conflicts = 0
    recreated = 0

    # Remove stale hashall index names attached to this table but not expected.
    stale_rows = cursor.execute(
        """
        SELECT name
        FROM sqlite_master
        WHERE type='index'
          AND tbl_name=?
          AND name LIKE 'idx_files_%'
          AND sql IS NOT NULL
        """,
        (table_name,),
    ).fetchall()
    for row in stale_rows:
        idx_name = row[0]
        if idx_name in expected:
            continue
        cursor.execute(f"DROP INDEX IF EXISTS {_quote_ident(idx_name)}")
        dropped_stale += 1
        if verbose:
            print(f"⚠️  Dropped stale index {idx_name} on {table_name}")

    # Ensure each expected index name belongs to this table and uses the right column.
    for idx_name, col_name in expected.items():
        row = cursor.execute(
            """
            SELECT tbl_name
            FROM sqlite_master
            WHERE type='index' AND name=?
            """,
            (idx_name,),
        ).fetchone()

        if row and row[0] != table_name:
            cursor.execute(f"DROP INDEX IF EXISTS {_quote_ident(idx_name)}")
            dropped_conflicts += 1
            if verbose:
                print(f"⚠️  Dropped conflicting index {idx_name} from table {row[0]}")
            row = None

        if row and row[0] == table_name:
            # Validate index column definition; rebuild if drifted.
            cols = [r[2] for r in cursor.execute(f"PRAGMA index_info({_quote_ident(idx_name)})").fetchall()]
            if cols != [col_name]:
                cursor.execute(f"DROP INDEX IF EXISTS {_quote_ident(idx_name)}")
                if verbose:
                    print(f"⚠️  Rebuilding malformed index {idx_name} (cols={cols})")
                row = None

        if row is None:
            cursor.execute(
                f"CREATE INDEX IF NOT EXISTS {_quote_ident(idx_name)} "
                f"ON {_quote_ident(table_name)}({_quote_ident(col_name)})"
            )
            recreated += 1

    return {
        "table": table_name,
        "expected": len(expected),
        "dropped_stale": dropped_stale,
        "dropped_conflicts": dropped_conflicts,
        "recreated": recreated,
    }


def ensure_files_table(
    cursor: sqlite3.Cursor,
    device_id: int,
    *,
    fs_uuid: Optional[str] = None,
    legacy_device_ids: Optional[list[int]] = None,
) -> str:
    """
    Create files_{device_id} table if not exists. Returns table name.

    Creates a per-device file table with the schema specified in priority-0-revised.
    The table tracks files on a specific device (filesystem) identified by its device_id.

    Args:
        cursor: Database cursor for executing SQL commands
        device_id: Numeric device ID (st_dev from os.stat)

    Returns:
        str: The created table name (e.g., "files_49")

    Schema:
        - path: Relative path from mount point (PRIMARY KEY)
        - size: File size in bytes
        - mtime: Modification time (Unix timestamp)
        - quick_hash: SHA-1 of first 1MB (fast scan, always computed)
        - sha1: Legacy SHA-1 hash (optional)
        - sha256: Full SHA-256 hash (NULL until backfilled)
        - inode: Inode number
        - first_seen_at: Timestamp when file was first discovered
        - last_seen_at: Timestamp when file was last seen in a scan
        - last_modified_at: Timestamp when file metadata was last modified
        - status: File status ('active', 'deleted', 'moved')
        - discovered_under: Root path where file was first discovered

    Note:
        This function is idempotent - it's safe to call multiple times.
        The table and indexes will only be created if they don't already exist.
    """
    table_name = get_files_table_name(
        cursor,
        device_id=device_id,
        fs_uuid=fs_uuid,
        create=True,
        legacy_device_ids=legacy_device_ids,
    )
    if not table_name:
        raise RuntimeError(f"Could not resolve files table for device_id={device_id} fs_uuid={fs_uuid}")
    ensure_files_indexes(cursor, table_name, verbose=False)
    return table_name


def rename_files_table(cursor: sqlite3.Cursor, old_device_id: int, new_device_id: int):
    """
    Rename files table when device_id changes.

    This function renames a per-device files table from files_{old_device_id} to
    files_{new_device_id}. It handles cases where the old table doesn't exist
    (no-op) and gracefully handles scenarios where the new table already exists.

    Args:
        cursor: Database cursor for executing SQL commands
        old_device_id: Previous device ID
        new_device_id: New device ID

    Note:
        This function is designed to be safe:
        - No-op if old table doesn't exist
        - Gracefully handles if new table already exists (rare but possible)
    """
    old_table_name = f"files_{old_device_id}"
    new_table_name = f"files_{new_device_id}"

    # Check if old table exists
    cursor.execute("""
        SELECT name FROM sqlite_master
        WHERE type='table' AND name=?
    """, (old_table_name,))

    result = cursor.fetchone()

    if result is None:
        # Old table doesn't exist, nothing to do
        return

    # Check if new table already exists
    cursor.execute("""
        SELECT name FROM sqlite_master
        WHERE type='table' AND name=?
    """, (new_table_name,))

    new_exists = cursor.fetchone()

    if new_exists:
        # New table already exists, don't attempt rename
        # This is rare but possible in edge cases
        return

    # Rename the table (quoted to handle negative or unusual device_ids)
    cursor.execute(f'ALTER TABLE "{old_table_name}" RENAME TO "{new_table_name}"')
    # Rebuild indexes so names/ownership match the new table id.
    ensure_files_indexes(cursor, new_table_name, verbose=False)

    print(f"✅ Renamed table: files_{old_device_id} → files_{new_device_id}")


def repair_all_files_table_indexes(cursor: sqlite3.Cursor, verbose: bool = True) -> dict:
    """
    One-shot repair for files_* table indexes in an existing DB.

    Returns summary counters and per-table details.
    """
    rows = cursor.execute(
        """
        SELECT name
        FROM sqlite_master
        WHERE type='table' AND name LIKE 'files_%'
        ORDER BY name
        """
    ).fetchall()

    repaired = []
    totals = {
        "tables": 0,
        "dropped_stale": 0,
        "dropped_conflicts": 0,
        "recreated": 0,
    }

    for row in rows:
        table_name = str(row[0] or "").strip()
        if not table_name:
            continue
        stats = ensure_files_indexes(cursor, table_name, verbose=verbose)
        repaired.append(stats)
        totals["tables"] += 1
        totals["dropped_stale"] += int(stats["dropped_stale"])
        totals["dropped_conflicts"] += int(stats["dropped_conflicts"])
        totals["recreated"] += int(stats["recreated"])

    totals["details"] = repaired
    return totals


def suggest_device_alias(path: Path, cursor: sqlite3.Cursor) -> str:
    """
    Suggest a device alias based on path. Ensures uniqueness.

    This function analyzes the provided path and suggests a user-friendly alias
    for a device. It searches path components in reverse order for common names
    (pool, stash, backup, archive, data) and ensures the suggested alias is unique
    by checking the devices table. If a conflict exists, numeric suffixes are added.

    Args:
        path: The path to analyze (typically a mount point or root path)
        cursor: Database cursor for checking existing aliases

    Returns:
        str: A unique device alias suggestion

    Examples:
        /mnt/pool/torrents → "pool"
        /stash/media → "stash"
        /some/random/path → "path"
        If "pool" exists → "pool2"
        If "pool2" exists → "pool3"

    Note:
        The function prefers common storage names but falls back to the
        last directory component if none are found.
    """
    # Common storage-related directory names to look for
    common_names = {"pool", "stash", "backup", "archive", "data"}

    # Extract path components and search in reverse order
    parts = path.parts
    base_alias = None

    # Search from the end of the path backwards
    for part in reversed(parts):
        part_lower = part.lower()
        if part_lower in common_names:
            base_alias = part_lower
            break

    # Fallback to last directory name if no common names found
    if base_alias is None:
        # Use the last component, but handle edge cases
        if len(parts) > 0:
            base_alias = parts[-1].lower()
        else:
            base_alias = "device"

    # Check if this alias is already taken
    cursor.execute(
        "SELECT device_alias FROM devices WHERE device_alias = ?",
        (base_alias,)
    )
    result = cursor.fetchone()

    # If not taken, return as-is
    if result is None:
        return base_alias

    # If taken, add numeric suffix
    suffix = 2
    while True:
        candidate = f"{base_alias}{suffix}"
        cursor.execute(
            "SELECT device_alias FROM devices WHERE device_alias = ?",
            (candidate,)
        )
        result = cursor.fetchone()

        if result is None:
            return candidate

        suffix += 1


class FilesystemIdentityError(RuntimeError):
    """Raised when a scan root's live identity conflicts with the catalog registry.

    Scanning through a mismatched registration would read and write another
    filesystem's files table (issue #12), so callers must fail closed.
    """


def _park_device_row(cursor: sqlite3.Cursor, colliding_uuid: str, device_id: int) -> int:
    """Move the devices row ``colliding_uuid`` off ``device_id`` to a temp negative id.

    The row keeps its fs_uuid, files_table and mount metadata; only the transient
    kernel device_id slot is released. Dependent identity rows that still point at
    the slot are remapped with it. Returns the temp id.
    """
    temp_id = -(abs(hash(colliding_uuid)) % (2 ** 30))
    while cursor.execute(
        "SELECT 1 FROM devices WHERE device_id = ?", (temp_id,)
    ).fetchone():
        temp_id -= 1
    colliding_table = get_files_table_name(
        cursor,
        device_id=device_id,
        fs_uuid=colliding_uuid,
        create=True,
        legacy_device_ids=[device_id, temp_id],
    )
    displaced_counts = {
        name: _remap_identity_table(
            cursor,
            name,
            match_fs_uuid=colliding_uuid,
            match_device_id=device_id,
            target_fs_uuid=colliding_uuid,
            target_device_id=temp_id,
        )
        for name in ("payloads", "torrent_instances", "scan_sessions")
    }
    cursor.execute(
        "UPDATE devices SET device_id = ?, files_table = ?, updated_at = datetime('now') WHERE fs_uuid = ?",
        (temp_id, colliding_table, colliding_uuid)
    )
    _drop_compat_view(cursor, device_id)
    _create_compat_view(cursor, temp_id, colliding_table)
    print(
        f"⚠️  Parked conflicting device {colliding_uuid[:8]} at temp id {temp_id}"
        f" (physical files table stays {colliding_table})"
    )
    displaced_total = sum(displaced_counts.values())
    if displaced_total > 0:
        details = " ".join(
            f"{name}={count}"
            for name, count in displaced_counts.items()
            if count > 0
        )
        print(f"   Remapped displaced identity rows: {details}")
    return temp_id


def files_table_matches_fs(files_table: Optional[str], fs_uuid: str) -> bool:
    """True when ``files_table`` may legitimately hold ``fs_uuid``'s catalog.

    Accepted: no binding yet, legacy ``files_<device_id>`` tables, the table
    named for this fs_uuid, and a ``files_fs_dev_*`` table carried over when a
    placeholder dev-* identity was upgraded in place. A ``files_fs_*`` table
    named for a different durable fs_uuid belongs to another filesystem.
    """
    table = str(files_table or "").strip()
    if not table or not table.startswith("files_fs_"):
        return True
    if table == files_table_name_for_fs_uuid(fs_uuid):
        return True
    return table.startswith("files_fs_dev_")


def verify_registered_identity(
    cursor: sqlite3.Cursor,
    *,
    fs_uuid: str,
    device_id: int,
    current_mount: str,
) -> None:
    """Fail closed when the registered row for ``fs_uuid`` belongs to another filesystem.

    Checked before registration so a misbound row is never refreshed or scanned
    through. Raises FilesystemIdentityError on:
    - a files_table named for a different fs_uuid (catalog of another dataset);
    - a preferred mount that currently resolves to a different filesystem, which
      would remap this scan's root into another dataset's namespace.
    """
    import os

    row = resolve_current_device_row(cursor, fs_uuid=fs_uuid)
    if row is None:
        return
    files_table = str(row[5] or "").strip()
    expected = files_table_name_for_fs_uuid(fs_uuid)
    if not files_table_matches_fs(files_table, fs_uuid):
        raise FilesystemIdentityError(
            f"Registered files table for {fs_uuid} is {files_table}, which belongs to a "
            f"different filesystem (expected {expected}). Refusing to scan through it."
        )
    preferred = str(row[4] or "").strip()
    if preferred and not _same_mount(preferred, current_mount):
        try:
            preferred_dev = os.stat(preferred).st_dev
        except OSError:
            return
        if preferred_dev != int(device_id):
            raise FilesystemIdentityError(
                f"Registered preferred mount {preferred} for {fs_uuid} is a different live "
                f"filesystem (st_dev {preferred_dev} != {device_id} at {current_mount}). "
                "Refusing to remap this scan root into another dataset."
            )


@dataclass(frozen=True)
class VerifiedFilesTable:
    """A files table whose owning devices row matches the live filesystem."""

    fs_uuid: str
    device_id: int
    mount_point: Optional[str]
    preferred_mount_point: Optional[str]
    files_table: str

    @property
    def base(self) -> Optional[str]:
        return self.preferred_mount_point or self.mount_point


def resolve_verified_files_table(
    cursor: sqlite3.Cursor,
    *,
    fs_uuid: Optional[str] = None,
    device_id: Optional[int] = None,
    live_path: Optional[str] = None,
) -> VerifiedFilesTable:
    """Resolve a filesystem's files table, failing closed on identity drift.

    Kernel st_dev values are reused across datasets (issue #12), so a bare
    device_id, or a devices row's stored mount, can name a different
    filesystem than the one live on disk. Callers that read rows to act on
    files, or write hashes/inodes back, must resolve through this helper.

    Exactly one identity source is used, in this order:
    - ``live_path``: the live filesystem containing that path (its fs_uuid);
    - ``fs_uuid``: the durable registry identity;
    - ``device_id``: a devices row id. Only safe for ids read from the devices
      table itself; never pass a live ``st_dev``.

    Raises FilesystemIdentityError when the filesystem is unregistered, its
    files_table belongs to another filesystem, its registered mount is
    unavailable or is a different live filesystem, or no files table exists.
    Never creates or renames tables.
    """
    import os

    from hashall.fs_utils import get_filesystem_uuid

    live_uuid: Optional[str] = None
    if live_path is not None:
        live_uuid = get_filesystem_uuid(str(live_path))
        if fs_uuid is not None and str(fs_uuid) != live_uuid:
            raise FilesystemIdentityError(
                f"{live_path} is on filesystem {live_uuid}, not {fs_uuid}."
            )
        row = resolve_current_device_row(cursor, fs_uuid=live_uuid)
        label = f"{live_path} ({live_uuid})"
    elif fs_uuid is not None:
        row = resolve_current_device_row(cursor, fs_uuid=str(fs_uuid))
        label = str(fs_uuid)
    elif device_id is not None:
        row = resolve_current_device_row(cursor, device_id=int(device_id))
        label = f"device_id {int(device_id)}"
    else:
        raise ValueError("resolve_verified_files_table needs live_path, fs_uuid or device_id")

    if row is None:
        raise FilesystemIdentityError(f"No catalog registration for {label}.")

    row_device_id = int(row[0])
    row_fs_uuid = str(row[1] or "").strip()
    mount_point = str(row[3] or "").strip() or None
    preferred = str(row[4] or "").strip() or None
    bound_table = str(row[5] or "").strip()
    if not row_fs_uuid:
        raise FilesystemIdentityError(f"Catalog row for {label} has no fs_uuid; cannot verify it.")
    if not files_table_matches_fs(bound_table, row_fs_uuid):
        raise FilesystemIdentityError(
            f"Registered files table for {row_fs_uuid} is {bound_table}, which belongs to "
            f"a different filesystem (expected {files_table_name_for_fs_uuid(row_fs_uuid)})."
        )

    # Callers hash and stat files under the registered mount, so it must be
    # this filesystem too, even when the row was found from a live path: a
    # preferred mount can point at another dataset (#14 shape).
    base = preferred or mount_point
    if not base or not os.path.isdir(base):
        raise FilesystemIdentityError(
            f"Registered mount {base!r} for {row_fs_uuid} is unavailable; cannot verify it."
        )
    base_uuid = get_filesystem_uuid(base)
    if base_uuid != row_fs_uuid:
        raise FilesystemIdentityError(
            f"Registered mount {base} for {row_fs_uuid} is live filesystem {base_uuid}."
        )

    table = get_files_table_name(cursor, fs_uuid=row_fs_uuid, device_id=row_device_id)
    if not table:
        raise FilesystemIdentityError(f"No files table exists for {row_fs_uuid}.")
    return VerifiedFilesTable(
        fs_uuid=row_fs_uuid,
        device_id=row_device_id,
        mount_point=mount_point,
        preferred_mount_point=preferred,
        files_table=table,
    )


def _same_mount(a: Optional[str], b: Optional[str]) -> bool:
    if not a or not b:
        return False
    return str(Path(a)) == str(Path(b))


def register_or_update_device(cursor: sqlite3.Cursor, fs_uuid: str, device_id: int,
                              mount_point: str, **kwargs) -> dict:
    """
    Register a new device or update existing device metadata.

    This function handles device registration in the catalog database. It checks if a device
    with the given filesystem UUID already exists, and either updates it or creates a new entry.

    Key behaviors:
    1. If device exists and device_id changed:
       - Prints warning about the change
       - Updates device_id_history JSON array with old device_id and timestamp
       - Keeps the physical files table stable via devices.files_table
       - Updates the device record with new device_id

    2. If device exists and device_id is the same:
       - Updates last_scanned_at to current timestamp
       - Increments scan_count

    3. If device is new:
       - Suggests a device alias based on mount_point
       - Retrieves ZFS metadata if available
       - Gets filesystem type using stat command
       - Inserts new device record with all metadata
       - Prints confirmation message

    Args:
        cursor: Database cursor for executing SQL commands
        fs_uuid: Persistent filesystem UUID (e.g., "zfs-12345" or "a1b2c3d4-...")
        device_id: Current device ID from os.stat().st_dev
        mount_point: Current mount point path (e.g., "/pool", "/stash")
        **kwargs: Optional additional fields to set (fs_type, zfs_pool_name, etc.)

    Returns:
        dict: Device information containing:
            - device_id: Current device ID
            - fs_uuid: Filesystem UUID
            - device_alias: User-friendly alias (or None)
            - mount_point: Current mount point
            - fs_type: Filesystem type
            - scan_count: Number of scans performed
            - Plus any ZFS metadata if applicable

    Examples:
        >>> # First scan of a ZFS pool
        >>> device = register_or_update_device(
        ...     cursor, "zfs-12345", 49, "/pool"
        ... )
        >>> print(device['device_alias'])
        'pool'

        >>> # Rescan after reboot (device_id changed)
        >>> device = register_or_update_device(
        ...     cursor, "zfs-12345", 50, "/pool"
        ... )
        # Prints warning about device_id change
        # Keeps the same stable physical files table and updates compatibility view
    """
    from hashall.fs_utils import get_zfs_metadata

    # Check if device exists by fs_uuid
    existing = cursor.execute("""
        SELECT device_id, device_alias, device_id_history, scan_count, preferred_mount_point
        FROM devices WHERE fs_uuid = ?
    """, (fs_uuid,)).fetchone()

    if existing:
        old_device_id, alias, history_json, scan_count, preferred_mount_point = existing

        # Check if device_id changed
        if old_device_id != device_id:
            print(f"⚠️  Device ID changed for filesystem {fs_uuid}:")
            print(f"   Old device_id: {old_device_id} → New device_id: {device_id}")
            print(f"   This can happen after remounts or reboots.")

            # Update device_id_history
            history = json.loads(history_json or '[]')
            history.append({
                'device_id': old_device_id,
                'changed_at': datetime.now().isoformat()
            })

            # If another device currently holds new device_id, park it at a temp
            # negative id so the current slot is clear. Its physical files table
            # remains bound to its fs_uuid, not the transient device_id.
            colliding = cursor.execute(
                "SELECT fs_uuid FROM devices WHERE device_id = ? AND fs_uuid != ?",
                (device_id, fs_uuid)
            ).fetchone()
            if colliding:
                _park_device_row(cursor, colliding[0], device_id)

            migrated_counts = {
                "payloads": _remap_identity_table(
                    cursor,
                    "payloads",
                    match_fs_uuid=fs_uuid,
                    match_device_id=old_device_id,
                    target_fs_uuid=fs_uuid,
                    target_device_id=device_id,
                ),
                "torrent_instances": _remap_identity_table(
                    cursor,
                    "torrent_instances",
                    match_fs_uuid=fs_uuid,
                    match_device_id=old_device_id,
                    target_fs_uuid=fs_uuid,
                    target_device_id=device_id,
                ),
                "scan_sessions": _remap_identity_table(
                    cursor,
                    "scan_sessions",
                    match_fs_uuid=fs_uuid,
                    match_device_id=old_device_id,
                    target_fs_uuid=fs_uuid,
                    target_device_id=device_id,
                ),
            }
            migrated = sum(migrated_counts.values())
            if migrated > 0:
                details = " ".join(
                    f"{name}={count}"
                    for name, count in migrated_counts.items()
                    if count > 0
                )
                print(
                    f"   Migrated identity rows from device_id {old_device_id} → {device_id}: {details}"
                )

            # Update device record with new device_id
            cursor.execute("""
                UPDATE devices SET
                    device_id = ?,
                    device_id_history = ?,
                    mount_point = ?,
                    preferred_mount_point = COALESCE(preferred_mount_point, ?),
                    files_table = COALESCE(files_table, ?),
                    updated_at = datetime('now')
                WHERE fs_uuid = ?
            """, (
                device_id,
                json.dumps(history),
                mount_point,
                mount_point,
                files_table_name_for_fs_uuid(fs_uuid),
                fs_uuid,
            ))
            _drop_compat_view(cursor, old_device_id)
            ensure_files_table(
                cursor,
                device_id,
                fs_uuid=fs_uuid,
                legacy_device_ids=[old_device_id, device_id],
            )

        else:
            # Device ID unchanged - just update scan timestamp
            cursor.execute("""
                UPDATE devices SET
                    last_scanned_at = datetime('now'),
                    scan_count = scan_count + 1,
                    mount_point = ?,
                    preferred_mount_point = COALESCE(preferred_mount_point, ?),
                    files_table = COALESCE(files_table, ?),
                    updated_at = datetime('now')
                WHERE fs_uuid = ?
            """, (mount_point, mount_point, files_table_name_for_fs_uuid(fs_uuid), fs_uuid))
            ensure_files_table(cursor, device_id, fs_uuid=fs_uuid)

    else:
        # Fail closed before ANY registry mutation if this filesystem's own files
        # table is already bound to a different durable filesystem's row (a
        # misbound registry; e.g. /pool/backup's row owning stash/secrets' table).
        own_table = files_table_name_for_fs_uuid(fs_uuid)
        if "files_table" in _devices_columns(cursor):
            squatter = cursor.execute(
                "SELECT fs_uuid, mount_point FROM devices "
                "WHERE files_table = ? AND fs_uuid != ? AND fs_uuid NOT LIKE 'dev-%'",
                (own_table, fs_uuid),
            ).fetchone()
            if squatter:
                raise FilesystemIdentityError(
                    f"Refusing to register {fs_uuid} at {mount_point}: its files table "
                    f"{own_table} is already bound to {squatter[0]} ({squatter[1]}). "
                    "The registry is misbound; reconcile it explicitly before scanning."
                )

        # Handle legacy/placeholder fs_uuid rows that already own this device_id.
        # This avoids UNIQUE(device_id) failures when fs_uuid identity is corrected.
        existing_device = cursor.execute("""
            SELECT fs_uuid, mount_point, preferred_mount_point FROM devices WHERE device_id = ?
        """, (device_id,)).fetchone()

        if existing_device:
            from hashall.fs_utils import filesystem_uuid_is_stable

            old_fs_uuid, old_mount, old_preferred = existing_device
            same_place = _same_mount(old_mount, mount_point) or _same_mount(old_preferred, mount_point)
            if filesystem_uuid_is_stable(old_fs_uuid) or not same_place:
                # A kernel device_id is transient and is reused across datasets
                # after reboots/remounts. Sharing it does NOT prove the incumbent
                # row is this filesystem: rewriting its fs_uuid in place would
                # bind this filesystem to the incumbent's files table, preferred
                # mount and scan history (issue #12: stash/home/michael's catalog
                # ended up owned by pool/backup/secrets). Only a placeholder
                # dev-* identity at the same mount may be upgraded in place.
                if not filesystem_uuid_is_stable(fs_uuid):
                    raise FilesystemIdentityError(
                        f"Refusing to register unstable fs_uuid {fs_uuid} at {mount_point}: "
                        f"device_id {device_id} is held by {old_fs_uuid} ({old_mount}). "
                        "The filesystem identity is ambiguous; resolve the UUID lookup and retry."
                    )
                print(
                    f"⚠️  device_id {device_id} is held by a different filesystem "
                    f"{old_fs_uuid} ({old_mount}); registering {fs_uuid} separately"
                )
                _park_device_row(cursor, old_fs_uuid, device_id)
                existing_device = None

        if existing_device:
            old_fs_uuid = existing_device[0]
            if old_fs_uuid != fs_uuid:
                print(f"⚠️  Filesystem UUID updated for device_id {device_id}:")
                print(f"   Old fs_uuid: {old_fs_uuid} → New fs_uuid: {fs_uuid}")

                cursor.execute("""
                    UPDATE devices SET
                        fs_uuid = ?,
                        mount_point = ?,
                        preferred_mount_point = COALESCE(preferred_mount_point, ?),
                        files_table = COALESCE(files_table, ?),
                        last_scanned_at = datetime('now'),
                        scan_count = scan_count + 1,
                        updated_at = datetime('now')
                    WHERE device_id = ?
                """, (fs_uuid, mount_point, mount_point, files_table_name_for_fs_uuid(fs_uuid), device_id))

                corrected_counts = {
                    "payloads": _remap_identity_table(
                        cursor,
                        "payloads",
                        match_fs_uuid=old_fs_uuid,
                        match_device_id=device_id,
                        target_fs_uuid=fs_uuid,
                        target_device_id=device_id,
                    ),
                    "torrent_instances": _remap_identity_table(
                        cursor,
                        "torrent_instances",
                        match_fs_uuid=old_fs_uuid,
                        match_device_id=device_id,
                        target_fs_uuid=fs_uuid,
                        target_device_id=device_id,
                    ),
                    "scan_sessions": _remap_identity_table(
                        cursor,
                        "scan_sessions",
                        match_fs_uuid=old_fs_uuid,
                        match_device_id=device_id,
                        target_fs_uuid=fs_uuid,
                        target_device_id=device_id,
                    ),
                }
                for table_name in ("scan_roots", "scan_sessions"):
                    table_exists = cursor.execute("""
                        SELECT 1 FROM sqlite_master WHERE type='table' AND name=?
                    """, (table_name,)).fetchone()
                    if table_exists:
                        cursor.execute(
                            f"UPDATE {table_name} SET fs_uuid = ? WHERE fs_uuid = ?",
                            (fs_uuid, old_fs_uuid)
                        )
                corrected_total = sum(corrected_counts.values())
                if corrected_total > 0:
                    details = " ".join(
                        f"{name}={count}"
                        for name, count in corrected_counts.items()
                        if count > 0
                    )
                    print(f"   Updated dependent identity rows for fs_uuid correction: {details}")
        else:
            # New device - register it
            alias = suggest_device_alias(Path(mount_point), cursor)

            # Try to get ZFS metadata
            zfs_meta = get_zfs_metadata(mount_point)

            # Get filesystem type
            fs_type = kwargs.get('fs_type')
            if not fs_type:
                fs_type = _get_fs_type(mount_point)

            # Insert new device record
            cursor.execute("""
                INSERT INTO devices
                (fs_uuid, device_id, device_alias, mount_point, preferred_mount_point, files_table, fs_type,
                 zfs_pool_name, zfs_dataset_name, zfs_pool_guid,
                 first_scanned_at, last_scanned_at, scan_count)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'), datetime('now'), 1)
            """, (
                fs_uuid,
                device_id,
                alias,
                mount_point,
                mount_point,
                files_table_name_for_fs_uuid(fs_uuid),
                fs_type,
                zfs_meta.get('pool_name'),
                zfs_meta.get('dataset_name'),
                zfs_meta.get('pool_guid')
            ))

            print(f"✅ Registered new device: {alias} (fs_uuid={fs_uuid}, device_id={device_id})")
            ensure_files_table(cursor, device_id, fs_uuid=fs_uuid)

    # Fetch and return complete device info
    device_info = cursor.execute("""
        SELECT device_id, fs_uuid, device_alias, mount_point, preferred_mount_point, fs_type,
               zfs_pool_name, zfs_dataset_name, zfs_pool_guid, files_table,
               scan_count, total_files, total_bytes
        FROM devices WHERE fs_uuid = ?
    """, (fs_uuid,)).fetchone()

    if device_info:
        return {
            'device_id': device_info[0],
            'fs_uuid': device_info[1],
            'device_alias': device_info[2],
            'mount_point': device_info[3],
            'preferred_mount_point': device_info[4],
            'fs_type': device_info[5],
            'zfs_pool_name': device_info[6],
            'zfs_dataset_name': device_info[7],
            'zfs_pool_guid': device_info[8],
            'files_table': device_info[9],
            'scan_count': device_info[10],
            'total_files': device_info[11],
            'total_bytes': device_info[12]
        }
    else:
        # Should not happen, but return minimal info
        return {
            'device_id': device_id,
            'fs_uuid': fs_uuid,
            'device_alias': None,
            'mount_point': mount_point,
            'preferred_mount_point': mount_point
        }


def resolve_device_id(conn: sqlite3.Connection, value: str) -> int:
    """Resolve a device alias or integer string to the current device_id.

    Accepts either a decimal integer string (e.g. "44") or a device alias
    (e.g. "stash", "pool") and returns the current integer device_id from the
    devices table.  Raises ValueError if the alias is not found.

    This insulates callers from volatile os.stat() device numbers — pass an
    alias and the correct device_id is always returned regardless of reboots.
    """
    try:
        return int(value)
    except (TypeError, ValueError):
        pass
    row = conn.execute(
        "SELECT device_id FROM devices WHERE device_alias = ?",
        (str(value),),
    ).fetchone()
    if row:
        return int(row[0])
    raise ValueError(
        f"No device found with alias {value!r}. "
        "Run 'make devices' to list registered devices and their aliases."
    )


def _get_fs_type(mount_point: str) -> str:
    """
    Get filesystem type for a mount point.

    Uses the `stat -f -c %T` command to determine the filesystem type.

    Args:
        mount_point: Path to check

    Returns:
        Filesystem type string (e.g., "zfs", "ext4", "btrfs") or "unknown" on error

    Examples:
        >>> _get_fs_type("/pool")
        'zfs'
        >>> _get_fs_type("/")
        'ext4'
    """
    try:
        result = subprocess.run(
            ['stat', '-f', '-c', '%T', mount_point],
            capture_output=True,
            text=True,
            check=True,
            timeout=5
        )
        return result.stdout.strip()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError):
        return 'unknown'
    except Exception:
        return 'unknown'
