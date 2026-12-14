"""
Payload identity module for hashall.

A "payload" is the on-disk content tree a torrent points to:
- Single-file torrent → that file
- Multi-file torrent → directory tree under the torrent root

Payload identity is independent of torrent metadata (piece size, sources, v1/v2, etc).
Multiple different torrents can map to the same payload.
"""

import hashlib
import os
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import List, Dict, Optional, Tuple
from dataclasses import dataclass

from hashall.fs_utils import get_filesystem_uuid
from hashall.device import (
    FilesystemIdentityError,
    get_files_table_name,
    resolve_current_device_row,
    resolve_verified_files_table,
)
from hashall.pathing import canonicalize_path, remap_to_mount_alias, to_relpath
from hashall.scan import compute_full_hashes

ORPHAN_GC_MIN_SEEN_RUNS = 2
ORPHAN_GC_MIN_AGE_SECONDS = 24 * 60 * 60
ORPHAN_GC_SPIKE_MIN_TOTAL = 1000
ORPHAN_GC_MAX_PRUNE_COUNT = 1000
ORPHAN_GC_MAX_PRUNE_FRACTION = 0.25


def _get_mount_info(conn: sqlite3.Connection, device_id: int):
    mount_point = None
    preferred_mount = None
    if conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='devices'"
    ).fetchone():
        dev_row = conn.execute(
            "SELECT mount_point, preferred_mount_point FROM devices WHERE device_id = ?",
            (device_id,),
        ).fetchone()
        if dev_row:
            mount_point = Path(dev_row[0])
            preferred_mount = Path(dev_row[1] or dev_row[0])
    return mount_point, preferred_mount


def _catalog_device_id_for_payload_root(
    conn: sqlite3.Connection, root: Path, device_id: Optional[int]
) -> Optional[int]:
    """Return the verified devices.device_id for a payload root.

    An existing root is resolved by its live fs_uuid (any passed device_id is
    ignored). A missing root falls back to the passed devices-row id, verified
    against its live mount. Returns None for a legacy catalog without a
    devices table, or a missing root whose id is absent or has no devices row. Raises FilesystemIdentityError
    when the filesystem is unregistered or misbound: any device_id-keyed lookup
    would then read another dataset.
    """
    if not conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='devices'"
    ).fetchone():
        return None
    if root.exists():
        return resolve_verified_files_table(conn.cursor(), live_path=str(root)).device_id
    if device_id is None:
        return None
    if resolve_current_device_row(conn.cursor(), device_id=int(device_id)) is None:
        # Legacy files_<device_id> catalog with no registered row; no other
        # filesystem's row can be reached through this id.
        return None
    return resolve_verified_files_table(conn.cursor(), device_id=int(device_id)).device_id


def _table_has_column(conn: sqlite3.Connection, table_name: str, column_name: str) -> bool:
    """Return True when *table_name* has *column_name*."""
    try:
        rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    except Exception:
        return False
    return any(str(row[1]) == str(column_name) for row in rows)


def _resolve_fs_uuid_for_device(conn: sqlite3.Connection, device_id: Optional[int]) -> Optional[str]:
    """Resolve fs_uuid for a device_id from devices table."""
    if device_id is None:
        return None
    try:
        row = conn.execute(
            "SELECT fs_uuid FROM devices WHERE device_id = ?",
            (int(device_id),),
        ).fetchone()
    except Exception:
        return None
    if not row:
        return None
    value = row[0]
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _resolve_rel_root(
    root_path: str,
    mount_point: Optional[Path],
    preferred_mount: Optional[Path],
    *,
    already_canonical: bool = False,
):
    root = Path(root_path)
    if root.is_absolute() and not already_canonical:
        root = canonicalize_path(root)

    if mount_point:
        if root.is_absolute():
            rel_root = None
            if preferred_mount:
                rel_root = to_relpath(root, preferred_mount)
            if rel_root is None:
                rel_root = to_relpath(root, mount_point)

            # Handle alternate mount targets for the same filesystem, e.g.
            # /data/media/... (qBittorrent) vs /stash/media/... (preferred mount).
            if rel_root is None and not already_canonical:
                for base in (preferred_mount, mount_point):
                    if base is None:
                        continue
                    remapped = remap_to_mount_alias(root, base)
                    if remapped is None:
                        continue
                    rel_root = to_relpath(remapped, base)
                    if rel_root is not None:
                        root = remapped
                        break

            if rel_root is None:
                return None, root
        else:
            rel_root = root
    else:
        rel_root = root

    return rel_root, root


@dataclass
class PayloadFile:
    """Represents a file within a payload."""
    relative_path: str
    size: int
    sha256: Optional[str]  # None if not yet scanned

@dataclass
class PayloadFastFile:
    """Represents a file within a payload for fast signature purposes."""
    relative_path: str
    size: int
    quick_hash: Optional[str]  # None if not yet scanned (older DB rows)

@dataclass
class PayloadFileRow:
    """Represents a file row within a payload (including table path/inode)."""
    path: str
    relative_path: str
    size: int
    sha256: Optional[str]
    inode: int


@dataclass
class Payload:
    """Represents a unique content instance on disk."""
    payload_id: Optional[int]
    payload_hash: Optional[str]
    device_id: Optional[int]
    root_path: str
    file_count: int
    total_bytes: int
    status: str  # 'complete' | 'incomplete'
    last_built_at: Optional[float]
    fs_uuid: Optional[str] = None


@dataclass
class TorrentInstance:
    """Represents a torrent instance mapping to a payload."""
    torrent_hash: str
    payload_id: int
    device_id: Optional[int]
    save_path: Optional[str]
    root_name: Optional[str]
    category: Optional[str]
    tags: Optional[str]
    last_seen_at: Optional[float]
    fs_uuid: Optional[str] = None


def compute_payload_hash(files: List[PayloadFile]) -> Optional[str]:
    """
    Compute deterministic payload hash from file list.

    Args:
        files: List of PayloadFile objects

    Returns:
        SHA256 hex digest, or None if any file is missing SHA256

    Algorithm:
        1. Check all files have SHA256
        2. Sort by (relative_path, size, sha256)
        3. Hash the sorted tuple list
    """
    # Check completeness
    for f in files:
        if f.sha256 is None:
            return None  # Incomplete payload

    # Sort files for deterministic output
    sorted_files = sorted(
        files,
        key=lambda f: (f.relative_path, f.size, f.sha256)
    )

    # Compute hash of sorted file metadata
    hasher = hashlib.sha256()
    for f in sorted_files:
        # Encode as: path|size|sha256\n
        entry = f"{f.relative_path}|{f.size}|{f.sha256}\n"
        hasher.update(entry.encode('utf-8'))

    return hasher.hexdigest()

def compute_payload_fast_signature(files: List[PayloadFastFile]) -> Optional[str]:
    """
    Compute deterministic "fast signature" for a payload from quick_hashes.

    This is used to find candidate duplicate payloads cheaply, without requiring SHA256.
    If any file is missing quick_hash, returns None.
    """
    for f in files:
        if f.quick_hash is None:
            return None

    sorted_files = sorted(
        files,
        key=lambda f: (f.relative_path, f.size, f.quick_hash),
    )

    hasher = hashlib.sha256()
    for f in sorted_files:
        entry = f"{f.relative_path}|{f.size}|{f.quick_hash}\n"
        hasher.update(entry.encode("utf-8"))

    return hasher.hexdigest()


def get_files_for_path(
    conn: sqlite3.Connection,
    device_id: int,
    root_path: str,
    *,
    already_canonical: bool = False,
) -> List[PayloadFile]:
    """
    Get all files under a given root path from the per-device table.

    Args:
        conn: Database connection
        device_id: Device ID for the filesystem
        root_path: Root directory path

    Returns:
        List of PayloadFile objects
    """
    # Normalize path
    root_path = root_path.rstrip('/')

    # Use device-specific table
    table_name = get_files_table_name(conn.cursor(), device_id=device_id)
    if not table_name:
        return []

    # Check if table exists
    cursor = conn.cursor()
    cursor.execute("""
        SELECT name FROM sqlite_master
        WHERE type='table' AND name=?
    """, (table_name,))

    if not cursor.fetchone():
        # Table doesn't exist, no files to return
        return []

    def _table_exists(name: str) -> bool:
        return conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
            (name,),
        ).fetchone() is not None

    # Determine mount points when available
    mount_point = preferred_mount = None
    if _table_exists("devices"):
        mount_point, preferred_mount = _get_mount_info(conn, device_id)

    rel_root, _ = _resolve_rel_root(
        root_path,
        mount_point,
        preferred_mount,
        already_canonical=already_canonical,
    )
    if rel_root is None:
        return []
    rel_root_str = str(rel_root)

    # Query files from device-specific table
    # Only get active files (exclude deleted files)
    if rel_root_str == ".":
        rows = conn.execute(
            f"SELECT path, size, sha256 FROM {table_name} WHERE status = 'active' ORDER BY path"
        ).fetchall()
    else:
        query = f"""
            SELECT path, size, sha256
            FROM {table_name}
            WHERE status = 'active' AND (path = ? OR path LIKE ?)
            ORDER BY path
        """
        pattern = f"{rel_root_str}/%"
        rows = conn.execute(query, (rel_root_str, pattern)).fetchall()

    # Convert to PayloadFile objects
    files = []
    for row in rows:
        path = row[0]
        # Make path relative to payload root
        if rel_root_str == ".":
            relative_path = path
        elif path.startswith(rel_root_str + '/'):
            relative_path = path[len(rel_root_str) + 1:]
        elif path == rel_root_str:
            relative_path = Path(path).name
        else:
            relative_path = path

        files.append(PayloadFile(
            relative_path=relative_path,
            size=row[1],
            sha256=row[2]
        ))

    return files

def get_fast_files_for_path(conn: sqlite3.Connection, device_id: int, root_path: str) -> List[PayloadFastFile]:
    """
    Get all files under a given root path from the per-device table, using quick_hash.
    """
    root_path = root_path.rstrip("/")
    table_name = get_files_table_name(conn.cursor(), device_id=device_id)
    if not table_name:
        return []

    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT name FROM sqlite_master
        WHERE type='table' AND name=?
        """,
        (table_name,),
    )
    if not cursor.fetchone():
        return []

    def _table_exists(name: str) -> bool:
        return conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
            (name,),
        ).fetchone() is not None

    mount_point = preferred_mount = None
    if _table_exists("devices"):
        mount_point, preferred_mount = _get_mount_info(conn, device_id)

    rel_root, _ = _resolve_rel_root(root_path, mount_point, preferred_mount)
    if rel_root is None:
        return []
    rel_root_str = str(rel_root)

    if rel_root_str == ".":
        rows = conn.execute(
            f"SELECT path, size, quick_hash FROM {table_name} WHERE status = 'active' ORDER BY path"
        ).fetchall()
    else:
        query = f"""
            SELECT path, size, quick_hash
            FROM {table_name}
            WHERE status = 'active' AND (path = ? OR path LIKE ?)
            ORDER BY path
        """
        pattern = f"{rel_root_str}/%"
        rows = conn.execute(query, (rel_root_str, pattern)).fetchall()

    files: List[PayloadFastFile] = []
    for row in rows:
        path = row[0]
        if rel_root_str == ".":
            relative_path = path
        elif path.startswith(rel_root_str + "/"):
            relative_path = path[len(rel_root_str) + 1 :]
        elif path == rel_root_str:
            relative_path = Path(path).name
        else:
            relative_path = path

        files.append(
            PayloadFastFile(
                relative_path=relative_path,
                size=row[1],
                quick_hash=row[2],
            )
        )

    return files

def count_missing_sha256_for_path(conn: sqlite3.Connection, device_id: int, root_path: str) -> int:
    """
    Count files under root_path that are missing SHA256 in the per-device table.

    Uses the same root resolution as get_files_for_path/build_payload.
    """
    table_name = get_files_table_name(conn.cursor(), device_id=device_id)
    if not table_name:
        return 0
    cursor = conn.cursor()
    cursor.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    )
    if not cursor.fetchone():
        return 0

    mount_point, preferred_mount = _get_mount_info(conn, device_id)
    rel_root, _ = _resolve_rel_root(root_path, mount_point, preferred_mount)
    if rel_root is None:
        return 0
    rel_root_str = str(rel_root)

    if rel_root_str == ".":
        return conn.execute(
            f"SELECT COUNT(*) FROM {table_name} WHERE status='active' AND sha256 IS NULL"
        ).fetchone()[0]

    pattern = f"{rel_root_str}/%"
    return conn.execute(
        f"""
        SELECT COUNT(*)
        FROM {table_name}
        WHERE status='active' AND sha256 IS NULL
          AND (path = ? OR path LIKE ?)
        """,
        (rel_root_str, pattern),
    ).fetchone()[0]


def summarize_missing_sha256_for_path(
    conn: sqlite3.Connection,
    root_path: str,
    device_id: Optional[int] = None,
) -> Dict[str, int]:
    """
    Return missing SHA256 summary under a root path.

    Output keys:
      - files: count of active files with sha256 IS NULL under root
      - bytes: sum(size) for those files
    """
    if device_id is None:
        try:
            device_id = os.stat(root_path).st_dev
        except (OSError, IOError):
            return {"files": 0, "bytes": 0}

    table_name = get_files_table_name(conn.cursor(), device_id=device_id)
    if not table_name:
        return {"files": 0, "bytes": 0}
    cursor = conn.cursor()
    cursor.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    )
    if not cursor.fetchone():
        return {"files": 0, "bytes": 0}

    mount_point, preferred_mount = _get_mount_info(conn, device_id)
    rel_root, _ = _resolve_rel_root(root_path, mount_point, preferred_mount)
    if rel_root is None:
        return {"files": 0, "bytes": 0}
    rel_root_str = str(rel_root)

    if rel_root_str == ".":
        row = conn.execute(
            f"""
            SELECT COUNT(*) AS files, COALESCE(SUM(size), 0) AS bytes
            FROM {table_name}
            WHERE status='active' AND sha256 IS NULL
            """
        ).fetchone()
    else:
        pattern = f"{rel_root_str}/%"
        row = conn.execute(
            f"""
            SELECT COUNT(*) AS files, COALESCE(SUM(size), 0) AS bytes
            FROM {table_name}
            WHERE status='active' AND sha256 IS NULL
              AND (path = ? OR path LIKE ?)
            """,
            (rel_root_str, pattern),
        ).fetchone()
    return {
        "files": int((row[0] if row else 0) or 0),
        "bytes": int((row[1] if row else 0) or 0),
    }


def count_active_files_for_path(conn: sqlite3.Connection, device_id: int, root_path: str) -> int:
    """
    Count active files under root_path in the per-device files table.

    Uses the same path resolution logic as build_payload/get_files_for_path.
    """
    if device_id is None:
        return 0

    table_name = get_files_table_name(conn.cursor(), device_id=device_id)
    if not table_name:
        return 0
    cursor = conn.cursor()
    cursor.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    )
    if not cursor.fetchone():
        return 0

    mount_point, preferred_mount = _get_mount_info(conn, device_id)
    count = _count_active_files_in_table(conn, table_name, mount_point, preferred_mount, root_path)
    return 0 if count is None else count


def _count_active_files_in_table(
    conn: sqlite3.Connection,
    table_name: str,
    mount_point: Optional[Path],
    preferred_mount: Optional[Path],
    root_path: str,
) -> Optional[int]:
    """Count active rows under root_path; None when root_path is outside the mounts."""
    rel_root, _ = _resolve_rel_root(root_path, mount_point, preferred_mount)
    if rel_root is None:
        return None
    rel_root_str = str(rel_root)

    if rel_root_str == ".":
        return conn.execute(
            f"SELECT COUNT(*) FROM {table_name} WHERE status='active'"
        ).fetchone()[0]

    pattern = f"{rel_root_str}/%"
    return conn.execute(
        f"""
        SELECT COUNT(*)
        FROM {table_name}
        WHERE status='active'
          AND (path = ? OR path LIKE ?)
        """,
        (rel_root_str, pattern),
    ).fetchone()[0]


def _ensure_payload_orphan_gc_table(conn: sqlite3.Connection) -> None:
    """Ensure staged orphan-GC metadata table exists."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS payload_orphan_gc (
            payload_id INTEGER PRIMARY KEY,
            first_seen_at REAL NOT NULL,
            last_seen_at REAL NOT NULL,
            seen_count INTEGER NOT NULL DEFAULT 1,
            last_root_path TEXT,
            last_device_id INTEGER,
            FOREIGN KEY (payload_id) REFERENCES payloads(payload_id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_payload_orphan_gc_last_seen
        ON payload_orphan_gc(last_seen_at)
        """
    )


def _is_mount_alias_ambiguous(conn: sqlite3.Connection, device_id: Optional[int], root_path: str) -> bool:
    """
    Return True when a root path has active catalog files only under a mount alias.

    This prevents pruning when a payload path might still exist under an alternate
    mount point (for example /data/media vs /stash/media on the same dataset).
    """
    if device_id is None:
        return False

    mount_point, preferred_mount = _get_mount_info(conn, device_id)
    return any(
        count_active_files_for_path(conn, device_id, alias_root) > 0
        for alias_root in _mount_alias_roots(mount_point, preferred_mount, root_path)
    )


def _mount_alias_roots(
    mount_point: Optional[Path], preferred_mount: Optional[Path], root_path: str
) -> List[str]:
    """Return root_path re-expressed under the filesystem's other mount target."""
    if not mount_point or not preferred_mount or mount_point == preferred_mount:
        return []
    root = Path(root_path)
    out: List[str] = []
    for source_base, target_base in ((mount_point, preferred_mount), (preferred_mount, mount_point)):
        try:
            rel = root.relative_to(source_base)
        except ValueError:
            continue
        alias_root = str(target_base / rel)
        if alias_root != root_path:
            out.append(alias_root)
    return out


def _devices_registered(conn: sqlite3.Connection) -> bool:
    """True when the catalog has a devices registry with at least one row."""
    try:
        return conn.execute("SELECT 1 FROM devices LIMIT 1").fetchone() is not None
    except sqlite3.Error:
        return False


def _verified_orphan_file_count(
    conn: sqlite3.Connection,
    *,
    fs_uuid: Optional[str],
    device_id: Optional[int],
    root_path: str,
) -> Tuple[int, bool]:
    """Return (active file count, alias_ambiguous) from the payload's verified table.

    Resolved by the payload's durable fs_uuid when recorded, else its stored
    devices-row id; never by a live st_dev. Raises FilesystemIdentityError
    when identity cannot be verified, the root (or its nearest existing
    ancestor) is live on another filesystem, or the root lies outside that
    filesystem's mounts, so the caller keeps the payload (issue #16).
    """
    if fs_uuid:
        verified = resolve_verified_files_table(conn.cursor(), fs_uuid=fs_uuid)
    else:
        verified = resolve_verified_files_table(conn.cursor(), device_id=int(device_id))
    # The registry row only proves which table to read. The root itself may
    # sit on a nested mount of another filesystem, which a lexical prefix
    # check cannot see, so verify the live filesystem of the root (or, when
    # it is gone, of its nearest existing ancestor) before counting.
    from hashall import fs_utils

    probe = Path(root_path)
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    live_uuid = fs_utils.get_filesystem_uuid(str(probe))
    if live_uuid != verified.fs_uuid:
        raise FilesystemIdentityError(
            f"{root_path} is on live filesystem {live_uuid} (checked at {probe}), "
            f"not the payload's {verified.fs_uuid}."
        )
    mount_point = Path(verified.mount_point) if verified.mount_point else None
    preferred_mount = Path(verified.base) if verified.base else None
    count = _count_active_files_in_table(
        conn, verified.files_table, mount_point, preferred_mount, root_path
    )
    if count is None:
        raise FilesystemIdentityError(
            f"{root_path} is not under {verified.fs_uuid}'s registered mount {verified.base}."
        )
    ambiguous = any(
        (_count_active_files_in_table(conn, verified.files_table, mount_point, preferred_mount, alias) or 0) > 0
        for alias in _mount_alias_roots(mount_point, preferred_mount, root_path)
    )
    return int(count), ambiguous


def prune_orphan_payloads(
    conn: sqlite3.Connection,
    roots: Optional[List[str]] = None,
    sample_limit: int = 5,
    max_prune_count: Optional[int] = None,
    max_prune_fraction: Optional[float] = None,
) -> Dict[str, object]:
    """
    Two-phase orphan payload GC:
    - Phase 1: mark candidate orphans
    - Phase 2: prune only aged candidates (seen repeatedly + past grace window)

    A payload is considered orphaned when:
    - It has no torrent_instances reference, AND
    - It has no active files in the files_{device_id} catalog.
    """
    _ensure_payload_orphan_gc_table(conn)

    now = time.time()
    scope_sql = ""
    if roots:
        normalized_roots: List[str] = []
        seen_roots = set()
        for root in roots:
            root_s = str(root).strip()
            if not root_s:
                continue
            if root_s != "/":
                root_s = root_s.rstrip("/")
            if not root_s:
                root_s = "/"
            if root_s in seen_roots:
                continue
            seen_roots.add(root_s)
            normalized_roots.append(root_s)

        if normalized_roots:
            # Avoid deep OR expression trees for large root scopes by using
            # a temp table + EXISTS predicate.
            conn.execute(
                """
                CREATE TEMP TABLE IF NOT EXISTS tmp_payload_scope_roots (
                    root_path TEXT PRIMARY KEY
                )
                """
            )
            conn.execute("DELETE FROM tmp_payload_scope_roots")
            conn.executemany(
                "INSERT OR IGNORE INTO tmp_payload_scope_roots (root_path) VALUES (?)",
                [(root_s,) for root_s in normalized_roots],
            )
            scope_sql = """
            AND EXISTS (
                SELECT 1
                FROM tmp_payload_scope_roots sr
                WHERE p.root_path = sr.root_path
                   OR (
                       length(p.root_path) > length(sr.root_path)
                       AND substr(p.root_path, 1, length(sr.root_path) + 1) = sr.root_path || '/'
                   )
            )
            """

    fs_uuid_select = "p.fs_uuid" if _table_has_column(conn, "payloads", "fs_uuid") else "NULL"
    candidates = conn.execute(
        f"""
        SELECT p.payload_id, p.device_id, p.root_path, {fs_uuid_select}
        FROM payloads p
        LEFT JOIN (
            SELECT payload_id, COUNT(*) AS ref_count
            FROM torrent_instances
            GROUP BY payload_id
        ) ti ON ti.payload_id = p.payload_id
        WHERE COALESCE(ti.ref_count, 0) = 0
        {scope_sql}
        ORDER BY p.payload_id
        """
    ).fetchall()

    total_payloads = conn.execute(
        f"SELECT COUNT(*) FROM payloads p WHERE 1=1 {scope_sql}",
    ).fetchone()[0]

    existing_gc = {
        int(row[0]): (float(row[1]), int(row[2]))
        for row in conn.execute(
            "SELECT payload_id, first_seen_at, seen_count FROM payload_orphan_gc"
        ).fetchall()
    }

    aged_prunable_ids: List[int] = []
    pruned_samples: List[str] = []
    candidate_samples: List[str] = []
    new_candidates = 0
    kept_with_files = 0
    kept_alias_ambiguous = 0
    kept_identity_unverified = 0
    identity_unverified_samples: List[str] = []
    tracked_candidates = 0
    # With a devices registry, "no active files" is only trusted from the
    # payload's verified files table: a stale device_id can name another
    # filesystem's table (or none), which reads as empty and would delete a
    # live payload (issue #16). Payloads with no recorded identity, and
    # legacy catalogs without registered devices, keep the old lookup.
    registered = _devices_registered(conn)

    for row in candidates:
        payload_id = int(row[0])
        device_id = row[1]
        root_path = row[2]
        payload_fs_uuid = str(row[3] or "").strip() or None
        if registered and (payload_fs_uuid or device_id is not None):
            try:
                active_count, alias_ambiguous = _verified_orphan_file_count(
                    conn, fs_uuid=payload_fs_uuid, device_id=device_id, root_path=root_path
                )
            except FilesystemIdentityError as exc:
                kept_identity_unverified += 1
                if len(identity_unverified_samples) < sample_limit:
                    identity_unverified_samples.append(f"{root_path}: {exc}")
                conn.execute("DELETE FROM payload_orphan_gc WHERE payload_id = ?", (payload_id,))
                continue
        else:
            active_count = count_active_files_for_path(conn, device_id, root_path)
            alias_ambiguous = None
        if active_count > 0:
            kept_with_files += 1
            conn.execute("DELETE FROM payload_orphan_gc WHERE payload_id = ?", (payload_id,))
            continue

        if alias_ambiguous is None:
            alias_ambiguous = _is_mount_alias_ambiguous(conn, device_id, root_path)
        if alias_ambiguous:
            kept_alias_ambiguous += 1
            conn.execute("DELETE FROM payload_orphan_gc WHERE payload_id = ?", (payload_id,))
            continue

        tracked_candidates += 1
        if len(candidate_samples) < sample_limit:
            candidate_samples.append(root_path)

        prior = existing_gc.get(payload_id)
        if prior is None:
            new_candidates += 1
            seen_count = 1
            first_seen_at = now
            conn.execute(
                """
                INSERT INTO payload_orphan_gc (
                    payload_id, first_seen_at, last_seen_at, seen_count, last_root_path, last_device_id
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(payload_id) DO UPDATE SET
                    first_seen_at = excluded.first_seen_at,
                    last_seen_at = excluded.last_seen_at,
                    seen_count = excluded.seen_count,
                    last_root_path = excluded.last_root_path,
                    last_device_id = excluded.last_device_id
                """,
                (payload_id, first_seen_at, now, seen_count, root_path, device_id),
            )
        else:
            first_seen_at, previous_seen_count = prior
            seen_count = previous_seen_count + 1
            conn.execute(
                """
                UPDATE payload_orphan_gc
                SET last_seen_at = ?, seen_count = ?, last_root_path = ?, last_device_id = ?
                WHERE payload_id = ?
                """,
                (now, seen_count, root_path, device_id, payload_id),
            )

        age_seconds = now - first_seen_at
        if seen_count >= ORPHAN_GC_MIN_SEEN_RUNS and age_seconds >= ORPHAN_GC_MIN_AGE_SECONDS:
            aged_prunable_ids.append(payload_id)
            if len(pruned_samples) < sample_limit:
                pruned_samples.append(root_path)

    # Drop GC markers for payloads that no longer exist.
    conn.execute(
        "DELETE FROM payload_orphan_gc WHERE payload_id NOT IN (SELECT payload_id FROM payloads)"
    )

    # Limits: explicit args > env vars > module defaults.
    effective_max_prune_count = ORPHAN_GC_MAX_PRUNE_COUNT
    try:
        effective_max_prune_count = int(
            os.environ.get("HASHALL_ORPHAN_GC_MAX_PRUNE_COUNT", str(ORPHAN_GC_MAX_PRUNE_COUNT))
        )
    except (ValueError, TypeError):
        pass
    if max_prune_count is not None:
        effective_max_prune_count = int(max_prune_count)

    effective_max_prune_fraction = ORPHAN_GC_MAX_PRUNE_FRACTION
    try:
        effective_max_prune_fraction = float(
            os.environ.get("HASHALL_ORPHAN_GC_MAX_PRUNE_FRACTION", str(ORPHAN_GC_MAX_PRUNE_FRACTION))
        )
    except (ValueError, TypeError):
        pass
    if max_prune_fraction is not None:
        effective_max_prune_fraction = float(max_prune_fraction)

    block_reason: Optional[str] = None
    if aged_prunable_ids and total_payloads >= ORPHAN_GC_SPIKE_MIN_TOTAL:
        prune_fraction = len(aged_prunable_ids) / total_payloads
        if len(aged_prunable_ids) > effective_max_prune_count:
            block_reason = (
                f"candidate_count_exceeds_limit ({len(aged_prunable_ids)}>{effective_max_prune_count})"
            )
        elif prune_fraction > effective_max_prune_fraction:
            block_reason = (
                f"candidate_fraction_exceeds_limit ({prune_fraction:.3f}>{effective_max_prune_fraction:.3f})"
            )

    pruned_ids: List[int] = []
    if aged_prunable_ids and block_reason is None:
        pruned_ids = list(aged_prunable_ids)
        conn.executemany(
            "DELETE FROM payloads WHERE payload_id = ?",
            [(pid,) for pid in pruned_ids],
        )
        conn.executemany(
            "DELETE FROM payload_orphan_gc WHERE payload_id = ?",
            [(pid,) for pid in pruned_ids],
        )

    conn.commit()

    return {
        "candidates": len(candidates),
        "tracked_candidates": tracked_candidates,
        "new_candidates": new_candidates,
        "aged_candidates": len(aged_prunable_ids),
        "pruned": len(pruned_ids),
        "kept_with_files": kept_with_files,
        "kept_alias_ambiguous": kept_alias_ambiguous,
        "kept_identity_unverified": kept_identity_unverified,
        "identity_unverified_samples": identity_unverified_samples,
        "samples": pruned_samples,
        "candidate_samples": candidate_samples,
        "block_reason": block_reason,
        "total_payloads": total_payloads,
        "min_seen_runs": ORPHAN_GC_MIN_SEEN_RUNS,
        "min_age_seconds": ORPHAN_GC_MIN_AGE_SECONDS,
        "max_prune_count": effective_max_prune_count,
        "max_prune_fraction": effective_max_prune_fraction,
        "spike_min_total": ORPHAN_GC_SPIKE_MIN_TOTAL,
    }


def get_payload_file_rows(
    conn: sqlite3.Connection,
    root_path: str,
    device_id: Optional[int] = None
) -> List[PayloadFileRow]:
    """
    Return payload file rows with table paths and inodes.

    Uses the same root resolution as get_files_for_path.
    """
    if device_id is None:
        try:
            device_id = os.stat(root_path).st_dev
        except (OSError, IOError):
            return []

    table_name = get_files_table_name(conn.cursor(), device_id=device_id)
    if not table_name:
        return []
    cursor = conn.cursor()
    cursor.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    )
    if not cursor.fetchone():
        return []

    mount_point = preferred_mount = None
    if conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='devices'"
    ).fetchone():
        mount_point, preferred_mount = _get_mount_info(conn, device_id)

    rel_root, _ = _resolve_rel_root(root_path, mount_point, preferred_mount)
    if rel_root is None:
        return []
    rel_root_str = str(rel_root)

    if rel_root_str == ".":
        rows = conn.execute(
            f"SELECT path, size, sha256, inode FROM {table_name} WHERE status = 'active' ORDER BY path"
        ).fetchall()
    else:
        query = f"""
            SELECT path, size, sha256, inode
            FROM {table_name}
            WHERE status = 'active' AND (path = ? OR path LIKE ?)
            ORDER BY path
        """
        pattern = f"{rel_root_str}/%"
        rows = conn.execute(query, (rel_root_str, pattern)).fetchall()

    results: List[PayloadFileRow] = []
    for row in rows:
        path = row[0]
        if rel_root_str == ".":
            relative_path = path
        elif path.startswith(rel_root_str + '/'):
            relative_path = path[len(rel_root_str) + 1:]
        elif path == rel_root_str:
            relative_path = Path(path).name
        else:
            relative_path = path

        results.append(PayloadFileRow(
            path=path,
            relative_path=relative_path,
            size=row[1],
            sha256=row[2],
            inode=row[3]
        ))

    return results


def build_payload(
    conn: sqlite3.Connection,
    root_path: str,
    device_id: Optional[int] = None,
    *,
    already_canonical: bool = False,
) -> Payload:
    """
    Build or update payload for a given root path.

    Args:
        conn: Database connection
        root_path: Root directory path
        device_id: Optional device ID (will be derived from root_path if not provided)

    Returns:
        Payload object (may be incomplete)
    """
    # Canonicalize root path for consistent device resolution
    root = Path(root_path)
    if root.is_absolute() and not already_canonical:
        root = canonicalize_path(root)

    # Neither a live st_dev nor a stored payloads.device_id is a catalog key:
    # kernel ids are reused across datasets (issue #12). Map the root to its
    # registered row (by live fs_uuid, or by a passed id whose mount is still
    # that filesystem), and build nothing when identity cannot be verified.
    try:
        verified_device_id = _catalog_device_id_for_payload_root(conn, root, device_id)
    except FilesystemIdentityError as exc:
        print(f"⛔ Payload {root}: filesystem identity check failed: {exc}")
        return Payload(
            payload_id=None,
            payload_hash=None,
            device_id=None,
            root_path=str(root),
            file_count=0,
            total_bytes=0,
            status='incomplete',
            last_built_at=None,
            fs_uuid=None,
        )
    if verified_device_id is not None:
        device_id = verified_device_id

    # Derive device_id from root_path if not provided (legacy catalogs only).
    if device_id is None:
        try:
            device_id = os.stat(root).st_dev
        except (OSError, IOError):
            # Path doesn't exist or is inaccessible
            return Payload(
                payload_id=None,
                payload_hash=None,
                device_id=None,
                root_path=str(root),
                file_count=0,
                total_bytes=0,
                status='incomplete',
                last_built_at=None,
                fs_uuid=None,
            )

    fs_uuid = _resolve_fs_uuid_for_device(conn, device_id)
    if fs_uuid is None:
        try:
            fs_uuid = get_filesystem_uuid(str(root))
        except Exception:
            fs_uuid = None

    # Normalize to preferred mount point when the same filesystem is mounted at
    # multiple targets (ZFS alternate mount points, etc).
    if not already_canonical:
        try:
            if conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='devices'"
            ).fetchone():
                mount_point, preferred_mount = _get_mount_info(conn, device_id)
                for base in (preferred_mount, mount_point):
                    if base is None:
                        continue
                    remapped = remap_to_mount_alias(root, base)
                    if remapped is not None:
                        root = remapped
                        break
        except Exception:
            pass

    # Get files from device-specific table
    files = get_files_for_path(conn, device_id, str(root), already_canonical=already_canonical)

    if not files:
        return Payload(
            payload_id=None,
            payload_hash=None,
            device_id=device_id,
            root_path=str(root),
            file_count=0,
            total_bytes=0,
            status='incomplete',
            last_built_at=None,
            fs_uuid=fs_uuid,
        )

    # Compute statistics
    file_count = len(files)
    total_bytes = sum(f.size for f in files)

    # Compute payload hash
    payload_hash = compute_payload_hash(files)
    status = 'complete' if payload_hash else 'incomplete'

    return Payload(
        payload_id=None,  # Will be set on insert
        payload_hash=payload_hash,
        device_id=device_id,
        root_path=str(root),
        file_count=file_count,
        total_bytes=total_bytes,
        status=status,
        last_built_at=time.time() if payload_hash else None,
        fs_uuid=fs_uuid,
    )


def _hash_inode_group_worker(abs_path: str, progress_cb=None) -> tuple:
    """Worker: hash one inode group's representative file."""
    try:
        sha1, sha256 = compute_full_hashes(abs_path, progress_cb=progress_cb)
        return (abs_path, sha1, sha256)
    except (OSError, IOError):
        return (abs_path, None, None)


def upgrade_payload_missing_sha256(conn: sqlite3.Connection, root_path: str,
                                   device_id: Optional[int] = None,
                                   parallel: bool = False,
                                   workers: int | None = None,
                                   progress_cb=None) -> int:
    """
    Upgrade missing SHA256 values for files in a payload.

    Uses inode grouping to hash once per hardlinked file set.
    Returns number of inode groups hashed.
    """
    # Resolve the catalog table from the live filesystem, never from a bare
    # device_id: callers pass live st_dev or stored payload ids, and either can
    # name another dataset after st_dev reuse (issue #12). Hashes are written
    # back, so refuse when identity cannot be verified.
    live_root = Path(root_path)
    if live_root.is_absolute():
        live_root = canonicalize_path(live_root)
    if not live_root.exists():
        return 0
    try:
        verified = resolve_verified_files_table(conn.cursor(), live_path=str(live_root))
    except FilesystemIdentityError as exc:
        print(f"⛔ Skipping SHA256 upgrade for {root_path}: filesystem identity check failed: {exc}")
        return 0
    table_name = verified.files_table
    mount_point = Path(verified.mount_point) if verified.mount_point else None
    preferred_mount = Path(verified.base) if verified.base else None
    rel_root, root = _resolve_rel_root(root_path, mount_point, preferred_mount)
    if rel_root is None:
        return 0
    rel_root_str = str(rel_root)

    if rel_root_str == ".":
        rows = conn.execute(
            f"""
            SELECT path, inode, size
            FROM {table_name}
            WHERE status = 'active' AND sha256 IS NULL
            ORDER BY path
            """
        ).fetchall()
    else:
        pattern = f"{rel_root_str}/%"
        rows = conn.execute(
            f"""
            SELECT path, inode, size
            FROM {table_name}
            WHERE status = 'active' AND sha256 IS NULL
              AND (path = ? OR path LIKE ?)
            ORDER BY path
            """,
            (rel_root_str, pattern),
        ).fetchall()

    if not rows:
        return 0

    # Group by inode (hardlinks share inode on same device)
    inode_groups = {}
    for row in rows:
        path, inode, size = row[0], row[1], row[2]
        key = (inode, size) if inode is not None else (path, size)
        inode_groups.setdefault(key, []).append(path)

    base_mount = preferred_mount or mount_point
    if base_mount is None and root.is_absolute():
        base_mount = Path("/")

    # Build work items: (abs_path_str, inode, size, paths)
    work_items = []
    for (inode, size), paths in inode_groups.items():
        rel_path = paths[0]
        abs_path = Path(rel_path) if base_mount is None else base_mount / rel_path
        work_items.append((str(abs_path), inode, size, paths))

    cursor = conn.cursor()
    has_hash_source = "hash_source" in {
        str(col[1]) for col in conn.execute(f"PRAGMA table_info({table_name})").fetchall() if len(col) > 1
    }
    upgraded = 0
    batch_size = 500
    total_groups = len(work_items)
    total_bytes = sum(max(0, int(item[2] or 0)) for item in work_items)
    completed_bytes = 0

    def _apply_result(abs_path_str, sha1, sha256, inode, size, rel_path):
        if sha1 is None:
            return False
        if inode is None:
            if has_hash_source:
                cursor.execute(
                    f"UPDATE {table_name} SET sha1 = ?, sha256 = ?, hash_source = ?, "
                    f"last_modified_at = datetime('now') "
                    f"WHERE path = ? AND status = 'active'",
                    (sha1, sha256, "calculated", rel_path),
                )
            else:
                cursor.execute(
                    f"UPDATE {table_name} SET sha1 = ?, sha256 = ?, last_modified_at = datetime('now') "
                    f"WHERE path = ? AND status = 'active'",
                    (sha1, sha256, rel_path),
                )
        else:
            if has_hash_source:
                cursor.execute(
                    f"UPDATE {table_name} SET sha1 = ?, sha256 = ?, hash_source = ?, "
                    f"last_modified_at = datetime('now') "
                    f"WHERE inode = ? AND size = ? AND status = 'active'",
                    (sha1, sha256, "calculated", inode, size),
                )
            else:
                cursor.execute(
                    f"UPDATE {table_name} SET sha1 = ?, sha256 = ?, last_modified_at = datetime('now') "
                    f"WHERE inode = ? AND size = ? AND status = 'active'",
                    (sha1, sha256, inode, size),
                )
        return True

    def _emit(event: str, done: int, path: str = "", **meta) -> None:
        if progress_cb is None:
            return
        try:
            progress_cb(event, done, total_groups, path, **meta)
            return
        except TypeError:
            # Backward-compatible callback signature.
            try:
                progress_cb(event, done, total_groups, path)
            except Exception:
                pass
            return
        except Exception:
            # Keep hashing resilient even if progress output callback fails.
            return

    _emit("start", 0, "", total_bytes=total_bytes, hashed_bytes=0)

    if parallel and len(work_items) > 1:
        pool_workers = max(1, workers or (os.cpu_count() or 1))
        with ThreadPoolExecutor(max_workers=pool_workers) as executor:
            future_to_item = {
                executor.submit(_hash_inode_group_worker, item[0]): item
                for item in work_items
            }
            batch_count = 0
            for future in as_completed(future_to_item):
                item = future_to_item[future]
                abs_path_str, inode, size, paths = item
                result_path, sha1, sha256 = future.result()
                if _apply_result(abs_path_str, sha1, sha256, inode, size, paths[0]):
                    upgraded += 1
                    completed_bytes += max(0, int(size or 0))
                _emit(
                    "progress",
                    upgraded,
                    abs_path_str,
                    group_bytes_total=max(0, int(size or 0)),
                    group_bytes_done=max(0, int(size or 0)),
                    total_bytes=total_bytes,
                    hashed_bytes=completed_bytes,
                )
                batch_count += 1
                if batch_count >= batch_size:
                    conn.commit()
                    batch_count = 0
    else:
        for abs_path_str, inode, size, paths in work_items:
            group_size = max(0, int(size or 0))
            _emit(
                "group_start",
                upgraded,
                abs_path_str,
                group_bytes_total=group_size,
                total_bytes=total_bytes,
                hashed_bytes=completed_bytes,
            )

            def _chunk_progress(done_bytes: int, file_total_bytes: int, _abs_path: str) -> None:
                _emit(
                    "chunk",
                    upgraded,
                    abs_path_str,
                    group_bytes_done=max(0, int(done_bytes or 0)),
                    group_bytes_total=max(0, int(file_total_bytes or group_size)),
                    total_bytes=total_bytes,
                    hashed_bytes=completed_bytes + max(0, int(done_bytes or 0)),
                )

            _, sha1, sha256 = _hash_inode_group_worker(abs_path_str, progress_cb=_chunk_progress)
            if _apply_result(abs_path_str, sha1, sha256, inode, size, paths[0]):
                upgraded += 1
                completed_bytes += group_size
            _emit(
                "progress",
                upgraded,
                abs_path_str,
                group_bytes_total=group_size,
                group_bytes_done=group_size,
                total_bytes=total_bytes,
                hashed_bytes=completed_bytes,
            )

    conn.commit()
    _emit("done", upgraded, "", total_bytes=total_bytes, hashed_bytes=completed_bytes)
    return upgraded


def upsert_payload(conn: sqlite3.Connection, payload: Payload, *, commit: bool = True) -> int:
    """
    Insert or update a payload in the database.

    Args:
        conn: Database connection
        payload: Payload object

    Returns:
        payload_id (int)
    """
    has_fs_uuid = _table_has_column(conn, "payloads", "fs_uuid")
    payload_fs_uuid = str(payload.fs_uuid or "").strip() if payload.fs_uuid else None
    if payload_fs_uuid is None:
        payload_fs_uuid = _resolve_fs_uuid_for_device(conn, payload.device_id)

    # Check if payload with this root_path already exists (scoped to fs_uuid when available)
    if has_fs_uuid and payload_fs_uuid:
        existing = conn.execute(
            "SELECT payload_id FROM payloads WHERE root_path = ? AND fs_uuid = ?",
            (payload.root_path, payload_fs_uuid),
        ).fetchone()
    elif payload.device_id is None:
        existing = conn.execute(
            "SELECT payload_id FROM payloads WHERE root_path = ? AND device_id IS NULL",
            (payload.root_path,),
        ).fetchone()
    else:
        existing = conn.execute(
            "SELECT payload_id FROM payloads WHERE root_path = ? AND device_id = ?",
            (payload.root_path, payload.device_id),
        ).fetchone()

    if existing:
        # Update existing
        payload_id = existing[0]
        if has_fs_uuid:
            conn.execute(
                """
                UPDATE payloads
                SET payload_hash = ?, device_id = ?, fs_uuid = ?, file_count = ?,
                    total_bytes = ?, status = ?, last_built_at = ?,
                    updated_at = julianday('now')
                WHERE payload_id = ?
                """,
                (
                    payload.payload_hash,
                    payload.device_id,
                    payload_fs_uuid,
                    payload.file_count,
                    payload.total_bytes,
                    payload.status,
                    payload.last_built_at,
                    payload_id,
                ),
            )
        else:
            conn.execute(
                """
                UPDATE payloads
                SET payload_hash = ?, device_id = ?, file_count = ?,
                    total_bytes = ?, status = ?, last_built_at = ?,
                    updated_at = julianday('now')
                WHERE payload_id = ?
                """,
                (
                    payload.payload_hash,
                    payload.device_id,
                    payload.file_count,
                    payload.total_bytes,
                    payload.status,
                    payload.last_built_at,
                    payload_id,
                ),
            )
    else:
        # Insert new
        if has_fs_uuid:
            cursor = conn.execute(
                """
                INSERT INTO payloads (
                    payload_hash, device_id, fs_uuid, root_path, file_count,
                    total_bytes, status, last_built_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    payload.payload_hash,
                    payload.device_id,
                    payload_fs_uuid,
                    payload.root_path,
                    payload.file_count,
                    payload.total_bytes,
                    payload.status,
                    payload.last_built_at,
                ),
            )
        else:
            cursor = conn.execute(
                """
                INSERT INTO payloads (
                    payload_hash, device_id, root_path, file_count,
                    total_bytes, status, last_built_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    payload.payload_hash,
                    payload.device_id,
                    payload.root_path,
                    payload.file_count,
                    payload.total_bytes,
                    payload.status,
                    payload.last_built_at,
                ),
            )
        payload_id = cursor.lastrowid

    if commit:
        conn.commit()
    return payload_id


def upsert_torrent_instance(conn: sqlite3.Connection, torrent: TorrentInstance, *, commit: bool = True) -> None:
    """
    Insert or update a torrent instance in the database.

    Args:
        conn: Database connection
        torrent: TorrentInstance object
    """
    has_fs_uuid = _table_has_column(conn, "torrent_instances", "fs_uuid")
    torrent_fs_uuid = str(torrent.fs_uuid or "").strip() if torrent.fs_uuid else None
    if torrent_fs_uuid is None:
        torrent_fs_uuid = _resolve_fs_uuid_for_device(conn, torrent.device_id)

    if has_fs_uuid:
        conn.execute(
            """
            INSERT OR REPLACE INTO torrent_instances (
                torrent_hash, payload_id, device_id, fs_uuid, save_path, root_name,
                category, tags, last_seen_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, julianday('now'))
            """,
            (
                torrent.torrent_hash,
                torrent.payload_id,
                torrent.device_id,
                torrent_fs_uuid,
                torrent.save_path,
                torrent.root_name,
                torrent.category,
                torrent.tags,
                torrent.last_seen_at,
            ),
        )
    else:
        conn.execute(
            """
            INSERT OR REPLACE INTO torrent_instances (
                torrent_hash, payload_id, device_id, save_path, root_name,
                category, tags, last_seen_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, julianday('now'))
            """,
            (
                torrent.torrent_hash,
                torrent.payload_id,
                torrent.device_id,
                torrent.save_path,
                torrent.root_name,
                torrent.category,
                torrent.tags,
                torrent.last_seen_at,
            ),
        )
    if commit:
        conn.commit()


def get_payload_by_id(conn: sqlite3.Connection, payload_id: int) -> Optional[Payload]:
    """Get payload by ID."""
    has_fs_uuid = _table_has_column(conn, "payloads", "fs_uuid")
    if has_fs_uuid:
        row = conn.execute(
            """
            SELECT payload_id, payload_hash, device_id, root_path, file_count,
                   total_bytes, status, last_built_at, fs_uuid
            FROM payloads
            WHERE payload_id = ?
            """,
            (payload_id,),
        ).fetchone()
    else:
        row = conn.execute(
            """
            SELECT payload_id, payload_hash, device_id, root_path, file_count,
                   total_bytes, status, last_built_at
            FROM payloads
            WHERE payload_id = ?
            """,
            (payload_id,),
        ).fetchone()

    if not row:
        return None

    return Payload(
        payload_id=row[0],
        payload_hash=row[1],
        device_id=row[2],
        root_path=row[3],
        file_count=row[4],
        total_bytes=row[5],
        status=row[6],
        last_built_at=row[7],
        fs_uuid=(row[8] if has_fs_uuid else None),
    )


def get_payloads_by_hash(conn: sqlite3.Connection, payload_hash: str,
                         device_id: Optional[int] = None,
                         status: Optional[str] = "complete",
                         fs_uuid: Optional[str] = None) -> List[Payload]:
    """Get payloads by payload_hash, optionally filtering by device and status."""
    if not payload_hash:
        return []

    query = "SELECT * FROM payloads WHERE payload_hash = ?"
    params: List[object] = [payload_hash]

    has_fs_uuid = _table_has_column(conn, "payloads", "fs_uuid")
    fs_uuid_text = str(fs_uuid or "").strip() if fs_uuid else ""

    if has_fs_uuid and fs_uuid_text:
        query += " AND fs_uuid = ?"
        params.append(fs_uuid_text)
    elif device_id is not None:
        query += " AND device_id = ?"
        params.append(device_id)

    if status:
        query += " AND status = ?"
        params.append(status)

    query += " ORDER BY payload_id"
    if has_fs_uuid:
        query = query.replace("SELECT *", "SELECT payload_id, payload_hash, device_id, root_path, file_count, total_bytes, status, last_built_at, fs_uuid")
    else:
        query = query.replace("SELECT *", "SELECT payload_id, payload_hash, device_id, root_path, file_count, total_bytes, status, last_built_at")

    rows = conn.execute(query, params).fetchall()
    return [
        Payload(
            payload_id=row[0],
            payload_hash=row[1],
            device_id=row[2],
            root_path=row[3],
            file_count=row[4],
            total_bytes=row[5],
            status=row[6],
            last_built_at=row[7],
            fs_uuid=(row[8] if has_fs_uuid else None),
        )
        for row in rows
    ]


def get_torrent_siblings(conn: sqlite3.Connection, torrent_hash: str) -> List[str]:
    """
    Get all torrent hashes that map to the same payload hash.

    Args:
        conn: Database connection
        torrent_hash: Torrent hash to find siblings for

    Returns:
        List of torrent hashes (including the input hash)
    """
    # Get payload_id and payload_hash for this torrent
    row = conn.execute(
        """
        SELECT ti.payload_id, p.payload_hash
        FROM torrent_instances ti
        LEFT JOIN payloads p ON ti.payload_id = p.payload_id
        WHERE ti.torrent_hash = ?
        """,
        (torrent_hash,)
    ).fetchone()

    if not row:
        return []

    payload_id, payload_hash = row

    if payload_hash:
        payload_rows = conn.execute(
            "SELECT payload_id FROM payloads WHERE payload_hash = ?",
            (payload_hash,)
        ).fetchall()
        payload_ids = [r[0] for r in payload_rows]
        if not payload_ids:
            return []
        placeholders = ",".join(["?"] * len(payload_ids))
        rows = conn.execute(
            f"SELECT torrent_hash FROM torrent_instances WHERE payload_id IN ({placeholders}) ORDER BY torrent_hash",
            payload_ids
        ).fetchall()
        return [r[0] for r in rows]

    # Get all torrents with this payload_id
    rows = conn.execute(
        "SELECT torrent_hash FROM torrent_instances WHERE payload_id = ? ORDER BY torrent_hash",
        (payload_id,)
    ).fetchall()

    return [r[0] for r in rows]


def get_torrent_instance(conn: sqlite3.Connection, torrent_hash: str) -> Optional[TorrentInstance]:
    """Get torrent instance by hash."""
    has_fs_uuid = _table_has_column(conn, "torrent_instances", "fs_uuid")
    if has_fs_uuid:
        row = conn.execute(
            """
            SELECT torrent_hash, payload_id, device_id, save_path, root_name,
                   category, tags, last_seen_at, fs_uuid
            FROM torrent_instances
            WHERE torrent_hash = ?
            """,
            (torrent_hash,),
        ).fetchone()
    else:
        row = conn.execute(
            """
            SELECT torrent_hash, payload_id, device_id, save_path, root_name,
                   category, tags, last_seen_at
            FROM torrent_instances
            WHERE torrent_hash = ?
            """,
            (torrent_hash,),
        ).fetchone()

    if not row:
        return None

    return TorrentInstance(
        torrent_hash=row[0],
        payload_id=row[1],
        device_id=row[2],
        save_path=row[3],
        root_name=row[4],
        category=row[5],
        tags=row[6],
        last_seen_at=row[7],
        fs_uuid=(row[8] if has_fs_uuid else None),
    )
