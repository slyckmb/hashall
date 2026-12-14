# gptrail: pyco-hashall-003-26Jun25-smart-verify-2cfc4c
import os
import stat as _stat_mod
import hashlib
import sqlite3
import uuid
import time
import threading
import statistics
import shutil
import unicodedata
import sys
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from pathlib import Path
from typing import Dict, Set, Tuple, Optional, Callable, TypeVar
from dataclasses import dataclass
from datetime import datetime
from tqdm import tqdm
from hashall.model import connect_db, init_db_schema
from hashall.device import (
    FilesystemIdentityError,
    register_or_update_device,
    ensure_files_table,
    get_files_table_name,
    resolve_verified_files_table,
    verify_registered_identity,
)
from hashall.fs_utils import get_filesystem_uuid, get_mount_point, get_mount_source, get_zfs_metadata
from hashall.pathing import canonicalize_path, is_under
from hashall.hash_progress import HashProgressReporter
from hashall.progress import TwoLineProgress

BATCH_SIZE = 500
BATCH_SIZE_METADATA_MODE = 2000  # Larger batches for read-mostly metadata-only scans

T = TypeVar("T")


def _parse_int_env(name: str, default: int) -> int:
    """Parse int environment variables with safe fallback."""
    raw = os.getenv(name, "").strip()
    if not raw:
        return int(default)
    try:
        return int(raw)
    except ValueError:
        return int(default)


def _is_sqlite_db_locked_error(exc: Exception) -> bool:
    """Return True if the sqlite error indicates lock contention."""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    msg = str(exc).lower()
    return "database is locked" in msg or "database table is locked" in msg


def _run_with_db_lock_retry(
    fn: Callable[[], T],
    *,
    quiet: bool = True,
    label: str = "db-op",
) -> T:
    """
    Run sqlite work with lock-aware retries.

    Configurable via env:
    - HASHALL_DB_LOCK_RETRY_SECS (default 30)
    - HASHALL_DB_LOCK_MAX_RETRIES (default 0 = unlimited)
    """
    retry_secs = max(1, _parse_int_env("HASHALL_DB_LOCK_RETRY_SECS", 30))
    max_retries = max(0, _parse_int_env("HASHALL_DB_LOCK_MAX_RETRIES", 0))
    attempt = 0

    while True:
        try:
            return fn()
        except sqlite3.OperationalError as exc:
            if not _is_sqlite_db_locked_error(exc):
                raise
            attempt += 1
            if max_retries and attempt > max_retries:
                raise
            if not quiet:
                print(f"  [lock-wait] {label} attempt={attempt} sleep={retry_secs}s")
            time.sleep(retry_secs)


@dataclass
class ScanStats:
    """Statistics for a scan session."""
    files_scanned: int = 0
    files_added: int = 0
    files_updated: int = 0
    files_unchanged: int = 0
    files_deleted: int = 0
    files_skipped_other_device: int = 0
    bytes_hashed: int = 0
    inode_groups_hashed: int = 0  # Unique inodes hashed
    hardlinks_propagated: int = 0  # Hardlinks that got copied hashes
    safety_guard_triggered: bool = False
    files_reactivated: int = 0  # Tombstoned rows found present again, hashes reused
    deletion_skipped_reason: str = ""  # Why the absence-based delete pass did not run
    final_status: str = ""  # completed | partial | interrupted | failed


@dataclass
class ScanResult:
    """Result of a filesystem scan operation (Phase 3A: changed-scope gating).

    Combines ScanStats + metadata for changed-scope gating, backward compatible with
    existing code that expects ScanStats fields.
    """
    # Core metadata for gating
    root_path: Path
    device_id: int
    fs_uuid: str
    had_changes: bool  # True if any additions, updates, or deletions

    # ScanStats fields (backward compatibility)
    files_scanned: int = 0
    files_added: int = 0
    files_updated: int = 0
    files_deleted: int = 0
    files_unchanged: int = 0
    files_skipped_other_device: int = 0
    bytes_hashed: int = 0
    inode_groups_hashed: int = 0
    hardlinks_propagated: int = 0
    safety_guard_triggered: bool = False
    files_reactivated: int = 0
    final_status: str = ""
    deletion_skipped_reason: str = ""


def load_existing_files(
    cursor,
    device_id: int,
    root_path: Path,
    *,
    fs_uuid: Optional[str] = None,
    table_name: Optional[str] = None,
    include_deleted: bool = False,
) -> dict:
    """
    Load existing files from DB for incremental scan (scoped to root_path).

    Args:
        cursor: Database cursor for executing SQL commands
        device_id: Device ID to query (legacy lookup key; transient across reboots)
        root_path: Root path to scope the query to
        fs_uuid: Stable filesystem identity. When given, the devices row and files
            table are resolved by fs_uuid, never by the reusable kernel device_id.
        table_name: Explicit files table already resolved by the caller.
        include_deleted: Also return 'deleted' rows (tagged via 'status') so a scan
            can reactivate files that are present again without rehashing them.

    Returns:
        dict: {path: {size, mtime, quick_hash, sha1, sha256, status}} for files under root_path

    Edge cases:
        - Mount point not found -> return empty dict
        - No files found -> return empty dict
        - Root path not under mount point -> return empty dict
    """
    # Get mount point for the device (prefer canonical mount when available)
    columns = {row[1] for row in cursor.execute("PRAGMA table_info(devices)").fetchall()}
    mount_select = "mount_point, preferred_mount_point" if "preferred_mount_point" in columns else "mount_point, NULL"
    row = None
    if fs_uuid and "fs_uuid" in columns:
        row = cursor.execute(
            f"SELECT {mount_select} FROM devices WHERE fs_uuid = ?", (str(fs_uuid),)
        ).fetchone()
    if row is None and not fs_uuid:
        row = cursor.execute(
            f"SELECT {mount_select} FROM devices WHERE device_id = ?", (device_id,)
        ).fetchone()

    if not row:
        return {}

    mount_point = Path(row[0])
    preferred_mount_point = Path(row[1]) if row[1] else mount_point
    effective_mount_point = preferred_mount_point if root_path.is_relative_to(preferred_mount_point) else mount_point

    # Calculate relative root from mount point
    try:
        rel_root = root_path.relative_to(effective_mount_point)
    except ValueError:
        # root_path is not under mount_point
        return {}

    rel_root_str = str(rel_root)
    if not table_name:
        if fs_uuid:
            table_name = get_files_table_name(cursor, fs_uuid=fs_uuid, device_id=device_id)
        else:
            table_name = get_files_table_name(cursor, device_id=device_id)
    if not table_name:
        return {}

    status_clause = "status IN ('active', 'deleted')" if include_deleted else "status = 'active'"
    # Special case: if rel_root is ".", get all files (root == mount point)
    if rel_root_str == ".":
        cursor.execute(f"""
            SELECT path, size, mtime, quick_hash, sha1, sha256, status
            FROM {table_name}
            WHERE {status_clause}
        """)
    else:
        # Exact match plus a literal prefix match. LIKE is not used because '_'
        # and '%' are wildcards and real paths contain them (e.g.
        # "_michaels_data_"), which would pull rows from sibling directories into
        # this root's scope and expose them to the deletion pass.
        prefix = f"{rel_root_str}/"
        cursor.execute(f"""
            SELECT path, size, mtime, quick_hash, sha1, sha256, status
            FROM {table_name}
            WHERE {status_clause} AND (path = ? OR substr(path, 1, ?) = ?)
        """, (rel_root_str, len(prefix), prefix))

    # Build dict: {path: {size, mtime, quick_hash, sha1, sha256, status}}
    existing = {}
    for row in cursor.fetchall():
        existing[row[0]] = {
            'size': row[1],
            'mtime': row[2],
            'quick_hash': row[3],
            'sha1': row[4],
            'sha256': row[5],
            'status': row[6],
        }

    return existing


def compute_quick_hash(file_path, sample_size=1024*1024):
    """
    Compute SHA1 of first N bytes for fast scanning.

    Args:
        file_path: Path to file
        sample_size: Bytes to read (default 1MB)

    Returns:
        SHA1 hex digest of sample
    """
    h = hashlib.sha1()
    with open(file_path, "rb") as f:
        data = f.read(sample_size)
        h.update(data)
    return h.hexdigest()


def compute_sha1(file_path):
    """Compute full SHA1 hash of entire file."""
    h = hashlib.sha1()
    with open(file_path, "rb") as f:
        while chunk := f.read(8192):
            h.update(chunk)
    return h.hexdigest()


def compute_sha256(file_path):
    """Compute full SHA256 hash of entire file."""
    h = hashlib.sha256()
    with open(file_path, "rb") as f:
        while chunk := f.read(8192):
            h.update(chunk)
    return h.hexdigest()


def compute_full_hashes(
    file_path,
    *,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
    progress_step_bytes: int = 16 * 1024 * 1024,
):
    """Compute full SHA1 + SHA256 hashes in a single pass."""
    h1 = hashlib.sha1()
    h256 = hashlib.sha256()
    total_bytes = 0
    bytes_done = 0
    next_emit = max(1, int(progress_step_bytes))
    if progress_cb is not None:
        try:
            total_bytes = max(0, int(os.path.getsize(file_path)))
        except OSError:
            total_bytes = 0
    with open(file_path, "rb") as f:
        while chunk := f.read(8192):
            h1.update(chunk)
            h256.update(chunk)
            if progress_cb is not None:
                bytes_done += len(chunk)
                if bytes_done >= next_emit or (total_bytes and bytes_done >= total_bytes):
                    try:
                        progress_cb(bytes_done, total_bytes, str(file_path))
                    except Exception:
                        pass
                    next_emit = bytes_done + max(1, int(progress_step_bytes))
    if progress_cb is not None:
        try:
            progress_cb(bytes_done, total_bytes, str(file_path))
        except Exception:
            pass
    return h1.hexdigest(), h256.hexdigest()


def _format_bytes_short(num_bytes: int) -> str:
    """Human-readable byte formatter for progress output."""
    size = float(max(0, int(num_bytes or 0)))
    units = ("B", "KB", "MB", "GB", "TB", "PB")
    idx = 0
    while size >= 1024.0 and idx < len(units) - 1:
        size /= 1024.0
        idx += 1
    if idx == 0:
        return f"{int(size)}{units[idx]}"
    return f"{size:.1f}{units[idx]}"


def _format_eta_short(seconds: float | None) -> str:
    """Compact ETA formatter."""
    if seconds is None:
        return "?"
    total = max(0, int(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}h{m:02d}m"
    if m > 0:
        return f"{m}m{s:02d}s"
    return f"{s}s"


def _resolve_collision_table(cursor: sqlite3.Cursor, device_id: int) -> str:
    """Return the verified files table for a devices-row id (read-only).

    The dupes helpers only read, so they must never create or adopt a table
    (ensure_files_table did both), and a device_id whose registered mount is
    now another filesystem must not be read as this one (issue #12/#16).
    Raises FilesystemIdentityError.
    """
    return resolve_verified_files_table(cursor, device_id=device_id).files_table


def _verified_collision_table(cursor: sqlite3.Cursor, device_id: int) -> Optional[str]:
    try:
        return _resolve_collision_table(cursor, device_id)
    except FilesystemIdentityError as exc:
        print(
            f"⛔ Skipping duplicate lookup for device {device_id}: "
            f"filesystem identity check failed: {exc}"
        )
        return None


def find_quick_hash_collisions(device_id: int, db_path: Path) -> Dict[str, list]:
    """
    Find collision groups where multiple files share the same quick_hash.

    Args:
        device_id: Device ID to query
        db_path: Path to catalog database

    Returns:
        Dict mapping quick_hash to list of file records with that hash.
        Each file record is a dict with keys: path, size, mtime, quick_hash, sha1, sha256

    Example:
        {
            'abc123...': [
                {'path': 'file1.dat', 'size': 1048576, 'quick_hash': 'abc123...', 'sha1': None, 'sha256': None},
                {'path': 'file2.dat', 'size': 1048576, 'quick_hash': 'abc123...', 'sha1': None, 'sha256': None}
            ]
        }
    """
    conn = connect_db(db_path)
    cursor = conn.cursor()
    table_name = _verified_collision_table(cursor, device_id)
    if table_name is None:
        conn.close()
        return {}

    # Pull all collision rows in one query (avoid one query per quick_hash).
    rows = _run_with_db_lock_retry(
        lambda: cursor.execute(f"""
            SELECT path, size, mtime, quick_hash, sha1, sha256
            FROM {table_name}
            WHERE status = 'active'
              AND quick_hash IS NOT NULL
              AND quick_hash IN (
                  SELECT quick_hash
                  FROM {table_name}
                  WHERE status = 'active'
                    AND quick_hash IS NOT NULL
                  GROUP BY quick_hash
                  HAVING COUNT(*) > 1
              )
            ORDER BY quick_hash, path
        """).fetchall(),
        quiet=True,
        label=f"{table_name}:find-collisions",
    )

    collisions = {}
    for row in rows:
        quick_hash = row[3]
        files = collisions.setdefault(quick_hash, [])
        files.append({
            'path': row[0],
            'size': row[1],
            'mtime': row[2],
            'quick_hash': row[3],
            'sha1': row[4],
            'sha256': row[5]
        })

    conn.close()
    return collisions


def count_quick_hash_collision_groups(device_id: int, db_path: Path) -> int:
    """Count quick-hash collision groups for a device."""
    conn = connect_db(db_path)
    cursor = conn.cursor()
    table_name = _verified_collision_table(cursor, device_id)
    if table_name is None:
        conn.close()
        return 0

    row = _run_with_db_lock_retry(
        lambda: cursor.execute(f"""
            SELECT COUNT(*) FROM (
                SELECT quick_hash
                FROM {table_name}
                WHERE status = 'active'
                  AND quick_hash IS NOT NULL
                GROUP BY quick_hash
                HAVING COUNT(*) > 1
            )
        """).fetchone(),
        quiet=True,
        label=f"{table_name}:count-collision-groups",
    )

    conn.close()
    return int(row[0] if row else 0)


def count_quick_hash_distinct_inode_collision_groups(device_id: int, db_path: Path) -> int:
    """Count quick-hash collision groups with 2+ distinct inode/path keys."""
    conn = connect_db(db_path)
    cursor = conn.cursor()
    table_name = _verified_collision_table(cursor, device_id)
    if table_name is None:
        conn.close()
        return 0

    row = _run_with_db_lock_retry(
        lambda: cursor.execute(f"""
            SELECT COUNT(*) FROM (
                SELECT quick_hash
                FROM {table_name}
                WHERE status = 'active'
                  AND quick_hash IS NOT NULL
                GROUP BY quick_hash
                HAVING COUNT(DISTINCT COALESCE(inode, path)) > 1
            )
        """).fetchone(),
        quiet=True,
        label=f"{table_name}:count-distinct-inode-collision-groups",
    )

    conn.close()
    return int(row[0] if row else 0)


def count_quick_hash_pending_upgrade_groups(device_id: int, db_path: Path) -> int:
    """Count collision groups that still need full-hash upgrade."""
    conn = connect_db(db_path)
    cursor = conn.cursor()
    table_name = _verified_collision_table(cursor, device_id)
    if table_name is None:
        conn.close()
        return 0

    row = _run_with_db_lock_retry(
        lambda: cursor.execute(f"""
            SELECT COUNT(*) FROM (
                SELECT quick_hash
                FROM {table_name}
                WHERE status = 'active'
                  AND quick_hash IS NOT NULL
                GROUP BY quick_hash
                HAVING COUNT(DISTINCT COALESCE(inode, path)) > 1
                   AND SUM(CASE WHEN (sha1 IS NULL OR sha256 IS NULL) THEN 1 ELSE 0 END) > 0
            )
        """).fetchone(),
        quiet=True,
        label=f"{table_name}:count-pending-upgrade-groups",
    )

    conn.close()
    return int(row[0] if row else 0)


def upgrade_collision_group(quick_hash: str, device_id: int, db_path: Path, mount_point: Path) -> list:
    """
    Upgrade all files in a collision group to full SHA256 hash.

    Args:
        quick_hash: The quick_hash value shared by the collision group
        device_id: Device ID
        db_path: Path to catalog database
        mount_point: Mount point for the filesystem (to resolve absolute paths)

    Returns:
        List of updated file records with full SHA256 computed

    Side effects:
        Updates database records with computed full SHA256 values
        Uses inode-aware optimization to avoid re-hashing hardlinks
    """
    conn = connect_db(db_path)
    cursor = conn.cursor()
    # Hashes are written back, so the table must be this device's verified
    # catalog and mount_point must be that same live filesystem (issue #16).
    try:
        from hashall import fs_utils

        verified = resolve_verified_files_table(cursor, device_id=device_id)
        live_uuid = fs_utils.get_filesystem_uuid(str(mount_point))
        if live_uuid != verified.fs_uuid:
            raise FilesystemIdentityError(
                f"{mount_point} is live filesystem {live_uuid}, not {verified.fs_uuid}."
            )
    except FilesystemIdentityError as exc:
        conn.close()
        print(
            f"⛔ Skipping collision group {quick_hash[:8]} for device {device_id}: "
            f"filesystem identity check failed: {exc}"
        )
        return []
    table_name = verified.files_table

    # Get all files with this quick_hash (include inode for deduplication)
    rows = _run_with_db_lock_retry(
        lambda: cursor.execute(f"""
            SELECT path, size, mtime, quick_hash, sha1, sha256, inode
            FROM {table_name}
            WHERE quick_hash = ? AND status = 'active'
        """, (quick_hash,)).fetchall(),
        quiet=False,
        label=f"{table_name}:load-collision-group {quick_hash[:8]}",
    )

    files = []
    for row in rows:
        file_record = {
            'path': row[0],
            'size': row[1],
            'mtime': row[2],
            'quick_hash': row[3],
            'sha1': row[4],
            'sha256': row[5],
            'inode': row[6]
        }
        files.append(file_record)

    # Group files by (inode, size) to avoid re-hashing hardlinks
    inode_groups = {}  # {(inode, size): [file_record, ...]}
    files_without_inode = []

    for file_record in files:
        inode = file_record['inode']
        size = file_record['size']

        # Only group files that need hashing
        if file_record['sha1'] is None or file_record['sha256'] is None:
            if inode is not None and inode != 0:
                key = (inode, size)
                inode_groups.setdefault(key, []).append(file_record)
            else:
                files_without_inode.append(file_record)

    # Hash once per inode group
    updated_files = []
    for (inode, size), group_files in inode_groups.items():
        # Pick first file as representative
        repr_file = group_files[0]
        abs_path = mount_point / repr_file['path']

        try:
            full_sha1, full_sha256 = compute_full_hashes(abs_path)

            # Update ALL files in this inode group
            _run_with_db_lock_retry(
                lambda: cursor.execute(f"""
                    UPDATE {table_name}
                    SET sha1 = ?, sha256 = ?, last_modified_at = datetime('now')
                    WHERE inode = ? AND size = ? AND status = 'active'
                """, (full_sha1, full_sha256, inode, size)),
                quiet=False,
                label=f"{table_name}:update-inode-group {quick_hash[:8]}",
            )

            # Update all file records in memory
            for file_record in group_files:
                file_record['sha1'] = full_sha1
                file_record['sha256'] = full_sha256
                updated_files.append(file_record)
        except Exception as e:
            print(f"⚠️  Could not upgrade {abs_path}: {e}")

    # Handle files without inodes individually
    for file_record in files_without_inode:
        abs_path = mount_point / file_record['path']
        try:
            full_sha1, full_sha256 = compute_full_hashes(abs_path)

            # Update by path
            _run_with_db_lock_retry(
                lambda: cursor.execute(f"""
                    UPDATE {table_name}
                    SET sha1 = ?, sha256 = ?, last_modified_at = datetime('now')
                    WHERE path = ?
                """, (full_sha1, full_sha256, file_record['path'])),
                quiet=False,
                label=f"{table_name}:update-path {quick_hash[:8]}",
            )

            file_record['sha1'] = full_sha1
            file_record['sha256'] = full_sha256
            updated_files.append(file_record)
        except Exception as e:
            print(f"⚠️  Could not upgrade {abs_path}: {e}")

    _run_with_db_lock_retry(
        lambda: conn.commit(),
        quiet=False,
        label=f"{table_name}:commit-upgrade-collision-group",
    )
    conn.close()

    return files  # Return all files (updated and already had full hashes)


def find_duplicates(device_id: int, db_path: Path, auto_upgrade: bool = True) -> Dict[str, list]:
    """
    Find duplicate files, optionally auto-upgrading collision groups to full hash.

    Args:
        device_id: Device ID to query
        db_path: Path to catalog database
        auto_upgrade: If True, automatically compute full SHA256 for collision groups

    Returns:
        Dict mapping full SHA256 to list of duplicate files.
        Only includes groups with 2+ files sharing the same full SHA256.

    Example:
        {
            'def456...': [
                {'path': 'file1.dat', 'size': 10485760, 'sha256': 'def456...'},
                {'path': 'file2.dat', 'size': 10485760, 'sha256': 'def456...'}
            ]
        }

    Algorithm:
        1. Find collision groups (files with same quick_hash)
        2. If auto_upgrade: compute full SHA256 for each collision group
        3. Group files by full SHA256
        4. Return only groups with 2+ files (true duplicates)
    """
    from collections import defaultdict

    # Fail closed before any lookup: an unverifiable device must not read as
    # "no duplicates". Raises FilesystemIdentityError.
    conn = connect_db(db_path)
    try:
        _resolve_collision_table(conn.cursor(), device_id)
    finally:
        conn.close()

    if auto_upgrade:
        collision_count = count_quick_hash_collision_groups(device_id, db_path)
        if collision_count == 0:
            return {}  # No collisions, no duplicates
        distinct_inode_count = count_quick_hash_distinct_inode_collision_groups(device_id, db_path)
        pending_upgrade_count = count_quick_hash_pending_upgrade_groups(device_id, db_path)
        print(
            f"🔍 Found {collision_count} collision groups "
            f"(cross-inode={distinct_inode_count}, pending-upgrade={pending_upgrade_count})"
        )
        if pending_upgrade_count > 0:
            print("⚡ Upgrading pending collision groups to full SHA256...")
            upgraded = upgrade_quick_hash_collisions(device_id, db_path, quiet=False)
            print(f"⚡ Collision upgrade complete: upgraded_groups={upgraded}")
        else:
            print("⚡ No pending collision groups require SHA256 upgrade.")
        collisions = find_quick_hash_collisions(device_id, db_path)
    else:
        collisions = find_quick_hash_collisions(device_id, db_path)
        if not collisions:
            return {}  # No collisions, no duplicates
        print(f"🔍 Found {len(collisions)} collision groups")

    # Group by full SHA256
    by_sha256 = defaultdict(list)
    for quick_hash, files in collisions.items():
        for file_record in files:
            if file_record['sha256'] is not None:
                by_sha256[file_record['sha256']].append(file_record)

    # Only return groups with 2+ files (true duplicates)
    duplicates = {}
    true_dupe_count = 0
    false_collision_count = 0

    for sha256, files in by_sha256.items():
        if len(files) >= 2:
            duplicates[sha256] = files
            true_dupe_count += 1
        elif len(files) == 1:
            false_collision_count += 1

    if true_dupe_count > 0:
        print(f"✅ True duplicates: {true_dupe_count} groups")
    if false_collision_count > 0:
        print(f"⚠️  False collisions: {false_collision_count} groups (same quick_hash, different sha256)")

    return duplicates


def upgrade_quick_hash_collisions(device_id: int, db_path: Path, quiet: bool = False) -> int:
    """
    Upgrade SHA256 for quick-hash collision groups (inode-aware).

    Only hashes files in groups where quick_hash collides and distinct inodes exist.
    Returns number of inode groups upgraded.
    """
    conn = connect_db(db_path)
    cursor = conn.cursor()
    try:
        # device_id may name another filesystem after st_dev reuse (issue #12);
        # only hash and write once the registered mount is that row's live fs.
        verified = _run_with_db_lock_retry(
            lambda: resolve_verified_files_table(cursor, device_id=device_id),
            quiet=quiet,
            label=f"device {device_id}:verify-identity",
        )
    except FilesystemIdentityError as exc:
        conn.close()
        print(
            f"⛔ Skipping collision upgrade for device {device_id}: "
            f"filesystem identity check failed: {exc}"
        )
        return 0
    table_name = verified.files_table

    preferred_mount = Path(verified.preferred_mount_point) if verified.preferred_mount_point else None
    mount_point = Path(verified.mount_point) if verified.mount_point else None
    base_mounts = [p for p in (preferred_mount, mount_point) if p is not None]

    quick_hashes_rows = _run_with_db_lock_retry(
        lambda: cursor.execute(f"""
            SELECT quick_hash
            FROM {table_name}
            WHERE status = 'active'
              AND quick_hash IS NOT NULL
            GROUP BY quick_hash
            HAVING COUNT(DISTINCT COALESCE(inode, path)) > 1
               AND SUM(CASE WHEN (sha1 IS NULL OR sha256 IS NULL) THEN 1 ELSE 0 END) > 0
        """).fetchall(),
        quiet=quiet,
        label=f"{table_name}:list-pending-collision-groups",
    )
    quick_hashes = [row[0] for row in quick_hashes_rows]

    if not quick_hashes:
        conn.close()
        return 0

    progress = None
    if not quiet:
        progress = tqdm(
            total=len(quick_hashes),
            desc="⚡ Upgrading collisions",
            unit=" groups",
            dynamic_ncols=True,
            mininterval=0.5,
        )

    total_groups = len(quick_hashes)
    row = _run_with_db_lock_retry(
        lambda: cursor.execute(f"""
            WITH collision_hashes AS (
                SELECT quick_hash
                FROM {table_name}
                WHERE status = 'active'
                  AND quick_hash IS NOT NULL
                GROUP BY quick_hash
                HAVING COUNT(DISTINCT COALESCE(inode, path)) > 1
            ),
            pending AS (
                SELECT quick_hash,
                       COALESCE(CAST(inode AS TEXT), path) AS inode_key,
                       MAX(size) AS size
                FROM {table_name}
                WHERE status = 'active'
                  AND quick_hash IN (SELECT quick_hash FROM collision_hashes)
                  AND (sha1 IS NULL OR sha256 IS NULL)
                GROUP BY quick_hash, inode_key
            )
            SELECT COALESCE(SUM(size), 0) FROM pending
        """).fetchone(),
        quiet=quiet,
        label=f"{table_name}:sum-pending-bytes",
    )
    total_pending_bytes = int(row[0] if row and row[0] is not None else 0)
    commit_every_groups = max(1, _parse_int_env("HASHALL_COLLISION_COMMIT_GROUPS", 10))

    start_ts = time.monotonic()
    last_heartbeat_ts = start_ts
    heartbeat_interval_s = 20.0
    processed_groups = 0
    hashed_bytes = 0
    last_path = ""
    upgraded_since_commit = 0
    has_uncommitted_writes = False

    def _log_line(msg: str) -> None:
        if quiet:
            return
        if progress is not None:
            tqdm.write(msg)
        else:
            print(msg)

    def _emit_heartbeat(current_group_bytes_done: int = 0, force: bool = False) -> None:
        nonlocal last_heartbeat_ts
        if quiet:
            return
        now = time.monotonic()
        if not force and (now - last_heartbeat_ts) < heartbeat_interval_s:
            return
        elapsed = max(0.001, now - start_ts)
        done_groups = min(total_groups, processed_groups)
        groups_rate = done_groups / elapsed
        eta_groups = ((total_groups - done_groups) / groups_rate) if groups_rate > 0 else None

        done_bytes = max(0, hashed_bytes + current_group_bytes_done)
        done_bytes = min(done_bytes, total_pending_bytes) if total_pending_bytes > 0 else done_bytes
        eta_bytes = None
        if total_pending_bytes > 0 and done_bytes > 0:
            bytes_rate = done_bytes / elapsed
            remaining_bytes = max(0, total_pending_bytes - done_bytes)
            eta_bytes = (remaining_bytes / bytes_rate) if bytes_rate > 0 else None

        eta = eta_bytes if eta_bytes is not None else eta_groups
        _log_line(
            "  [heartbeat] "
            f"groups={done_groups}/{total_groups} "
            f"upgraded={upgraded_groups} "
            f"hashed={_format_bytes_short(done_bytes)}"
            + (
                f"/{_format_bytes_short(total_pending_bytes)} "
                if total_pending_bytes > 0 else " "
            )
            + f"elapsed={int(elapsed)}s eta={_format_eta_short(eta)} "
            + (f"last={last_path}" if last_path else "")
        )
        last_heartbeat_ts = now

    upgraded_groups = 0
    for quick_hash in quick_hashes:
        rows = _run_with_db_lock_retry(
            lambda qh=quick_hash: cursor.execute(f"""
                SELECT path, inode, size, sha1, sha256
                FROM {table_name}
                WHERE quick_hash = ? AND status = 'active'
            """, (qh,)).fetchall(),
            quiet=quiet,
            label=f"{table_name}:load-group {quick_hash[:8]}",
        )

        pending = []
        seen = set()
        for row in rows:
            path, inode, size, sha1, sha256 = row[0], row[1], row[2], row[3], row[4]
            if sha1 is not None and sha256 is not None:
                continue
            key = (inode, ) if inode is not None else ("path", path)
            if key in seen:
                continue
            seen.add(key)
            pending.append((path, inode, int(size or 0)))

        if not pending:
            processed_groups += 1
            _emit_heartbeat()
            if progress is not None:
                progress.update(1)
            continue

        if not quiet:
            preview_path = str(pending[0][0])
            _log_line(
                f"  [group] {processed_groups + 1}/{total_groups} "
                f"pending_files={len(pending)} first={preview_path}"
            )
            _emit_heartbeat(force=True)

        group_hashed = False
        for path, inode, file_size in pending:
            abs_path = None
            if path.startswith("/"):
                abs_path = Path(path)
            else:
                for base in base_mounts:
                    candidate = base / path
                    if candidate.exists():
                        abs_path = candidate
                        break
                if abs_path is None and base_mounts:
                    abs_path = base_mounts[0] / path

            last_path = str(abs_path)
            try:
                def _chunk_progress(done_bytes: int, _total_bytes: int, _abs_path: str) -> None:
                    _emit_heartbeat(current_group_bytes_done=min(int(done_bytes or 0), max(0, file_size)))

                sha1, sha256 = compute_full_hashes(
                    str(abs_path),
                    progress_cb=_chunk_progress,
                    progress_step_bytes=16 * 1024 * 1024,
                )
            except Exception as e:
                _log_line(f"⚠️  Could not upgrade {abs_path}: {e}")
                continue

            if inode is None:
                _run_with_db_lock_retry(
                    lambda p=path, s1=sha1, s256=sha256: cursor.execute(f"""
                        UPDATE {table_name}
                        SET sha1 = ?, sha256 = ?, last_modified_at = datetime('now')
                        WHERE path = ? AND status = 'active'
                    """, (s1, s256, p)),
                    quiet=quiet,
                    label=f"{table_name}:update-path {quick_hash[:8]}",
                )
            else:
                _run_with_db_lock_retry(
                    lambda ino=inode, s1=sha1, s256=sha256: cursor.execute(f"""
                        UPDATE {table_name}
                        SET sha1 = ?, sha256 = ?, last_modified_at = datetime('now')
                        WHERE inode = ? AND status = 'active'
                    """, (s1, s256, ino)),
                    quiet=quiet,
                    label=f"{table_name}:update-inode {quick_hash[:8]}",
                )
            group_hashed = True
            hashed_bytes += max(0, file_size)
            has_uncommitted_writes = True
        if group_hashed:
            upgraded_groups += 1
            upgraded_since_commit += 1
        processed_groups += 1
        if has_uncommitted_writes and upgraded_since_commit >= commit_every_groups:
            _run_with_db_lock_retry(
                lambda: conn.commit(),
                quiet=quiet,
                label=f"{table_name}:checkpoint-commit",
            )
            has_uncommitted_writes = False
            upgraded_since_commit = 0
            if not quiet:
                _log_line(
                    f"  [checkpoint] committed upgraded={upgraded_groups} "
                    f"processed={processed_groups}/{total_groups}"
                )
        _emit_heartbeat()
        if progress is not None:
            if group_hashed:
                progress.set_postfix(upgraded=upgraded_groups)
            progress.update(1)

    if has_uncommitted_writes:
        _run_with_db_lock_retry(
            lambda: conn.commit(),
            quiet=quiet,
            label=f"{table_name}:commit-upgrades",
        )
    _emit_heartbeat(force=True)
    if progress is not None:
        progress.close()
    conn.close()
    return upgraded_groups


def _hash_file_worker(
    work_item: dict,
    mount_point: Path,
    alias_mounts: tuple[Path, ...],
    existing_files: Dict[str, dict],
    hash_mode: str = 'fast',
    drift_policy: str = 'metadata',
    expected_device_id: Optional[int] = None,
    hash_progress_cb: Optional[Callable[..., None]] = None,
):
    """
    Hash a file or inode group for incremental scanning.

    Args:
        work_item: Dict containing:
            - representative_path: Path to hash (first path in inode group)
            - all_paths: List of all paths in this inode group
            - inode: Inode number (or None)
            - size: File size
            - stat: Pre-computed stat result
            - is_hardlink_group: Boolean
        mount_point: Mount point for the filesystem (to compute relative path)
        alias_mounts: Alternate mount points for same filesystem (fallback for relpath)
        existing_files: Dict of {rel_path: {size, mtime, quick_hash, sha1, sha256}} from database
        hash_mode: 'fast' (quick_hash only), 'full' (both), or 'upgrade' (add full hashes to existing quick_hash)
        expected_device_id: Expected device ID (for validation)

    Returns:
        List of tuples: [(rel_path, size, mtime, quick_hash, sha1, sha256, inode, device_id, is_new, is_updated, hash_source), ...]
        or [("__SKIP_DEVICE__", file_path, device_id)] if file is on a different device
        or None on error
    """
    try:
        representative_path = work_item['representative_path']
        all_paths = work_item['all_paths']
        inode = work_item['inode']
        stat = work_item['stat']
        is_hardlink_group = work_item['is_hardlink_group']

        # Validate device
        if expected_device_id is not None and stat.st_dev != expected_device_id:
            return [("__SKIP_DEVICE__", str(representative_path), stat.st_dev)]

        # Get representative file's catalog entry
        rel_path_repr = _relative_to_any_mount(representative_path, mount_point, alias_mounts)
        existing_repr = existing_files.get(rel_path_repr)

        # Determine if we need to hash the representative file
        metadata_same = _same_metadata(existing_repr, stat.st_size, stat.st_mtime)
        hash_strategy = _representative_hash_strategy(
            hash_mode=hash_mode,
            drift_policy=drift_policy,
            existing_repr=existing_repr,
            stat_size=stat.st_size,
            stat_mtime=stat.st_mtime,
        )
        need_hash = hash_strategy is not None
        quick_hash = None
        sha1 = None
        sha256 = None

        if metadata_same:
            # Representative file unchanged - reuse existing hashes
            quick_hash = existing_repr.get('quick_hash')
            sha1 = existing_repr.get('sha1')
            sha256 = existing_repr.get('sha256')

        # Hash the representative file if needed
        if need_hash:
            quick_hash = compute_quick_hash(representative_path)
            quick_mismatch = bool(
                metadata_same
                and existing_repr is not None
                and existing_repr.get("quick_hash") is not None
                and existing_repr.get("quick_hash") != quick_hash
            )
            should_full_hash = bool(
                hash_strategy == "full"
                or quick_mismatch
            )
            if should_full_hash:
                if hash_progress_cb is not None:
                    try:
                        hash_progress_cb(
                            event="group_start",
                            path=str(representative_path),
                            file_bytes_total=int(stat.st_size),
                        )
                    except Exception:
                        pass

                progress_cb = None
                if hash_progress_cb is not None:
                    def _emit_chunk(done_bytes: int, total_bytes: int, abs_path: str) -> None:
                        try:
                            hash_progress_cb(
                                event="chunk",
                                path=abs_path,
                                file_bytes_done=int(done_bytes),
                                file_bytes_total=int(total_bytes),
                            )
                        except Exception:
                            pass
                    progress_cb = _emit_chunk

                sha1, sha256 = compute_full_hashes(representative_path, progress_cb=progress_cb)
                if hash_progress_cb is not None:
                    try:
                        hash_progress_cb(
                            event="group_done",
                            path=str(representative_path),
                            file_bytes_total=int(stat.st_size),
                        )
                    except Exception:
                        pass

        # Build results for ALL paths in this inode group
        results = []
        for path in all_paths:
            rel_path = _relative_to_any_mount(path, mount_point, alias_mounts)
            existing_file = existing_files.get(rel_path)
            is_new = existing_file is None
            same_existing = (
                existing_file is not None
                and existing_file.get("size") == stat.st_size
                and abs(float(existing_file.get("mtime") or 0.0) - stat.st_mtime) < 0.001
                and existing_file.get("quick_hash") == quick_hash
                and existing_file.get("sha1") == sha1
                and existing_file.get("sha256") == sha256
            )
            # A previously tombstoned row that is present again must be written
            # through the update path (which reactivates it), even when its
            # metadata and hashes are unchanged and were reused without rehash.
            reactivated = (
                existing_file is not None
                and existing_file.get("status", "active") != "active"
            )
            is_updated = not is_new and (not same_existing or reactivated)

            # Determine hash_source
            hash_source = None
            if sha256 is not None:  # Only track for full hashes
                if path == representative_path:
                    hash_source = 'calculated'
                elif is_hardlink_group:
                    hash_source = f'inode:{inode}'

            results.append((
                rel_path, stat.st_size, stat.st_mtime,
                quick_hash, sha1, sha256,
                stat.st_ino, stat.st_dev,
                is_new, is_updated,
                hash_source
            ))

        return results
    except Exception as e:
        print(f"⚠️ Could not process work item: {e}")
        return None

def _write_batch(cursor, table_name: str, root_canonical: Path, rows: list[tuple], stats: ScanStats,
                 existing_files: Optional[Dict[str, dict]] = None):
    """
    Write a batch of file records to the per-device table.

    Args:
        cursor: Database cursor
        table_name: Name of the per-device table (e.g., "files_49")
        root_canonical: Canonical root path for this scan
        rows: List of tuples from _hash_file_worker
        stats: ScanStats object to update
        existing_files: Prior catalog rows (used to account for reactivations
            that reused existing hashes instead of hashing)
    """
    if not rows:
        return

    root_str = str(root_canonical)

    for row in rows:
        rel_path, size, mtime, quick_hash, sha1, sha256, inode, device_id, is_new, is_updated, hash_source = row

        if is_new:
            # Insert new file or re-activate deleted file
            cursor.execute(f"""
                INSERT INTO {table_name}
                (path, size, mtime, quick_hash, sha1, sha256, hash_source, inode, first_seen_at, last_seen_at, last_modified_at, status, discovered_under)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, datetime('now'), datetime('now'), datetime('now'), 'active', ?)
                ON CONFLICT(path) DO UPDATE SET
                    size = excluded.size,
                    mtime = excluded.mtime,
                    quick_hash = excluded.quick_hash,
                    sha1 = excluded.sha1,
                    sha256 = excluded.sha256,
                    hash_source = excluded.hash_source,
                    inode = excluded.inode,
                    last_seen_at = datetime('now'),
                    last_modified_at = datetime('now'),
                    status = 'active',
                    discovered_under = excluded.discovered_under
            """, (rel_path, size, mtime, quick_hash, sha1, sha256, hash_source, inode, root_str))
            stats.files_added += 1
            # Only count bytes_hashed once per inode group (when hash was calculated)
            if hash_source == 'calculated' or hash_source is None:
                stats.bytes_hashed += size
                stats.inode_groups_hashed += 1
            else:
                stats.hardlinks_propagated += 1

        elif is_updated:
            # Update existing file (metadata or hash changed)
            cursor.execute(f"""
                UPDATE {table_name}
                SET size = ?, mtime = ?, quick_hash = ?, sha1 = ?, sha256 = ?, hash_source = ?, inode = ?,
                    last_seen_at = datetime('now'), last_modified_at = datetime('now'), status = 'active'
                WHERE path = ?
            """, (size, mtime, quick_hash, sha1, sha256, hash_source, inode, rel_path))
            prior = existing_files.get(rel_path) if existing_files else None
            if (
                prior is not None
                and prior.get("status", "active") != "active"
                and prior.get("size") == size
                and abs(float(prior.get("mtime") or 0.0) - float(mtime)) < 0.001
                and prior.get("quick_hash") == quick_hash
                and prior.get("sha1") == sha1
                and prior.get("sha256") == sha256
            ):
                # Present again and unchanged: reactivated with reused hashes.
                stats.files_reactivated += 1
                continue
            stats.files_updated += 1
            # Only count bytes_hashed once per inode group (when hash was calculated)
            if hash_source == 'calculated' or hash_source is None:
                stats.bytes_hashed += size
                stats.inode_groups_hashed += 1
            else:
                stats.hardlinks_propagated += 1

        else:
            # Unchanged file - just update last_seen_at
            cursor.execute(f"""
                UPDATE {table_name}
                SET last_seen_at = datetime('now')
                WHERE path = ?
            """, (rel_path,))
            stats.files_unchanged += 1


def _emit(quiet: bool, message: str) -> None:
    if not quiet:
        print(message)


def _relative_to_any_mount(path: str | Path, primary_mount: Path, alias_mounts: tuple[Path, ...]) -> str:
    """Return a relative file path using the first mount point that matches."""
    p = Path(path)
    try:
        return str(p.relative_to(primary_mount))
    except ValueError:
        for alias in alias_mounts:
            try:
                return str(p.relative_to(alias))
            except ValueError:
                continue
    raise ValueError(f"{p!s} is not in the subpath of '{primary_mount}'")


def _should_skip_deletion(*, existing_count: int, discovered_count: int, seen_count: int, worker_errors: int) -> bool:
    """
    Guard against unsafe mass-deletes when scan processing clearly failed.

    A healthy scan with discovered files should normally yield many seen paths.
    If we discover files but process none (or very few with worker errors),
    skip deletion to avoid flipping active catalogs to deleted.
    """
    if existing_count == 0:
        return False
    if discovered_count == 0:
        return False
    if seen_count == 0:
        return True
    if worker_errors <= 0:
        return False
    min_expected_seen = max(10, discovered_count // 10)
    return seen_count < min_expected_seen


def _same_metadata(
    existing_repr: Optional[dict],
    stat_size: int,
    stat_mtime: float,
) -> bool:
    if not existing_repr:
        return False
    return bool(
        existing_repr["size"] == stat_size
        and abs(existing_repr["mtime"] - stat_mtime) < 0.001
    )


def _representative_hash_strategy(
    *,
    hash_mode: str,
    drift_policy: str,
    existing_repr: Optional[dict],
    stat_size: int,
    stat_mtime: float,
) -> Optional[str]:
    """Return required hash strategy for a representative file."""
    if hash_mode not in {"fast", "full", "upgrade"}:
        return "full"
    if drift_policy not in {"metadata", "quick", "full"}:
        return "full"

    metadata_same = _same_metadata(existing_repr, stat_size, stat_mtime)
    if metadata_same:
        quick_hash = existing_repr.get("quick_hash")
        sha1 = existing_repr.get("sha1")
        sha256 = existing_repr.get("sha256")
        if hash_mode == "fast":
            if quick_hash is None:
                return "quick"
        elif hash_mode in {"full", "upgrade"}:
            if sha1 is None or sha256 is None:
                return "full"

        if drift_policy == "quick":
            return "quick"
        if drift_policy == "full":
            return "full"
        return None

    if hash_mode == "fast":
        return "quick"
    return "full"


def _needs_representative_hash(
    *,
    hash_mode: str,
    drift_policy: str,
    existing_repr: Optional[dict],
    stat_size: int,
    stat_mtime: float,
) -> bool:
    """Return True when a representative file requires hash computation."""
    return _representative_hash_strategy(
        hash_mode=hash_mode,
        drift_policy=drift_policy,
        existing_repr=existing_repr,
        stat_size=stat_size,
        stat_mtime=stat_mtime,
    ) is not None


def _progress_kwargs(*, total: int | None, tqdm_position: int | None, quiet: bool, file=None) -> dict:
    kwargs = {
        "desc": "📦 Scanning",
        "leave": not quiet,
        "dynamic_ncols": True,
        "unit": " files",
        "total": total,
        "disable": quiet and tqdm_position is None,
    }
    if tqdm_position is not None:
        kwargs["position"] = tqdm_position
    if file is not None:
        kwargs["file"] = file
    return kwargs



def _canonicalize_root(
    root_path: Path,
    current_mount: Path,
    preferred_mount: Path,
    *,
    allow_remap: bool
) -> Path:
    """Normalize root_path to a preferred mount point when possible."""
    if preferred_mount == current_mount:
        return root_path
    if not allow_remap:
        return root_path
    if root_path.is_relative_to(preferred_mount):
        return root_path
    try:
        rel_root = root_path.relative_to(current_mount)
    except ValueError:
        return root_path
    return preferred_mount / rel_root


def _finalize_aborted_session(db_path: Path, session_state: dict, exc: BaseException) -> None:
    """Record a truthful terminal status for a session whose scan body raised.

    Without this, an interrupt during discovery or a sequential scan left the
    session 'running' forever. No deletion pass runs on this path.
    """
    session_id = session_state.get("scan_session_id")
    conn = session_state.get("conn")
    if session_id is None or session_state.get("finalized") or conn is None:
        return
    status = "interrupted" if isinstance(exc, KeyboardInterrupt) else "failed"
    # Use the scan's own connection: it may hold an open write transaction, so a
    # second connection would block on the lock. Rows already written describe
    # files actually observed (the parallel path commits them the same way).
    try:
        try:
            conn.commit()
        except sqlite3.Error:
            conn.rollback()
        conn.execute(
            """
            UPDATE scan_sessions
            SET status = ?, completed_at = datetime('now')
            WHERE id = ? AND status = 'running'
            """,
            (status, session_id),
        )
        conn.commit()
    except Exception as finalize_exc:
        print(f"⚠️  Could not finalize scan session {session_id}: {finalize_exc}", file=sys.stderr)
    finally:
        try:
            conn.close()
        except Exception:
            pass


def scan_path(db_path: Path, root_path: Path, parallel: bool = False,
              workers: int | None = None, batch_size: int | None = None,
              tqdm_position: int | None = None, quiet: bool = False,
              hash_mode: str = 'fast', show_current_path: bool = False,
              scan_nested_datasets: bool = False,
              drift_policy: str = "metadata",
              hash_progress: str = "auto"):
    """Incrementally scan a directory; see _scan_path_impl for details.

    Guarantees a non-'running' terminal session status when the scan raises.
    """
    session_state: dict = {}
    try:
        return _scan_path_impl(
            db_path=db_path, root_path=root_path, parallel=parallel,
            workers=workers, batch_size=batch_size, tqdm_position=tqdm_position,
            quiet=quiet, hash_mode=hash_mode, show_current_path=show_current_path,
            scan_nested_datasets=scan_nested_datasets, drift_policy=drift_policy,
            hash_progress=hash_progress, _session_state=session_state,
        )
    except BaseException as exc:
        _finalize_aborted_session(Path(db_path), session_state, exc)
        raise


def _scan_path_impl(db_path: Path, root_path: Path, parallel: bool = False,
              workers: int | None = None, batch_size: int | None = None,
              tqdm_position: int | None = None, quiet: bool = False,
              hash_mode: str = 'fast', show_current_path: bool = False,
              scan_nested_datasets: bool = False,
              drift_policy: str = "metadata",
              hash_progress: str = "auto",
              _session_state: Optional[dict] = None):
    """
    Incrementally scan a directory with per-device table tracking.

    Args:
        db_path: Path to the catalog database
        root_path: Root directory to scan
        parallel: Whether to use parallel workers
        workers: Number of parallel workers (default: CPU count)
        batch_size: Number of files to batch before writing (default: 500)
        tqdm_position: Position for progress bar (for nested display)
        quiet: Suppress verbose output (for nested progress bars)
        hash_mode: 'fast' (quick_hash only), 'full' (both hashes), 'upgrade' (add full hashes)
        drift_policy: 'metadata' (trust unchanged size+mtime), 'quick' (rehash quick hash on unchanged),
            or 'full' (rehash full hashes on unchanged)
        scan_nested_datasets: Detect nested mountpoints/datasets and scan them separately
        hash_progress: Hash progress style ('auto', 'minimal', 'full')
    """
    conn = connect_db(db_path)
    init_db_schema(conn)
    cursor = conn.cursor()

    # 1. Resolve canonical path (handle symlinks, bind mounts)
    root_resolved = Path(root_path).resolve()
    root_canonical = canonicalize_path(root_resolved)

    # 2. Get device_id (kernel-level identifier)
    device_id = os.stat(root_canonical).st_dev

    # 3. Get filesystem UUID (persistent identifier)
    fs_uuid = get_filesystem_uuid(str(root_canonical))
    zfs_meta = get_zfs_metadata(str(root_canonical))

    _emit(quiet, f"📍 Scanning: {root_canonical}")
    if root_canonical != root_resolved:
        _emit(quiet, f"   Bind mount source: {root_canonical}")
    _emit(quiet, f"   Device ID: {device_id} | Filesystem UUID: {fs_uuid}")
    if zfs_meta:
        _emit(quiet, f"   ZFS dataset: {zfs_meta.get('dataset_name')}")

    mount_point_str = get_mount_point(str(root_canonical)) or str(root_canonical)
    mount_source = get_mount_source(str(root_canonical)) or ""

    # 4. Register/update device in registry.
    # Fail closed (before any registry write) if the row for this fs_uuid is
    # bound to another filesystem's files table or preferred mount.
    try:
        verify_registered_identity(
            cursor, fs_uuid=fs_uuid, device_id=device_id, current_mount=mount_point_str
        )
        device_info = register_or_update_device(
            cursor, fs_uuid, device_id, mount_point_str
        )
    except FilesystemIdentityError:
        conn.rollback()
        conn.close()
        raise
    conn.commit()

    current_mount = Path(device_info["mount_point"])
    preferred_mount = Path(device_info.get("preferred_mount_point") or device_info["mount_point"])
    canonical_root = _canonicalize_root(
        root_canonical,
        current_mount,
        preferred_mount,
        allow_remap=bool(mount_source)
    )
    if canonical_root != root_canonical:
        _emit(quiet, f"   Canonical root: {canonical_root}")

    # Effective mount point for relative path storage
    effective_mount = preferred_mount if is_under(canonical_root, preferred_mount) else current_mount
    if effective_mount != current_mount:
        _emit(quiet, f"   Preferred mount: {effective_mount}")

    # 5. Ensure per-device files table exists
    table_name = ensure_files_table(cursor, device_id, fs_uuid=fs_uuid)

    # 6. scan_roots is recorded only after a successful, complete scan (step 12)
    # so an interrupted/partial scan never advertises the root as refreshed.

    # 7. Create scan session with new fields
    scan_id = str(uuid.uuid4())
    started_at = time.time()

    cursor.execute("""
        INSERT INTO scan_sessions
        (scan_id, fs_uuid, device_id, root_path, started_at, status, parallel, workers)
        VALUES (?, ?, ?, ?, datetime('now'), 'running', ?, ?)
    """, (scan_id, fs_uuid, device_id, str(canonical_root), parallel, workers))
    scan_session_id = cursor.lastrowid
    conn.commit()
    if _session_state is not None:
        _session_state["scan_session_id"] = scan_session_id
        _session_state["conn"] = conn

    _emit(quiet, f"✅ Scan session: {scan_id}")

    # 8. Load existing files from DB (scoped to root_path), resolved through the
    # stable fs_uuid binding. Tombstoned rows are loaded too so a file present
    # again is reactivated with its existing hashes instead of being rehashed.
    existing_files = load_existing_files(
        cursor, device_id, canonical_root,
        fs_uuid=fs_uuid, table_name=table_name, include_deleted=True,
    )
    existing_active_count = sum(
        1 for meta in existing_files.values() if meta.get("status", "active") == "active"
    )
    existing_deleted_count = len(existing_files) - existing_active_count
    _emit(quiet, f"📊 Existing files in catalog: {existing_active_count}")
    if existing_deleted_count:
        _emit(quiet, f"   Tombstoned rows eligible for hash reuse if present: {existing_deleted_count}")

    # 9. Walk filesystem and collect file metadata (path + stat)
    file_metadata = []  # List of (abs_path, stat_result)
    dir_count = 0
    file_count = 0
    skipped_other_device_count = 0
    skipped_other_device_examples = []
    skipped_example_limit = 5
    nested_roots: list[Path] = []
    nested_seen: Set[str] = set()
    discovery = None
    if not quiet:
        discovery = tqdm(
            total=0,
            desc="📁 Discovering",
            unit=" dirs",
            dynamic_ncols=True,
            mininterval=0.5,
        )

    # Traversal completeness evidence. Absence-based tombstones are authorized
    # only by a complete traversal, so every listing/stat failure is recorded
    # (os.walk's default onerror=None silently drops unreadable directories,
    # which would make their whole subtree look deleted).
    walk_errors: list[str] = []
    discovered_abs: list[str] = []  # every non-symlink path present on disk
    skipped_nonregular_count = 0

    def _walk_onerror(err: OSError) -> None:
        walk_errors.append(f"{getattr(err, 'filename', '?')}: {err.strerror or err}")

    for dirpath, dirnames, filenames in os.walk(root_canonical, onerror=_walk_onerror):
        # Skip symlinked or other-device directories (track nested datasets/mounts)
        filtered_dirs = []
        for d in dirnames:
            child = Path(dirpath) / d
            if child.is_symlink():
                continue
            try:
                child_stat = child.stat()
            except OSError as err:
                walk_errors.append(f"{child}: {err.strerror or err}")
                continue
            if child_stat.st_dev != device_id:
                child_resolved = child.resolve()
                key = str(child_resolved)
                if key not in nested_seen:
                    nested_seen.add(key)
                    nested_roots.append(child_resolved)
                continue
            filtered_dirs.append(d)
        dirnames[:] = filtered_dirs
        dir_count += 1
        if discovery is not None:
            discovery.update(1)
            if dir_count % 50 == 0:
                discovery.set_postfix(files=file_count)
        for filename in filenames:
            file_path = Path(dirpath) / filename
            if file_path.is_symlink():
                continue
            try:
                stat_result = file_path.stat()
            except FileNotFoundError:
                # Vanished between listing and stat: genuinely absent.
                continue
            except OSError as err:
                # Present but not stat-able: never treat it as absent.
                discovered_abs.append(str(file_path))
                walk_errors.append(f"{file_path}: {err.strerror or err}")
                continue
            discovered_abs.append(str(file_path))
            if stat_result.st_dev != device_id:
                # File on different device
                skipped_other_device_count += 1
                if len(skipped_other_device_examples) < skipped_example_limit:
                    skipped_other_device_examples.append(str(file_path))
                continue
            if not _stat_mod.S_ISREG(stat_result.st_mode):
                # Sockets/FIFOs/device nodes carry no catalogable content and
                # opening a FIFO blocks a hash worker (ENXIO seen on ipc-socket).
                skipped_nonregular_count += 1
                continue
            file_metadata.append((str(file_path), stat_result))
            file_count += 1

    if discovery is not None:
        discovery.set_postfix(files=file_count)
        discovery.close()

    # Group files by (inode, size) to deduplicate hardlinks
    inode_groups = {}  # {(inode, size): [(path, stat), ...]}
    files_without_inode = []  # Files where inode is None or 0

    for abs_path, stat_result in file_metadata:
        inode = stat_result.st_ino
        size = stat_result.st_size
        if inode is None or inode == 0:
            files_without_inode.append((abs_path, stat_result))
        else:
            key = (inode, size)
            inode_groups.setdefault(key, []).append((abs_path, stat_result))

    # Build work items (one per inode group)
    work_items = []
    for (inode, size), path_stats in inode_groups.items():
        paths = [ps[0] for ps in path_stats]
        stat_result = path_stats[0][1]  # All hardlinks have same stat
        work_items.append({
            'representative_path': paths[0],
            'all_paths': paths,
            'inode': inode,
            'size': size,
            'stat': stat_result,
            'is_hardlink_group': len(paths) > 1
        })

    # Add files without inodes as individual work items
    for abs_path, stat_result in files_without_inode:
        work_items.append({
            'representative_path': abs_path,
            'all_paths': [abs_path],
            'inode': None,
            'size': stat_result.st_size,
            'stat': stat_result,
            'is_hardlink_group': False
        })

    # Calculate hardlink statistics
    total_hardlink_groups = sum(1 for item in work_items if item['is_hardlink_group'])
    total_hardlinks = sum(len(item['all_paths']) - 1 for item in work_items if item['is_hardlink_group'])

    _emit(quiet, f"📁 Files on filesystem: {file_count:,} in {dir_count:,} dirs")
    if total_hardlink_groups > 0:
        _emit(quiet, f"🔗 Hardlink groups: {total_hardlink_groups:,} (saving {total_hardlinks:,} hash operations)")
    if nested_roots:
        _emit(quiet, f"🧭 Detected nested datasets/mounts: {len(nested_roots)}")
        for nested in nested_roots[:5]:
            nested_meta = get_zfs_metadata(str(nested))
            dataset_name = nested_meta.get("dataset_name") if nested_meta else None
            if dataset_name:
                _emit(quiet, f"   - {nested} (dataset: {dataset_name})")
            else:
                _emit(quiet, f"   - {nested}")
        if len(nested_roots) > 5:
            _emit(quiet, f"   ... and {len(nested_roots) - 5} more")
        if not scan_nested_datasets:
            _emit(quiet, "   Use --scan-nested-datasets to scan them automatically")

    hash_progress_cb = None
    hash_progress_reporter = None
    hash_progress_state = {"done_groups": 0, "done_bytes": 0}
    hash_progress_total_groups = 0
    hash_progress_total_bytes = 0
    hash_mount_point = effective_mount
    hash_alias_mounts = tuple(m for m in (current_mount, preferred_mount) if m != hash_mount_point)

    if hash_mode in {"full", "upgrade"}:
        for work_item in work_items:
            try:
                rel_path_repr = _relative_to_any_mount(
                    work_item["representative_path"],
                    hash_mount_point,
                    hash_alias_mounts,
                )
            except ValueError:
                continue
            existing_repr = existing_files.get(rel_path_repr)
            if not _needs_representative_hash(
                hash_mode=hash_mode,
                drift_policy=drift_policy,
                existing_repr=existing_repr,
                stat_size=int(work_item["size"]),
                stat_mtime=float(work_item["stat"].st_mtime),
            ):
                continue
            hash_progress_total_groups += 1
            hash_progress_total_bytes += max(0, int(work_item["size"]))

        if hash_progress_total_groups > 0:
            hash_progress_reporter = HashProgressReporter(
                label=str(canonical_root),
                mode=hash_progress,
            )
            hash_progress_reporter.start(
                total_groups=hash_progress_total_groups,
                total_bytes=hash_progress_total_bytes,
            )
            hash_progress_lock = threading.Lock()

            def _scan_hash_progress_cb(*, event: str, path: str = "", file_bytes_done: int = 0, file_bytes_total: int = 0):
                with hash_progress_lock:
                    done_groups = int(hash_progress_state["done_groups"])
                    done_bytes = int(hash_progress_state["done_bytes"])
                    if event == "group_done":
                        done_groups += 1
                        done_bytes += max(0, int(file_bytes_total or 0))
                        hash_progress_state["done_groups"] = done_groups
                        hash_progress_state["done_bytes"] = done_bytes
                        batch_done = done_bytes
                        reporter_event = "progress"
                    elif event == "chunk":
                        batch_done = done_bytes + max(0, int(file_bytes_done or 0))
                        reporter_event = "chunk"
                    else:
                        batch_done = done_bytes
                        reporter_event = event

                hash_progress_reporter.update(
                    event=reporter_event,
                    done_groups=done_groups,
                    total_groups=hash_progress_total_groups,
                    path=path,
                    file_bytes_done=max(0, int(file_bytes_done or 0)),
                    file_bytes_total=max(0, int(file_bytes_total or 0)),
                    batch_bytes_done=batch_done,
                    batch_bytes_total=hash_progress_total_bytes,
                )

            hash_progress_cb = _scan_hash_progress_cb

    # 10. Incremental scan logic
    stats = ScanStats()
    seen_paths: Set[str] = set()
    interrupted = False  # Track if scan was interrupted
    scan_failed = False
    worker_path_errors = 0
    worker_path_error_examples: list[str] = []
    worker_path_error_limit = 5

    # Get mount point for relative path calculation
    mount_point = effective_mount
    alias_mounts = tuple(m for m in (current_mount, preferred_mount) if m != mount_point)

    use_two_line = show_current_path and not quiet and tqdm_position is None
    progress = TwoLineProgress(total=file_count, prefix="📦 Scanning", unit="files", enabled=use_two_line)
    progress_position = tqdm_position
    progress_file = None
    commit_threshold = BATCH_SIZE_METADATA_MODE if drift_policy == "metadata" else BATCH_SIZE

    if not parallel:
        # Sequential scanning
        if progress.enabled:
            for work_item in work_items:
                results = _hash_file_worker(
                    work_item,
                    mount_point,
                    alias_mounts,
                    existing_files,
                    hash_mode,
                    drift_policy,
                    expected_device_id=device_id,
                    hash_progress_cb=hash_progress_cb,
                )
                if results is None:
                    worker_path_errors += 1
                    if len(worker_path_error_examples) < worker_path_error_limit:
                        worker_path_error_examples.append(work_item['representative_path'])
                    progress.update(desc=work_item['representative_path'], advance=len(work_item['all_paths']))
                    continue
                if results and results[0][0] == "__SKIP_DEVICE__":
                    stats.files_skipped_other_device += len(results)
                    if len(skipped_other_device_examples) < skipped_example_limit:
                        skipped_other_device_examples.append(results[0][1])
                    progress.update(desc=work_item['representative_path'], advance=len(results))
                    continue

                # Process all results from this work item
                for result in results:
                    seen_paths.add(result[0])

                # Write batch of results
                _write_batch(cursor, table_name, canonical_root, results, stats, existing_files=existing_files)
                stats.files_scanned += len(results)
                progress.update(desc=work_item['representative_path'], advance=len(results))

                # Commit periodically
                if stats.files_scanned % commit_threshold == 0:
                    conn.commit()

            conn.commit()
        else:
            pbar_kwargs = _progress_kwargs(
                total=file_count, tqdm_position=progress_position, quiet=quiet, file=progress_file
            )
            for work_item in tqdm(work_items, **pbar_kwargs):
                results = _hash_file_worker(
                    work_item,
                    mount_point,
                    alias_mounts,
                    existing_files,
                    hash_mode,
                    drift_policy,
                    expected_device_id=device_id,
                    hash_progress_cb=hash_progress_cb,
                )
                if results is None:
                    worker_path_errors += 1
                    if len(worker_path_error_examples) < worker_path_error_limit:
                        worker_path_error_examples.append(work_item['representative_path'])
                    continue
                if results and results[0][0] == "__SKIP_DEVICE__":
                    stats.files_skipped_other_device += len(results)
                    if len(skipped_other_device_examples) < skipped_example_limit:
                        skipped_other_device_examples.append(results[0][1])
                    continue

                # Process all results from this work item
                for result in results:
                    seen_paths.add(result[0])

                # Write batch of results
                _write_batch(cursor, table_name, canonical_root, results, stats, existing_files=existing_files)
                stats.files_scanned += len(results)

                # Commit periodically
                if stats.files_scanned % commit_threshold == 0:
                    conn.commit()

            conn.commit()

    else:
        # Parallel scanning
        workers = max(1, workers or (os.cpu_count() or 1))
        max_inflight = workers * 10
        effective_batch_size = BATCH_SIZE_METADATA_MODE if drift_policy == "metadata" else BATCH_SIZE
        batch_size = batch_size or effective_batch_size
        pending = set()
        batch_rows = []
        work_iter = iter(work_items)
        future_to_item = {}

        try:
            with ThreadPoolExecutor(max_workers=workers) as executor:
                # Prime the queue
                while len(pending) < max_inflight:
                    try:
                        work_item = next(work_iter)
                    except StopIteration:
                        break
                    future = executor.submit(
                        _hash_file_worker,
                        work_item,
                        mount_point,
                        alias_mounts,
                        existing_files,
                        hash_mode,
                        drift_policy,
                        device_id,
                        hash_progress_cb,
                    )
                    pending.add(future)
                    future_to_item[future] = work_item

                if progress.enabled:
                    while pending:
                        try:
                            done, pending = wait(pending, return_when=FIRST_COMPLETED)
                        except KeyboardInterrupt:
                            interrupted = True
                            print("⚠️ Scan interrupted. Canceling pending tasks...")
                            # Cancel all pending futures
                            for fut in pending:
                                fut.cancel()
                            # Collect any completed results quickly
                            done, _ = wait(pending, timeout=0.5, return_when=FIRST_COMPLETED)
                            pending = set()  # Clear pending set

                        for fut in done:
                            from concurrent.futures import CancelledError
                            try:
                                work_item = future_to_item.pop(fut, None)
                                results = fut.result()
                            except CancelledError:
                                if work_item:
                                    progress.update(advance=len(work_item['all_paths']))
                                continue
                            if results is not None and results and results[0][0] == "__SKIP_DEVICE__":
                                stats.files_skipped_other_device += len(results)
                                if len(skipped_other_device_examples) < skipped_example_limit:
                                    skipped_other_device_examples.append(results[0][1])
                                progress.update(desc=work_item['representative_path'] if work_item else "", advance=len(results))
                                continue

                            if results is None:
                                worker_path_errors += 1
                                if work_item and len(worker_path_error_examples) < worker_path_error_limit:
                                    worker_path_error_examples.append(work_item['representative_path'])
                                if work_item:
                                    progress.update(desc=work_item['representative_path'], advance=len(work_item['all_paths']))
                                continue

                            if results is not None:
                                for result in results:
                                    seen_paths.add(result[0])
                                batch_rows.extend(results)
                                stats.files_scanned += len(results)

                                if len(batch_rows) >= batch_size:
                                    _write_batch(cursor, table_name, canonical_root, batch_rows, stats, existing_files=existing_files)
                                    batch_rows.clear()
                                    conn.commit()
                            if work_item:
                                progress.update(desc=work_item['representative_path'], advance=len(results) if results else 0)

                        # Exit immediately if interrupted
                        if interrupted:
                            break

                        while len(pending) < max_inflight:
                            try:
                                work_item = next(work_iter)
                            except StopIteration:
                                break
                            future = executor.submit(
                                _hash_file_worker,
                                work_item,
                                mount_point,
                                alias_mounts,
                                existing_files,
                                hash_mode,
                                drift_policy,
                                device_id,
                                hash_progress_cb,
                            )
                            pending.add(future)
                            future_to_item[future] = work_item
                else:
                    pbar_kwargs = _progress_kwargs(
                        total=file_count, tqdm_position=progress_position, quiet=quiet, file=progress_file
                    )
                    with tqdm(**pbar_kwargs) as pbar:
                        while pending:
                            try:
                                done, pending = wait(pending, return_when=FIRST_COMPLETED)
                            except KeyboardInterrupt:
                                interrupted = True
                                pbar.write("⚠️ Scan interrupted. Canceling pending tasks...")
                                # Cancel all pending futures
                                for fut in pending:
                                    fut.cancel()
                                # Collect any completed results quickly
                                done, _ = wait(pending, timeout=0.5, return_when=FIRST_COMPLETED)
                                pending = set()  # Clear pending set

                            for fut in done:
                                from concurrent.futures import CancelledError
                                try:
                                    work_item = future_to_item.pop(fut, None)
                                    results = fut.result()
                                except CancelledError:
                                    # Ignore cancelled futures
                                    if work_item:
                                        pbar.update(len(work_item['all_paths']))
                                    continue
                                if results is not None and results and results[0][0] == "__SKIP_DEVICE__":
                                    stats.files_skipped_other_device += len(results)
                                    if len(skipped_other_device_examples) < skipped_example_limit:
                                        skipped_other_device_examples.append(results[0][1])
                                    pbar.update(len(results))
                                    continue

                                if results is None:
                                    worker_path_errors += 1
                                    if work_item and len(worker_path_error_examples) < worker_path_error_limit:
                                        worker_path_error_examples.append(work_item['representative_path'])
                                    if work_item:
                                        pbar.update(len(work_item['all_paths']))
                                    continue

                                if results is not None:
                                    for result in results:
                                        seen_paths.add(result[0])
                                    batch_rows.extend(results)
                                    stats.files_scanned += len(results)

                                    if len(batch_rows) >= batch_size:
                                        _write_batch(cursor, table_name, canonical_root, batch_rows, stats, existing_files=existing_files)
                                        batch_rows.clear()
                                        conn.commit()
                                    pbar.update(len(results))

                            # Exit immediately if interrupted
                            if interrupted:
                                break

                            while len(pending) < max_inflight:
                                try:
                                    work_item = next(work_iter)
                                except StopIteration:
                                    break
                                future = executor.submit(
                                    _hash_file_worker,
                                    work_item,
                                    alias_mounts=alias_mounts,
                                    mount_point=mount_point,
                                    existing_files=existing_files,
                                    hash_mode=hash_mode,
                                    drift_policy=drift_policy,
                                    expected_device_id=device_id,
                                    hash_progress_cb=hash_progress_cb,
                                )
                                pending.add(future)
                                future_to_item[future] = work_item

        except KeyboardInterrupt:
            interrupted = True
        finally:
            if interrupted and pending:
                for fut in list(pending):
                    fut.cancel()
            if batch_rows:
                _write_batch(cursor, table_name, canonical_root, batch_rows, stats, existing_files=existing_files)
                batch_rows.clear()
            conn.commit()

    if progress.enabled:
        progress.close()
    if hash_progress_reporter is not None:
        hash_progress_reporter.finish(
            done_groups=int(hash_progress_state["done_groups"]),
            total_groups=hash_progress_total_groups,
            batch_bytes_done=int(hash_progress_state["done_bytes"]),
            batch_bytes_total=hash_progress_total_bytes,
        )

    # 11. SCOPED deletion detection
    # Only mark files as deleted if:
    # - They're under root_canonical
    # - They weren't seen in this scan
    # - Status is currently 'active'

    # Calculate relative root prefix
    try:
        rel_root = canonical_root.relative_to(preferred_mount)
    except ValueError:
        rel_root = Path('.')

    rel_root_str = str(rel_root)

    # Absence-based tombstones are authorized only by a complete traversal of
    # this root on a verified identity. A partial scan (interrupt, listing/stat
    # errors) never infers deletion from "not visited" (issue #12).
    deletion_blockers: list[str] = []
    if interrupted:
        deletion_blockers.append("interrupted")
    if walk_errors:
        deletion_blockers.append(f"traversal_errors={len(walk_errors)}")

    # Paths that exist on disk, whether or not they were processed: a file that
    # was found but failed hashing is not deleted.
    discovered_rel: Set[str] = set(seen_paths)
    for abs_path in discovered_abs:
        try:
            discovered_rel.add(_relative_to_any_mount(abs_path, mount_point, alias_mounts))
        except ValueError:
            continue
    # Rows under a nested dataset/mount boundary were not traversed here (the
    # path is shadowed by another filesystem); leave their status untouched.
    nested_rel_prefixes = []
    for nested in nested_roots:
        try:
            nested_rel_prefixes.append(_relative_to_any_mount(nested, mount_point, alias_mounts) + "/")
        except Exception:
            # Cannot place the boundary: fail closed rather than expose rows
            # under it to the delete pass.
            deletion_blockers.append(f"unresolved_nested_boundary={nested}")

    def _under_nested(rel: str) -> bool:
        return any(rel.startswith(prefix) for prefix in nested_rel_prefixes)

    # Find deleted paths (active before, absent from a complete traversal now)
    deleted_paths = []
    for existing_path, meta in existing_files.items():
        if meta.get("status", "active") != "active":
            continue
        if existing_path in discovered_rel or _under_nested(existing_path):
            continue
        deleted_paths.append(existing_path)

    if worker_path_errors:
        _emit(quiet, f"⚠️  Processing errors: {worker_path_errors:,} files not refreshed (scan marked partial)")
        for example in worker_path_error_examples:
            _emit(quiet, f"   - {example}")
    if walk_errors:
        _emit(quiet, f"⚠️  Traversal errors: {len(walk_errors):,} (catalog liveness preserved)")
        for example in walk_errors[:5]:
            _emit(quiet, f"   - {example}")

    if deleted_paths and deletion_blockers:
        stats.deletion_skipped_reason = ",".join(deletion_blockers)
        _emit(
            quiet,
            (
                f"⏸️  Skipping delete pass ({stats.deletion_skipped_reason}); "
                f"{len(deleted_paths):,} unvisited active rows left unchanged"
            ),
        )
        deleted_paths = []

    if deleted_paths:
        skip_delete = _should_skip_deletion(
            existing_count=existing_active_count,
            discovered_count=file_count,
            seen_count=len(seen_paths),
            worker_errors=worker_path_errors,
        )
        if skip_delete:
            stats.safety_guard_triggered = True
            scan_failed = True
            _emit(
                quiet,
                (
                    "⚠️  Deletion safety guard triggered; skipping delete pass "
                    f"(existing={len(existing_files):,}, discovered={file_count:,}, "
                    f"seen={len(seen_paths):,}, worker_errors={worker_path_errors:,})"
                ),
            )
            for example in worker_path_error_examples:
                _emit(quiet, f"   - worker path error sample: {example}")
        elif worker_path_errors:
            # Partial processing: issue #12 forbids an absence-based delete pass.
            # Checked after the mass-failure guard so that case stays 'failed'.
            stats.deletion_skipped_reason = f"worker_errors={worker_path_errors}"
            _emit(
                quiet,
                (
                    f"⏸️  Skipping delete pass ({stats.deletion_skipped_reason}); "
                    f"{len(deleted_paths):,} absent active rows left unchanged"
                ),
            )
        else:
            _emit(quiet, f"🗑️  Marking {len(deleted_paths)} deleted files...")
            for path in deleted_paths:
                cursor.execute(f"""
                    UPDATE {table_name}
                    SET status = 'deleted', last_seen_at = datetime('now')
                    WHERE path = ? AND status = 'active'
                """, (path,))
            stats.files_deleted = len(deleted_paths)
            conn.commit()

    # 12. Update scan session stats (truthful completion status)
    if scan_failed:
        final_status = "failed"
    elif interrupted:
        final_status = "interrupted"
    elif walk_errors or worker_path_errors:
        # Discovered files that failed processing were not refreshed; the root
        # is not completely refreshed (present-but-failed files are never
        # tombstoned, so only the status/scan_roots claim changes).
        final_status = "partial"
    else:
        final_status = "completed"
    stats.final_status = final_status
    if stats.files_reactivated:
        _emit(quiet, f"♻️  Reactivated {stats.files_reactivated:,} tombstoned files with reused hashes")
    duration = time.time() - started_at
    cursor.execute("""
        UPDATE scan_sessions SET
            completed_at = datetime('now'),
            duration_seconds = ?,
            status = ?,
            files_scanned = ?,
            files_added = ?,
            files_updated = ?,
            files_unchanged = ?,
            files_deleted = ?,
            bytes_hashed = ?
        WHERE id = ?
    """, (
        duration,
        final_status,
        stats.files_scanned,
        stats.files_added,
        stats.files_updated,
        stats.files_unchanged,
        stats.files_deleted,
        stats.bytes_hashed,
        scan_session_id
    ))

    # Track scan root only for a successful, complete scan.
    if final_status == "completed":
        cursor.execute("""
            INSERT INTO scan_roots (fs_uuid, root_path, last_scanned_at, scan_count)
            VALUES (?, ?, datetime('now'), 1)
            ON CONFLICT (fs_uuid, root_path) DO UPDATE SET
                last_scanned_at = datetime('now'),
                scan_count = scan_count + 1
        """, (fs_uuid, str(canonical_root)))
    if _session_state is not None:
        _session_state["finalized"] = True

    # 13. Update device metadata
    cursor.execute(f"""
        UPDATE devices SET
            total_files = (SELECT COUNT(*) FROM {table_name} WHERE status = 'active'),
            total_bytes = (SELECT COALESCE(SUM(size), 0) FROM {table_name} WHERE status = 'active'),
            updated_at = datetime('now')
        WHERE fs_uuid = ?
    """, (fs_uuid,))

    conn.commit()

    # Collect telemetry for continuous optimization
    try:
        from hashall.telemetry import TelemetryCollector, ScanPerformanceMetrics

        # Calculate file size metrics for scanned files
        file_sizes = []
        for work_item in work_items[:min(100, len(work_items))]:  # Sample up to 100 work items
            try:
                file_sizes.append(work_item['size'])
            except (OSError, KeyError):
                continue

        if file_sizes and stats.files_scanned > 0:
            avg_size = statistics.mean(file_sizes)
            median_size = statistics.median(file_sizes)

            # Determine which preset was likely used based on config
            preset_used = None
            if parallel:
                if workers == 2:
                    if avg_size >= 50 * 1024 * 1024:
                        preset_used = "video"
                    elif avg_size >= 5 * 1024 * 1024:
                        preset_used = "audio"
                    else:
                        preset_used = "books"

            metrics = ScanPerformanceMetrics(
                parallel=parallel,
                workers=workers,
                batch_size=batch_size,
                file_count=stats.files_scanned,
                avg_file_size=avg_size,
                median_file_size=median_size,
                total_bytes=stats.bytes_hashed,
                duration_seconds=duration,
                files_per_second=stats.files_scanned / duration if duration > 0 else 0,
                bytes_per_second=stats.bytes_hashed / duration if duration > 0 else 0,
                device_id=device_id,
                scan_timestamp=datetime.now().isoformat(),
                preset_used=preset_used
            )

            collector = TelemetryCollector(db_path)
            collector.record_scan(metrics)
    except Exception as e:
        # Don't fail scan if telemetry fails
        pass

    if not quiet:
        # Calculate efficiency metrics
        efficiency_msg = ""
        if stats.hardlinks_propagated > 0:
            total_potential_hashes = stats.inode_groups_hashed + stats.hardlinks_propagated
            efficiency_pct = (stats.hardlinks_propagated / total_potential_hashes * 100) if total_potential_hashes > 0 else 0
            efficiency_msg = f"   Hardlink optimization: {stats.hardlinks_propagated:,} files copied hash from {stats.inode_groups_hashed:,} inodes ({efficiency_pct:.0f}% I/O reduction)\n"

        print(
            f"""
📦 Scan complete!
   Status: {final_status}{f" (delete pass skipped: {stats.deletion_skipped_reason})" if stats.deletion_skipped_reason else ""}
   Duration: {duration:.1f}s
   Scanned: {stats.files_scanned:,} files
   Added: {stats.files_added:,}
   Updated: {stats.files_updated:,}
   Reactivated: {stats.files_reactivated:,}
   Unchanged: {stats.files_unchanged:,}
   Deleted: {stats.files_deleted:,}
   Hashed: {stats.bytes_hashed / 1024 / 1024:.1f} MB
{efficiency_msg}    """
        )
        if stats.files_skipped_other_device:
            print(f"⚠️  Skipped (other filesystem): {stats.files_skipped_other_device:,} files")
            for example in skipped_other_device_examples:
                meta = get_zfs_metadata(example)
                dataset = meta.get("dataset_name") if meta else None
                if dataset:
                    print(f"   - {example} (dataset: {dataset})")
                else:
                    print(f"   - {example}")

    if scan_nested_datasets and nested_roots:
        _emit(quiet, "🔁 Scanning nested datasets/mounts...")
        for nested in nested_roots:
            _emit(quiet, f"   ➜ {nested}")
            scan_path(
                db_path=db_path,
                root_path=nested,
                parallel=parallel,
                workers=workers,
                batch_size=batch_size,
                tqdm_position=tqdm_position,
                quiet=quiet,
                hash_mode=hash_mode,
                drift_policy=drift_policy,
                show_current_path=show_current_path,
                scan_nested_datasets=scan_nested_datasets,
                hash_progress=hash_progress,
            )

    # Close connection to prevent resource leaks with hierarchical scanning
    conn.close()

    # Phase 3A: Return ScanResult with had_changes flag for gating
    had_changes = (
        stats.files_added + stats.files_updated + stats.files_deleted + stats.files_reactivated
    ) > 0
    return ScanResult(
        root_path=canonical_root,
        device_id=device_id,
        fs_uuid=fs_uuid,
        had_changes=had_changes,
        files_scanned=stats.files_scanned,
        files_added=stats.files_added,
        files_updated=stats.files_updated,
        files_deleted=stats.files_deleted,
        files_unchanged=stats.files_unchanged,
        files_skipped_other_device=stats.files_skipped_other_device,
        bytes_hashed=stats.bytes_hashed,
        inode_groups_hashed=stats.inode_groups_hashed,
        hardlinks_propagated=stats.hardlinks_propagated,
        safety_guard_triggered=stats.safety_guard_triggered,
        files_reactivated=stats.files_reactivated,
        final_status=stats.final_status,
        deletion_skipped_reason=stats.deletion_skipped_reason,
    )
