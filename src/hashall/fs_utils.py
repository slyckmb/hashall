"""Filesystem utilities for persistent device identification."""

import os
import subprocess
import shutil
from contextlib import contextmanager
from functools import lru_cache
from typing import Dict, Optional, Sequence
from pathlib import Path


def filesystem_uuid_is_stable(fs_uuid: Optional[str]) -> bool:
    """Return True when fs_uuid is a durable identifier, not a device-id fallback."""
    value = str(fs_uuid or "").strip()
    return bool(value) and not value.startswith("dev-")


# Per-run cache for get_filesystem_uuid (issue #16 A5). It is only active
# inside ``filesystem_uuid_cache()``, so long-lived processes and unrelated
# callers always see a fresh lookup.
#
# Key choice: the kernel mount the path resolves to, read from
# /proc/self/mountinfo (mount id + mount point, longest matching mount
# point wins; the last entry wins for stacked mounts), plus st_dev. Neither
# st_dev nor an st_dev-change walk can find a mount boundary: kernel device
# numbers are reused across ZFS datasets (issue #12), so nested or adjacent
# datasets can share one st_dev. A path whose mount cannot be identified
# from mountinfo gets no key and is never cached. Fallback ``dev-*`` values
# are never cached. The mount table is read once per run.
_FS_UUID_RUN_CACHE: Optional[Dict[tuple, str]] = None
_MOUNT_TABLE_RUN: Optional[list] = None

_MOUNTINFO_PATH = "/proc/self/mountinfo"


@contextmanager
def filesystem_uuid_cache():
    """Cache filesystem UUID lookups per mount for the duration of a run."""
    global _FS_UUID_RUN_CACHE, _MOUNT_TABLE_RUN
    previous = (_FS_UUID_RUN_CACHE, _MOUNT_TABLE_RUN)
    if _FS_UUID_RUN_CACHE is None:
        _FS_UUID_RUN_CACHE = {}
        _MOUNT_TABLE_RUN = None
    try:
        yield
    finally:
        _FS_UUID_RUN_CACHE, _MOUNT_TABLE_RUN = previous


def _unescape_mountinfo(field: str) -> str:
    out = []
    i = 0
    while i < len(field):
        if field[i] == "\\" and i + 3 < len(field) and field[i + 1:i + 4].isdigit():
            out.append(chr(int(field[i + 1:i + 4], 8)))
            i += 4
        else:
            out.append(field[i])
            i += 1
    return "".join(out)


def _read_mount_table() -> list:
    """Return [(mount_id, mount_point), ...] in mountinfo order, or [] if unreadable."""
    table = []
    try:
        with open(_MOUNTINFO_PATH, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                fields = line.split()
                if len(fields) < 5:
                    continue
                table.append((fields[0], _unescape_mountinfo(fields[4])))
    except OSError:
        return []
    return table


def _mount_table() -> list:
    """The mount table, read once per run; read fresh (and not kept) outside a run."""
    global _MOUNT_TABLE_RUN
    if _FS_UUID_RUN_CACHE is None:
        return _read_mount_table()
    if _MOUNT_TABLE_RUN is None:
        _MOUNT_TABLE_RUN = _read_mount_table()
    return _MOUNT_TABLE_RUN


def _live_mount_key(path: str) -> Optional[tuple]:
    """(mount_id, mount_point, st_dev) of the mount holding ``path``, or None."""
    try:
        current = os.path.realpath(path)
        dev = os.stat(current).st_dev
    except OSError:
        return None
    best = None
    for mount_id, mount_point in _mount_table():
        if mount_point == "/" or current == mount_point or current.startswith(mount_point.rstrip("/") + os.sep):
            if best is None or len(mount_point) >= len(best[1]):
                best = (mount_id, mount_point)
    if best is None:
        return None
    return (best[0], best[1], dev)


def get_filesystem_uuid(path: str) -> str:
    """Return the persistent filesystem UUID for a path (see _get_filesystem_uuid)."""
    cache = _FS_UUID_RUN_CACHE
    key = _live_mount_key(path) if cache is not None else None
    if key is not None and key in cache:
        return cache[key]
    value = _get_filesystem_uuid(path)
    if key is not None and not value.startswith("dev-"):
        cache[key] = value
    return value


def _get_filesystem_uuid(path: str) -> str:
    """
    Get persistent filesystem UUID for a path.

    This function attempts multiple strategies to obtain a stable identifier
    for the filesystem containing the given path. The identifier remains
    consistent across reboots, unlike device_id (st_dev) which can change.

    Strategy (in order of preference):
    1. findmnt -no UUID {path} - Most reliable, works for ext4, btrfs, xfs, etc.
    2. zfs get guid {path} - For ZFS filesystems (returns "zfs-{guid}")
    3. os.stat().st_dev - Fallback (returns "dev-{device_id}")

    Works for ZFS, ext4, btrfs, xfs, and other common filesystems.

    Args:
        path: Path to any file or directory on the filesystem

    Returns:
        - Filesystem UUID if available (e.g., "a1b2c3d4-e5f6-7890-abcd-ef1234567890")
        - "zfs-{guid}" for ZFS filesystems (e.g., "zfs-12345678901234567890")
        - "dev-{device_id}" as fallback (e.g., "dev-49")

    Examples:
        >>> get_filesystem_uuid("/pool/torrents")
        'zfs-12345678901234567890'

        >>> get_filesystem_uuid("/mnt/data")
        'a1b2c3d4-e5f6-7890-abcd-ef1234567890'

        >>> get_filesystem_uuid("/tmp")  # tmpfs without UUID
        'dev-17'

    Note:
        This function is designed to never raise exceptions. In all error
        cases, it falls back to device_id-based identifier.
    """
    # Method 1: Use findmnt (most reliable for standard filesystems)
    uuid = _try_findmnt(path)
    if uuid:
        return uuid

    # Method 2: For ZFS, use dataset GUID
    zfs_guid = _try_zfs_guid(path)
    if zfs_guid:
        return f"zfs-{zfs_guid}"

    # Method 3: Fallback to device_id as string (last resort)
    try:
        device_id = os.stat(path).st_dev
        return f"dev-{device_id}"
    except (OSError, IOError):
        # If even stat() fails, return a sentinel value
        # This should be extremely rare (path doesn't exist, permissions, etc.)
        return "dev-unknown"


_FINDMNT_FALLBACKS = ("/bin/findmnt", "/usr/bin/findmnt", "/sbin/findmnt", "/usr/sbin/findmnt")
_ZFS_FALLBACKS = ("/sbin/zfs", "/usr/sbin/zfs")
_MOUNT_POINT_PREFIX_CACHE: Dict[str, str] = {}


def _prefix_cache_lookup(path: str) -> Optional[str]:
    best_prefix = ""
    best_mount: Optional[str] = None
    for prefix, mount_point in _MOUNT_POINT_PREFIX_CACHE.items():
        if path == prefix or path.startswith(prefix + os.sep):
            if len(prefix) > len(best_prefix):
                best_prefix = prefix
                best_mount = mount_point
    return best_mount


def _find_deeper_mount_between(path: Path, stop_before: Path) -> Optional[str]:
    for parent in [path, *path.parents]:
        if parent == stop_before:
            break
        if os.path.ismount(parent):
            return str(parent)
    return None


def _resolve_cmd(cmd: str, fallbacks: Sequence[str]) -> str:
    found = shutil.which(cmd)
    if found:
        return found
    for candidate in fallbacks:
        if Path(candidate).exists():
            return candidate
    return cmd


@lru_cache(maxsize=1)
def _findmnt_cmd() -> str:
    return _resolve_cmd("findmnt", _FINDMNT_FALLBACKS)


@lru_cache(maxsize=1)
def _zfs_cmd() -> str:
    return _resolve_cmd("zfs", _ZFS_FALLBACKS)


def _try_findmnt(path: str) -> Optional[str]:
    """
    Try to get filesystem UUID using findmnt.

    This is the most reliable method for standard Linux filesystems
    (ext4, btrfs, xfs, etc.)

    Args:
        path: Path to query

    Returns:
        UUID string if successful, None otherwise
    """
    try:
        result = subprocess.run(
            [_findmnt_cmd(), '-no', 'UUID', '-T', path],
            capture_output=True,
            text=True,
            check=True,
            timeout=5  # Prevent hanging
        )
        uuid = result.stdout.strip()
        # Some filesystems (tmpfs, etc.) don't have UUIDs
        if uuid and uuid != '-':
            return uuid
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError):
        # findmnt not available, path not found, or command failed
        pass
    except Exception:
        # Catch any other unexpected errors
        pass

    return None


@lru_cache(maxsize=65536)
def _get_mount_point_cached(path: str) -> Optional[str]:
    try:
        result = subprocess.run(
            [_findmnt_cmd(), '-no', 'TARGET', '-T', path],
            capture_output=True,
            text=True,
            check=True,
            timeout=5
        )
        mount_point = result.stdout.strip()
        return mount_point or None
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError):
        pass
    except Exception:
        pass

    try:
        candidate = Path(path).resolve()
    except Exception:
        candidate = Path(path)

    for parent in [candidate, *candidate.parents]:
        if os.path.ismount(parent):
            return str(parent)
    return None


@lru_cache(maxsize=65536)
def _get_mount_source_cached(path: str) -> Optional[str]:
    try:
        result = subprocess.run(
            [_findmnt_cmd(), '-no', 'SOURCE', '-T', path],
            capture_output=True,
            text=True,
            check=True,
            timeout=5
        )
        source = result.stdout.strip()
        return source or None
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError):
        pass
    except Exception:
        pass
    return None


def clear_mount_lookup_caches() -> None:
    """Clear mount lookup caches (used by tests)."""
    _get_mount_point_cached.cache_clear()
    _get_mount_source_cached.cache_clear()
    _MOUNT_POINT_PREFIX_CACHE.clear()


def get_mount_point(path: str) -> Optional[str]:
    """
    Return the mount point (TARGET) for a path using findmnt.

    Returns None if findmnt is unavailable or fails.
    """
    try:
        normalized = str(Path(path).resolve())
    except Exception:
        normalized = str(path)

    cached_mount = _prefix_cache_lookup(normalized)
    if cached_mount:
        deeper = _find_deeper_mount_between(Path(normalized), Path(cached_mount))
        if deeper:
            _MOUNT_POINT_PREFIX_CACHE[deeper] = deeper
            return deeper
        return cached_mount

    mount_point = _get_mount_point_cached(normalized)
    if mount_point:
        _MOUNT_POINT_PREFIX_CACHE[mount_point] = mount_point
    return mount_point


def get_mount_source(path: str) -> Optional[str]:
    """
    Return the mount source (SOURCE) for a path using findmnt.

    Useful for detecting bind mounts when SOURCE is an absolute path.
    """
    try:
        normalized = str(Path(path).resolve())
    except Exception:
        normalized = str(path)
    return _get_mount_source_cached(normalized)


def _try_zfs_guid(path: str) -> Optional[str]:
    """
    Try to get ZFS filesystem GUID.

    ZFS datasets have a unique GUID that persists across renames,
    exports/imports, and system changes.

    Args:
        path: Path to query

    Returns:
        ZFS GUID string if successful, None otherwise
    """
    try:
        zfs_cmd = _zfs_cmd()
        result = subprocess.run(
            [zfs_cmd, 'get', '-H', '-o', 'value', 'guid', path],
            capture_output=True,
            text=True,
            check=True,
            timeout=5  # Prevent hanging
        )
        guid = result.stdout.strip()
        # Valid GUIDs are numeric strings, not '-' (property not available)
        if guid and guid != '-' and guid.isdigit():
            return guid
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError):
        # zfs command not available, path not a ZFS dataset, or command failed
        pass
    except Exception:
        # Catch any other unexpected errors
        pass

    return None


def get_zfs_metadata(path: str) -> dict:
    """
    Get ZFS-specific metadata for a path.

    This function extracts ZFS metadata including the pool name, dataset name,
    and pool GUID for a given path. It returns an empty dict if the path is not
    on a ZFS filesystem or if any ZFS commands fail.

    Args:
        path: Path to any file or directory on a ZFS filesystem

    Returns:
        Dictionary with keys:
        - pool_name: Name of the ZFS pool (e.g., "tank")
        - dataset_name: Full dataset name (e.g., "tank/data/torrents")
        - pool_guid: Pool GUID as a string (e.g., "12345678901234567890")

        Returns empty dict {} if:
        - Path is not on a ZFS filesystem
        - ZFS commands are not available
        - Dataset lookup fails or returns invalid data

        Note:
        If the dataset name is available but pool GUID cannot be read,
        the function returns dataset_name/pool_name with pool_guid=None.

    Examples:
        >>> get_zfs_metadata("/tank/data/torrents")
        {
            'pool_name': 'tank',
            'dataset_name': 'tank/data/torrents',
            'pool_guid': '12345678901234567890'
        }

        >>> get_zfs_metadata("/mnt/ext4")  # Non-ZFS filesystem
        {}
    """
    try:
        # Get dataset name using zfs list
        zfs_cmd = _zfs_cmd()
        result = subprocess.run(
            [zfs_cmd, 'list', '-H', '-o', 'name', path],
            capture_output=True,
            text=True,
            check=True,
            timeout=5
        )
        dataset_name = result.stdout.strip()

        # Validate dataset name is not empty
        if not dataset_name:
            return {}

        # Extract pool name (first component before /)
        pool_name = dataset_name.split('/')[0]

        pool_guid = None
        try:
            zpool_cmd = _resolve_cmd("zpool", ["/sbin/zpool", "/usr/sbin/zpool"])
            result = subprocess.run(
                [zpool_cmd, 'get', '-H', '-o', 'value', 'guid', pool_name],
                capture_output=True,
                text=True,
                check=True,
                timeout=5
            )
            pool_guid = result.stdout.strip()
            if not pool_guid or pool_guid == '-':
                pool_guid = None
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError):
            pool_guid = None

        return {
            'pool_name': pool_name,
            'dataset_name': dataset_name,
            'pool_guid': pool_guid
        }

    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError):
        # ZFS commands not available, path not on ZFS, or command failed
        return {}
    except Exception:
        # Catch any other unexpected errors
        return {}
