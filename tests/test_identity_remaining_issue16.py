"""Regression tests for issue #16: remaining device_id-keyed catalog lookups.

Kernel st_dev values are reused across ZFS datasets (issue #12), so a bare
device_id, a live st_dev, or a files_<id> table name is not a filesystem
identity. These tests cover the sites #16 lists after PR #15: each must
resolve through the live fs_uuid and fail closed when it cannot.

The fixture fakes filesystem identity per subtree (same pattern as
test_identity_verified_lookups.py), so one temp filesystem models several
datasets that share one kernel st_dev. Symbols added by #16 are imported
inside the tests that use them.
"""

from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path

import pytest
from click.testing import CliRunner

from hashall.device import files_table_name_for_fs_uuid, get_files_table_name
from hashall.model import connect_db
from hashall.fs_utils import get_filesystem_uuid as _REAL_GET_FS_UUID

FS_A = "zfs-111"  # registered, mounted at <tmp>/fs_a (holds the live st_dev)
FS_B = "zfs-222"  # live at <tmp>/fs_b and <tmp>/fs_a/nested, never registered
FS_C = "zfs-333"  # registered at <tmp>/fs_c, legacy files_52 table only
FS_STALE = "zfs-444"  # registered at <tmp>/fs_b, but fs_b is live FS_B


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    fs_a = tmp_path / "fs_a"
    fs_b = tmp_path / "fs_b"
    fs_c = tmp_path / "fs_c"
    nested = fs_a / "nested"
    for p in (fs_a, fs_b, fs_c, nested):
        p.mkdir(parents=True)

    def fake_fs_uuid(path: str) -> str:
        p = os.path.abspath(str(path))
        for root, fs_uuid in ((nested, FS_B), (fs_a, FS_A), (fs_b, FS_B), (fs_c, FS_C)):
            if p == str(root) or p.startswith(str(root) + os.sep):
                return fs_uuid
        return "zfs-999"

    monkeypatch.setattr("hashall.fs_utils.get_filesystem_uuid", fake_fs_uuid)

    live_dev = os.stat(tmp_path).st_dev
    db = tmp_path / "catalog.db"
    conn = connect_db(db)
    cur = conn.cursor()
    for fs_uuid, dev, mount in ((FS_A, live_dev, fs_a), (FS_STALE, 60, fs_b)):
        cur.execute(
            "INSERT INTO devices (fs_uuid, device_id, device_alias, mount_point, preferred_mount_point) "
            "VALUES (?, ?, ?, ?, ?)",
            (fs_uuid, dev, fs_uuid, str(mount), str(mount)),
        )
        get_files_table_name(cur, fs_uuid=fs_uuid, create=True)
    conn.commit()
    conn.close()
    return {
        "tmp": tmp_path,
        "db": db,
        "fs_a": fs_a,
        "fs_b": fs_b,
        "fs_c": fs_c,
        "nested": nested,
        "live_dev": live_dev,
        "table_a": files_table_name_for_fs_uuid(FS_A),
        "table_stale": files_table_name_for_fs_uuid(FS_STALE),
    }


def _insert_file(db: Path, table: str, rel: str, path: Path, *, sha256=None, quick_hash=None) -> None:
    st = path.stat()
    conn = connect_db(db)
    conn.execute(
        f'INSERT INTO "{table}" (path, size, mtime, inode, quick_hash, sha256, status) '
        "VALUES (?, ?, ?, ?, ?, ?, 'active')",
        (rel, st.st_size, st.st_mtime, st.st_ino, quick_hash, sha256),
    )
    conn.commit()
    conn.close()


def _schema(db: Path) -> list:
    conn = sqlite3.connect(db)
    try:
        return conn.execute("SELECT type, name, sql FROM sqlite_master ORDER BY name").fetchall()
    finally:
        conn.close()


# ------------------------------------------------ 1. migrate-files-tables

def _add_legacy_device(catalog, rows) -> None:
    """Register FS_C at fs_c with only a legacy files_52 table holding ``rows``."""
    from hashall.device import _create_files_table

    conn = connect_db(catalog["db"])
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO devices (fs_uuid, device_id, device_alias, mount_point, preferred_mount_point) "
        "VALUES (?, 52, 'c', ?, ?)",
        (FS_C, str(catalog["fs_c"]), str(catalog["fs_c"])),
    )
    _create_files_table(cur, "files_52")
    for rel, inode, size in rows:
        cur.execute(
            "INSERT INTO files_52 (path, size, mtime, inode, status) VALUES (?, ?, 0, ?, 'active')",
            (rel, size, inode),
        )
    conn.commit()
    conn.close()


def _migrate(catalog, *args):
    from hashall.cli import cli

    return CliRunner().invoke(
        cli, ["devices", "migrate-files-tables", "--db", str(catalog["db"]), *args]
    )


def test_migrate_refuses_legacy_table_with_another_filesystems_rows(catalog):
    # files_52 was filled while st_dev 52 was fs_b: its rows are fs_b's files.
    foreign = catalog["fs_b"] / "movie.mkv"
    foreign.write_bytes(b"m" * 32)
    st = foreign.stat()
    _add_legacy_device(catalog, [("movie.mkv", st.st_ino, st.st_size)])

    dry = _migrate(catalog)
    assert dry.exit_code == 0, dry.output
    assert "device_id=52" in dry.output
    assert "planned=refused_unverified_legacy_table" in dry.output
    assert "refused: files_52 not proven" in dry.output

    snapshot = catalog["tmp"] / "snap.db"
    applied = _migrate(catalog, "--apply", "--snapshot-db", str(snapshot))
    assert applied.exit_code == 0, applied.output
    conn = connect_db(catalog["db"])
    rel = dict(conn.execute("SELECT name, type FROM sqlite_master WHERE name IN ('files_52', ?)",
                            (files_table_name_for_fs_uuid(FS_C),)).fetchall())
    binding = conn.execute("SELECT files_table FROM devices WHERE fs_uuid = ?", (FS_C,)).fetchone()[0]
    conn.close()
    # Not renamed into zfs-333's table, and no binding written.
    assert rel == {"files_52": "table"}
    assert binding is None
    # The other devices were still processed.
    assert "device_id=60" in applied.output


def test_migrate_renames_legacy_table_proven_on_its_filesystem(catalog):
    own = catalog["fs_c"] / "own.bin"
    own.write_bytes(b"c" * 16)
    st = own.stat()
    _add_legacy_device(catalog, [("own.bin", st.st_ino, st.st_size)])

    applied = _migrate(catalog, "--apply", "--device", FS_C,
                       "--snapshot-db", str(catalog["tmp"] / "snap.db"))
    assert applied.exit_code == 0, applied.output
    assert "planned=rename_legacy_table" in applied.output
    conn = connect_db(catalog["db"])
    types = dict(conn.execute("SELECT name, type FROM sqlite_master WHERE name IN ('files_52', ?)",
                              (files_table_name_for_fs_uuid(FS_C),)).fetchall())
    conn.close()
    assert types == {"files_52": "view", files_table_name_for_fs_uuid(FS_C): "table"}


# --------------------------------------------------- 2. orphan payload GC

def _insert_aged_payload(db: Path, payload_id: int, root: str, *, device_id, fs_uuid=None) -> None:
    from hashall.payload import ORPHAN_GC_MIN_AGE_SECONDS, ORPHAN_GC_MIN_SEEN_RUNS

    conn = connect_db(db)
    conn.execute(
        "INSERT INTO payloads (payload_id, root_path, device_id, fs_uuid) VALUES (?, ?, ?, ?)",
        (payload_id, root, device_id, fs_uuid),
    )
    old = time.time() - (ORPHAN_GC_MIN_AGE_SECONDS + 60)
    conn.execute(
        "INSERT INTO payload_orphan_gc (payload_id, first_seen_at, last_seen_at, seen_count, "
        "last_root_path, last_device_id) VALUES (?, ?, ?, ?, ?, ?)",
        (payload_id, old, old, ORPHAN_GC_MIN_SEEN_RUNS, root, device_id),
    )
    conn.commit()
    conn.close()


def test_orphan_gc_never_deletes_payload_whose_identity_is_unverified(catalog):
    from hashall.payload import prune_orphan_payloads

    payload = catalog["fs_a"] / "payload"
    payload.mkdir()
    (payload / "a.bin").write_bytes(b"a" * 8)
    _insert_file(catalog["db"], catalog["table_a"], "payload/a.bin", payload / "a.bin")
    # 1: stale device_id 60 (its mount is now another fs); no fs_uuid.
    _insert_aged_payload(catalog["db"], 1, str(payload), device_id=60)
    # 2: durable fs_uuid is FS_A, stored device_id is the stale 60.
    _insert_aged_payload(catalog["db"], 2, str(payload), device_id=60, fs_uuid=FS_A)

    conn = connect_db(catalog["db"])
    stats = prune_orphan_payloads(conn, max_prune_fraction=1.0)
    remaining = [r[0] for r in conn.execute("SELECT payload_id FROM payloads ORDER BY payload_id")]
    conn.close()

    assert stats["pruned"] == 0
    assert remaining == [1, 2]
    assert stats["kept_identity_unverified"] == 1
    assert stats["kept_with_files"] == 1


def test_orphan_gc_still_prunes_verified_empty_payload(catalog):
    from hashall.payload import prune_orphan_payloads

    gone = catalog["fs_a"] / "gone"
    _insert_aged_payload(catalog["db"], 3, str(gone), device_id=catalog["live_dev"], fs_uuid=FS_A)
    conn = connect_db(catalog["db"])
    stats = prune_orphan_payloads(conn, max_prune_fraction=1.0)
    conn.close()
    assert stats["pruned"] == 1


# ------------------------------------------------- 3. doctor repair-identity

def _identity_db(tmp: Path) -> Path:
    db = tmp / "identity.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE devices (device_id INTEGER PRIMARY KEY, fs_uuid TEXT,
                              mount_point TEXT, preferred_mount_point TEXT);
        CREATE TABLE payloads (payload_id INTEGER PRIMARY KEY, payload_hash TEXT,
                               device_id INTEGER, fs_uuid TEXT, root_path TEXT, updated_at TEXT);
        CREATE TABLE torrent_instances (torrent_hash TEXT PRIMARY KEY, payload_id INTEGER,
                                        device_id INTEGER, fs_uuid TEXT, save_path TEXT, updated_at TEXT);
        CREATE TABLE scan_sessions (scan_id TEXT PRIMARY KEY, device_id INTEGER,
                                    fs_uuid TEXT, root_path TEXT);
        """
    )
    conn.commit()
    conn.close()
    return db


def test_repair_identity_does_not_infer_from_reused_device_id(catalog):
    from hashall.identity_repair import run_identity_repair

    db = _identity_db(catalog["tmp"])
    conn = sqlite3.connect(db)
    # Row 52 is FS_A today. These rows were recorded when st_dev 52 was fs_b.
    conn.execute(
        "INSERT INTO devices VALUES (52, ?, ?, ?)",
        (FS_A, str(catalog["fs_a"]), str(catalog["fs_a"])),
    )
    conn.execute(
        "INSERT INTO payloads (payload_id, device_id, root_path) VALUES (1, 52, ?)",
        (str(catalog["fs_b"] / "x"),),
    )
    conn.execute(
        "INSERT INTO torrent_instances (torrent_hash, device_id, save_path) VALUES ('t1', 52, ?)",
        (str(catalog["fs_b"]),),
    )
    conn.execute(
        "INSERT INTO scan_sessions (scan_id, device_id, root_path) VALUES ('s1', 52, ?)",
        (str(catalog["fs_b"]),),
    )
    conn.commit()
    conn.close()
    (catalog["fs_b"] / "x").mkdir()

    result = run_identity_repair(db, apply_mode=True)
    assert result.actions == []
    assert result.unresolved_count == 3
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT fs_uuid FROM payloads").fetchone()[0] is None
    conn.close()


def test_repair_identity_refuses_device_id_when_recorded_mount_is_other_fs(catalog):
    from hashall.identity_repair import run_identity_repair

    db = _identity_db(catalog["tmp"])
    conn = sqlite3.connect(db)
    # Row 60's mount fs_b is live FS_B, not FS_STALE; the path is missing.
    conn.execute(
        "INSERT INTO devices VALUES (60, ?, ?, ?)",
        (FS_STALE, str(catalog["fs_b"]), str(catalog["fs_b"])),
    )
    conn.execute(
        "INSERT INTO payloads (payload_id, device_id, root_path) VALUES (1, 60, ?)",
        (str(catalog["fs_b"] / "gone"),),
    )
    conn.commit()
    conn.close()

    result = run_identity_repair(db, apply_mode=False)
    assert all(a.reason != "payload_current_device_id" for a in result.actions)


# ------------------------------------------- 4. devices preferred-mount / alias

def _devices_cli(catalog, *args):
    from hashall.cli import cli

    return CliRunner().invoke(cli, ["devices", *args, "--db", str(catalog["db"])])


def _preferred(catalog, fs_uuid):
    conn = connect_db(catalog["db"])
    try:
        return conn.execute(
            "SELECT preferred_mount_point FROM devices WHERE fs_uuid = ?", (fs_uuid,)
        ).fetchone()[0]
    finally:
        conn.close()


@pytest.mark.parametrize("target", ["fs_b", "missing"])
def test_preferred_mount_refuses_other_or_unverifiable_filesystem(catalog, target):
    path = catalog["fs_b"] if target == "fs_b" else catalog["tmp"] / "missing"
    result = _devices_cli(catalog, "preferred-mount", FS_A, str(path))
    assert result.exit_code != 0
    assert "Refusing preferred mount" in result.output
    assert _preferred(catalog, FS_A) == str(catalog["fs_a"])


def test_preferred_mount_accepts_same_filesystem(catalog):
    sub = catalog["fs_a"] / "alt"
    sub.mkdir()
    result = _devices_cli(catalog, "preferred-mount", FS_A, str(sub))
    assert result.exit_code == 0, result.output
    assert _preferred(catalog, FS_A) == str(sub)


def test_alias_refuses_numeric_id_that_is_not_the_rows_live_filesystem(catalog):
    # Row 60's mount is st_dev live_dev now, so "60" is a stale kernel id.
    result = _devices_cli(catalog, "alias", "60", "renamed")
    assert result.exit_code != 0
    assert "Refusing to select device by id 60" in result.output
    conn = connect_db(catalog["db"])
    alias = conn.execute("SELECT device_alias FROM devices WHERE fs_uuid = ?", (FS_STALE,)).fetchone()[0]
    conn.close()
    assert alias == FS_STALE


def test_alias_accepts_numeric_id_of_live_registered_filesystem(catalog):
    result = _devices_cli(catalog, "alias", str(catalog["live_dev"]), "renamed")
    assert result.exit_code == 0, result.output
    assert "Updated alias" in result.output


# ------------------------------------------- 5. incomplete-rehome manifest

def test_source_inode_manifest_ignores_other_filesystems_inodes(catalog):
    from hashall.incomplete_rehome import build_source_inode_manifest

    src = catalog["fs_a"] / "src"
    src.mkdir()
    f = src / "episode.mkv"
    f.write_bytes(b"e" * 64)
    ino = f.stat().st_ino
    conn = connect_db(catalog["db"])
    # Another filesystem's table holds an unrelated file with the same inode
    # number under a repair path.
    conn.execute(
        f'INSERT INTO "{catalog["table_stale"]}" (path, size, mtime, inode, status) '
        "VALUES ('x/_qb-finish/h/other.mkv', 64, 0, ?, 'active')",
        (ino,),
    )
    # The source's own table holds a real hardlink under a repair path.
    conn.execute(
        f'INSERT INTO "{catalog["table_a"]}" (path, size, mtime, inode, status) '
        "VALUES ('src/_qb-finish/h/episode.mkv', 64, 0, ?, 'active')",
        (ino,),
    )
    conn.commit()
    conn.close()

    manifest = build_source_inode_manifest(
        source_roots=[src], catalog_path=catalog["db"], library_roots=[]
    )
    refs = {(r["table"], r["path"]) for r in manifest["catalog_inode_refs"]}
    assert refs == {(catalog["table_a"], "src/_qb-finish/h/episode.mkv")}
    assert "x/_qb-finish/h/other.mkv" not in manifest["cleanup_candidates_after_verify"]
    assert manifest["catalog_tables_used"] == [catalog["table_a"]]


def test_source_inode_manifest_unverified_filesystem_offers_nothing(catalog):
    from hashall.incomplete_rehome import build_source_inode_manifest

    src = catalog["nested"] / "src"
    src.mkdir()
    f = src / "episode.mkv"
    f.write_bytes(b"e" * 64)
    conn = connect_db(catalog["db"])
    conn.execute(
        f'INSERT INTO "{catalog["table_a"]}" (path, size, mtime, inode, status) '
        "VALUES ('nested/_qb-finish/episode.mkv', 64, 0, ?, 'active')",
        (f.stat().st_ino,),
    )
    conn.commit()
    conn.close()

    manifest = build_source_inode_manifest(
        source_roots=[src], catalog_path=catalog["db"], library_roots=[]
    )
    assert manifest["catalog_inode_refs"] == []
    assert manifest["delete_paths_after_verify"] == []
    assert manifest["catalog_identity_blockers"]


# ---------------------------------------------------------- 6. client drift

def _legacy_absolute_table(catalog, rows) -> None:
    """A legacy files_0 table with absolute paths, as the live catalog has."""
    conn = connect_db(catalog["db"])
    conn.execute(
        "CREATE TABLE files_0 (path TEXT PRIMARY KEY, size INTEGER, mtime REAL, inode INTEGER, "
        "sha256 TEXT, status TEXT DEFAULT 'active')"
    )
    for path, inode, sha in rows:
        conn.execute(
            "INSERT INTO files_0 (path, size, mtime, inode, sha256, status) VALUES (?, 7, 0, ?, ?, 'active')",
            (str(path), inode, sha),
        )
    conn.commit()
    conn.close()


def _drift_policy(catalog):
    from hashall.client_drift import ClientDriftPolicy

    return ClientDriftPolicy(
        pool_roots=(str(catalog["fs_a"] / "seed"),),
        stash_roots=(),
        arr_library_roots=(str(catalog["fs_a"] / "library"),),
        anchor_scan_max_files=0,
    )


def test_client_drift_catalog_anchor_ignores_unbound_tables(catalog):
    from hashall.client_drift import _PlacementAnchorScanner

    payload = catalog["fs_a"] / "seed" / "Release"
    payload.mkdir(parents=True)
    (catalog["fs_a"] / "library").mkdir()
    _legacy_absolute_table(
        catalog,
        [(payload / "f.bin", 9001, None), (catalog["fs_a"] / "library" / "f.bin", 9001, None)],
    )
    scanner = _PlacementAnchorScanner(_drift_policy(catalog), catalog_path=catalog["db"])
    result = scanner._scan_catalog((str(payload),))
    assert result.has_arr_anchor is None
    assert result.anchor_paths == []


def test_client_drift_catalog_anchor_unknown_when_identity_unverified(catalog):
    from hashall.client_drift import _PlacementAnchorScanner

    payload = catalog["nested"] / "Release"
    payload.mkdir()
    (catalog["fs_a"] / "library").mkdir()
    _legacy_absolute_table(
        catalog,
        [(payload / "f.bin", 9002, None), (catalog["fs_a"] / "library" / "f.bin", 9002, None)],
    )
    scanner = _PlacementAnchorScanner(_drift_policy(catalog), catalog_path=catalog["db"])
    result = scanner._scan_catalog((str(payload),))
    assert result.has_arr_anchor is None
    assert "catalog_filesystem_identity_unverified" in result.blockers


def test_client_drift_sha256_matcher_ignores_unbound_tables(catalog):
    from hashall.client_drift import _Sha256ContentMatcher

    payload = catalog["fs_a"] / "seed" / "Release"
    payload.mkdir(parents=True)
    (catalog["fs_a"] / "library").mkdir()
    _legacy_absolute_table(
        catalog,
        [(payload / "f.bin", 1, "ab" * 32), (catalog["fs_a"] / "library" / "f.bin", 2, "ab" * 32)],
    )
    matcher = _Sha256ContentMatcher(_drift_policy(catalog), catalog_path=catalog["db"])
    result = matcher.find_sha256_anchors((str(payload),))
    assert result.has_arr_anchor is not True
    assert result.anchor_paths == []


# --------------------------------------------------- 7. dupes helpers (scan)

def test_dupes_helpers_never_create_tables_for_unregistered_device(catalog):
    from hashall.scan import (
        count_quick_hash_collision_groups,
        find_quick_hash_collisions,
    )

    before = _schema(catalog["db"])
    assert find_quick_hash_collisions(12345, catalog["db"]) == {}
    assert count_quick_hash_collision_groups(12345, catalog["db"]) == 0
    assert _schema(catalog["db"]) == before


def test_dupes_helpers_refuse_device_whose_mount_is_other_filesystem(catalog):
    from hashall.scan import (
        count_quick_hash_collision_groups,
        count_quick_hash_distinct_inode_collision_groups,
        count_quick_hash_pending_upgrade_groups,
        find_quick_hash_collisions,
    )

    for name in ("x.bin", "y.bin"):
        p = catalog["fs_b"] / name
        p.write_bytes(name.encode() * 4)
        _insert_file(catalog["db"], catalog["table_stale"], name, p, quick_hash="q1")
    db = catalog["db"]
    assert count_quick_hash_collision_groups(60, db) == 0
    assert count_quick_hash_distinct_inode_collision_groups(60, db) == 0
    assert count_quick_hash_pending_upgrade_groups(60, db) == 0
    assert find_quick_hash_collisions(60, db) == {}


def test_dupes_cli_fails_closed_on_unverified_device(catalog):
    from hashall.cli import cli

    result = CliRunner().invoke(cli, ["dupes", "--device", "60", "--db", str(catalog["db"])])
    assert result.exit_code == 1
    assert "Filesystem identity check failed" in result.output
    assert "No duplicates found" not in result.output


def test_upgrade_collision_group_refuses_foreign_mount(catalog):
    from hashall.scan import upgrade_collision_group

    for name in ("x.bin", "y.bin"):
        p = catalog["fs_b"] / name
        p.write_bytes(b"z" * 16)
        _insert_file(catalog["db"], catalog["table_a"], name, p, quick_hash="q2")
    # FS_A's row is verified, but the caller's mount is fs_b (live FS_B).
    assert upgrade_collision_group("q2", catalog["live_dev"], catalog["db"], catalog["fs_b"]) == []
    conn = connect_db(catalog["db"])
    hashes = [r[0] for r in conn.execute(f'SELECT sha256 FROM "{catalog["table_a"]}"')]
    conn.close()
    assert hashes == [None, None]


# ------------------------------------------ 8. A5: per-run fs_uuid cache

def test_filesystem_uuid_cache_is_per_mount_and_scoped(tmp_path, monkeypatch):
    from hashall import fs_utils

    calls = []

    def lookup(path):
        calls.append(path)
        return "zfs-cached"

    monkeypatch.setattr(fs_utils, "_get_filesystem_uuid", lookup)
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()

    fs_utils.get_filesystem_uuid(str(tmp_path / "a"))
    fs_utils.get_filesystem_uuid(str(tmp_path / "a"))
    assert len(calls) == 2  # no caching outside a run

    with fs_utils.filesystem_uuid_cache():
        assert fs_utils.get_filesystem_uuid(str(tmp_path / "a")) == "zfs-cached"
        assert fs_utils.get_filesystem_uuid(str(tmp_path / "b")) == "zfs-cached"
        assert len(calls) == 3  # same mount: one lookup
        # A path that does not exist has no mount key and is not cached.
        fs_utils.get_filesystem_uuid(str(tmp_path / "missing"))
        fs_utils.get_filesystem_uuid(str(tmp_path / "missing"))
        assert len(calls) == 5

    fs_utils.get_filesystem_uuid(str(tmp_path / "a"))
    assert len(calls) == 6  # cache dropped at end of run


def test_filesystem_uuid_cache_skips_dev_fallback(tmp_path, monkeypatch):
    from hashall import fs_utils

    calls = []
    monkeypatch.setattr(fs_utils, "_get_filesystem_uuid", lambda p: calls.append(p) or "dev-5")
    with fs_utils.filesystem_uuid_cache():
        fs_utils.get_filesystem_uuid(str(tmp_path))
        fs_utils.get_filesystem_uuid(str(tmp_path))
    assert len(calls) == 2


def test_filesystem_uuid_cache_key_is_the_real_mount(tmp_path):
    from hashall import fs_utils

    key = fs_utils._live_mount_key(str(tmp_path))
    assert key is not None
    mount_id, mount_point, dev = key
    assert dev == os.stat(tmp_path).st_dev
    assert mount_point == "/" or str(tmp_path).startswith(mount_point)


def _fake_mounts(monkeypatch, fs_utils, entries):
    monkeypatch.setattr(fs_utils, "_read_mount_table", lambda: list(entries), raising=False)


def test_filesystem_uuid_cache_separates_mounts_that_share_st_dev(tmp_path, monkeypatch):
    # Two datasets mounted at a/ and a/nested/ report one st_dev (#12), so
    # an st_dev walk sees one mount. The cache must not hand a's UUID to nested.
    from hashall import fs_utils

    a = tmp_path / "a"
    nested = a / "nested"
    nested.mkdir(parents=True)
    assert os.stat(a).st_dev == os.stat(nested).st_dev
    _fake_mounts(monkeypatch, fs_utils, [("1", "/"), ("50", str(a)), ("51", str(nested))])
    real = {str(a): "zfs-aaa", str(nested): "zfs-bbb"}
    monkeypatch.setattr(
        fs_utils, "_get_filesystem_uuid",
        lambda p: real[str(nested)] if str(p).startswith(str(nested)) else real[str(a)],
    )
    with fs_utils.filesystem_uuid_cache():
        assert fs_utils.get_filesystem_uuid(str(a)) == "zfs-aaa"
        assert fs_utils.get_filesystem_uuid(str(nested)) == "zfs-bbb"
        assert fs_utils.get_filesystem_uuid(str(a)) == "zfs-aaa"


def test_filesystem_uuid_cache_does_not_cache_unidentified_mounts(tmp_path, monkeypatch):
    from hashall import fs_utils

    calls = []
    _fake_mounts(monkeypatch, fs_utils, [])  # mountinfo unreadable
    monkeypatch.setattr(fs_utils, "_get_filesystem_uuid", lambda p: calls.append(p) or "zfs-x")
    with fs_utils.filesystem_uuid_cache():
        fs_utils.get_filesystem_uuid(str(tmp_path))
        fs_utils.get_filesystem_uuid(str(tmp_path))
    assert len(calls) == 2


def test_source_inode_manifest_with_real_cache_blocks_unregistered_same_st_dev_mount(catalog, monkeypatch):
    # Same scenario as the st_dev grouping test, but through the real A5
    # cache: only the low-level lookup and the mount table are faked.
    from hashall import fs_utils
    from hashall.incomplete_rehome import build_source_inode_manifest

    fake = fs_utils.get_filesystem_uuid  # the fixture's per-subtree fake
    monkeypatch.setattr(fs_utils, "get_filesystem_uuid", _REAL_GET_FS_UUID)
    monkeypatch.setattr(fs_utils, "_get_filesystem_uuid", fake)
    _fake_mounts(monkeypatch, fs_utils, [
        ("1", "/"), ("50", str(catalog["fs_a"])), ("51", str(catalog["nested"])),
        ("52", str(catalog["fs_b"])), ("53", str(catalog["fs_c"])),
    ])
    src_a = catalog["fs_a"] / "src"
    src_a.mkdir()
    fa = src_a / "a.bin"
    fa.write_bytes(b"a" * 16)
    src_b = catalog["nested"] / "src"
    src_b.mkdir()
    (src_b / "b.bin").write_bytes(b"b" * 16)
    conn = connect_db(catalog["db"])
    conn.execute(
        f'INSERT INTO "{catalog["table_a"]}" (path, size, mtime, inode, status) '
        "VALUES ('x/_qb-finish/a.bin', 16, 0, ?, 'active')",
        (fa.stat().st_ino,),
    )
    conn.commit()
    conn.close()

    for roots in ([src_a, src_b], [src_b, src_a]):
        manifest = build_source_inode_manifest(
            source_roots=roots, catalog_path=catalog["db"], library_roots=[]
        )
        assert manifest["catalog_identity_blockers"]
        assert manifest["cleanup_candidates_after_verify"] == []
        assert manifest["delete_paths_after_verify"] == []


# ------------------------------------------------ 9. A6: get_files_table_name

def test_get_files_table_name_refuses_files_id_bound_to_another_row(catalog):
    from hashall.device import _create_files_table

    conn = connect_db(catalog["db"])
    cur = conn.cursor()
    _create_files_table(cur, "files_77")
    cur.execute("UPDATE devices SET files_table = 'files_77' WHERE fs_uuid = ?", (FS_STALE,))
    conn.commit()
    # No devices row holds device_id 77; files_77 is FS_STALE's catalog.
    assert get_files_table_name(cur, device_id=77) is None
    conn.close()


def test_get_files_table_name_refuses_stale_view_onto_bound_table(catalog):
    conn = connect_db(catalog["db"])
    cur = conn.cursor()
    cur.execute(f'CREATE VIEW files_78 AS SELECT * FROM "{catalog["table_a"]}"')
    conn.commit()
    assert get_files_table_name(cur, device_id=78) is None
    conn.close()


# ---------------------------- PR #21 review findings (f28bed3): fail closed


def test_migrate_refuses_when_any_active_row_is_unproven_despite_a_majority(catalog):
    # 11 rows really are on fs_c, 9 later rows are not: renaming the whole
    # table would move those 9 foreign rows into zfs-333's catalog.
    rows = []
    for i in range(11):
        f = catalog["fs_c"] / f"own{i}.bin"
        f.write_bytes(b"c" * (i + 1))
        st = f.stat()
        rows.append((f"own{i}.bin", st.st_ino, st.st_size))
    for i in range(9):
        rows.append((f"foreign{i}.bin", 900000 + i, 5))
    _add_legacy_device(catalog, rows)

    applied = _migrate(catalog, "--apply", "--device", FS_C,
                       "--snapshot-db", str(catalog["tmp"] / "snap.db"))
    assert applied.exit_code == 0, applied.output
    assert "planned=refused_unverified_legacy_table" in applied.output
    assert "planned=rename_legacy_table" not in applied.output
    conn = connect_db(catalog["db"])
    types = dict(conn.execute("SELECT name, type FROM sqlite_master WHERE name IN ('files_52', ?)",
                              (files_table_name_for_fs_uuid(FS_C),)).fetchall())
    conn.close()
    assert types == {"files_52": "table"}


@pytest.mark.parametrize("make_root", [True, False])
def test_orphan_gc_keeps_payload_on_nested_foreign_filesystem(catalog, make_root):
    from hashall.payload import prune_orphan_payloads

    # fs_a/nested is live FS_B. The payload's stored identity says FS_A and
    # the root is lexically under fs_a's mount, but its files are not in
    # fs_a's table, so it must not be pruned as an orphan.
    root = catalog["nested"] / "payload"
    if make_root:
        root.mkdir()
        (root / "a.bin").write_bytes(b"a" * 8)
    _insert_aged_payload(catalog["db"], 7, str(root), device_id=catalog["live_dev"], fs_uuid=FS_A)

    conn = connect_db(catalog["db"])
    stats = prune_orphan_payloads(conn, max_prune_fraction=1.0)
    remaining = [r[0] for r in conn.execute("SELECT payload_id FROM payloads")]
    conn.close()
    assert stats["pruned"] == 0
    assert remaining == [7]
    assert stats["kept_identity_unverified"] == 1


def test_source_inode_manifest_blocks_when_a_source_shares_st_dev_but_not_identity(catalog):
    from hashall.incomplete_rehome import build_source_inode_manifest

    # Both sources share one kernel st_dev, but nested is unregistered FS_B.
    # Grouping by st_dev would verify only the first path and skip FS_B.
    src_a = catalog["fs_a"] / "src"
    src_a.mkdir()
    fa = src_a / "a.bin"
    fa.write_bytes(b"a" * 16)
    src_b = catalog["nested"] / "src"
    src_b.mkdir()
    fb = src_b / "b.bin"
    fb.write_bytes(b"b" * 16)
    assert fa.stat().st_dev == fb.stat().st_dev
    conn = connect_db(catalog["db"])
    conn.execute(
        f'INSERT INTO "{catalog["table_a"]}" (path, size, mtime, inode, status) '
        "VALUES ('x/_qb-finish/a.bin', 16, 0, ?, 'active')",
        (fa.stat().st_ino,),
    )
    conn.commit()
    conn.close()

    for roots in ([src_a, src_b], [src_b, src_a]):
        manifest = build_source_inode_manifest(
            source_roots=roots, catalog_path=catalog["db"], library_roots=[]
        )
        assert manifest["catalog_identity_blockers"]
        assert manifest["cleanup_candidates_after_verify"] == []
        assert manifest["delete_paths_after_verify"] == []
