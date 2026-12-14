import pytest
from pathlib import Path

from click.testing import CliRunner

from hashall.cli import cli
from hashall.path_normalize import (
    CrossSeedLinkNormalizationPlan,
    _derive_expected_rt_runtime_directory,
    apply_cross_seed_link_normalization,
    build_cross_seed_link_normalization_plan,
    derive_normalization_outcome,
    derive_normalization_outcome_with_context,
    is_qb_verifying_state,
    is_rt_bad_terminal_state,
    is_rt_verifying_state,
    plan_cross_seed_link_normalization,
)
from hashall.qbittorrent import QBitTorrent
from hashall.rtorrent import RTTorrentMeta


def test_build_cross_seed_link_plan_ready_same_fs(tmp_path: Path) -> None:
    source_root = tmp_path / "pool-media" / "torrents" / "seeding" / "cross-seed-link" / "FileList.io"
    source_content = source_root / "Release.One"
    target_root = tmp_path / "pool-media" / "torrents" / "seeding" / "cross-seed" / "FileList.io"
    source_content.mkdir(parents=True, exist_ok=True)
    target_root.mkdir(parents=True, exist_ok=True)

    qb = QBitTorrent(
        hash="abc123",
        name="Release.One",
        save_path=str(source_root),
        content_path=str(source_content),
        category="cross-seed",
        tags="",
        state="stoppedUP",
        size=10,
        progress=1.0,
        amount_left=0,
        auto_tmm=False,
    )
    rt_row = {
        "hash": "abc123",
        "directory": str(source_content),
        "state": "stalledUP",
    }

    plan = build_cross_seed_link_normalization_plan("abc123", qb_torrent=qb, rt_row=rt_row)

    assert plan.ready is True
    assert plan.qb_should_resume is False
    assert plan.rt_should_restart is True
    assert plan.qb_new_save_path == str(target_root)
    assert plan.qb_new_content_path == str(target_root / "Release.One")
    assert plan.rt_new_directory == str(target_root)
    assert plan.rt_new_apply_directory == str(target_root)
    assert plan.same_filesystem is True
    assert plan.issues == []


def test_build_cross_seed_link_plan_flags_target_and_auto_tmm_issues(tmp_path: Path) -> None:
    source_root = tmp_path / "pool-media" / "torrents" / "seeding" / "cross-seed-link" / "DocsPedia"
    source_content = source_root / "Release.Two"
    target_root = tmp_path / "pool-media" / "torrents" / "seeding" / "cross-seed" / "DocsPedia"
    target_content = target_root / "Release.Two"
    source_content.mkdir(parents=True, exist_ok=True)
    target_content.mkdir(parents=True, exist_ok=True)

    qb = QBitTorrent(
        hash="def456",
        name="Release.Two",
        save_path=str(source_root),
        content_path=str(source_content),
        category="cross-seed",
        tags="",
        state="uploading",
        size=10,
        progress=1.0,
        amount_left=0,
        auto_tmm=True,
    )
    rt_row = {
        "hash": "def456",
        "directory": str(source_content),
        "state": "stoppedUP",
    }

    plan = build_cross_seed_link_normalization_plan("def456", qb_torrent=qb, rt_row=rt_row)

    assert plan.ready is False
    assert "qb_auto_tmm_enabled" in plan.issues
    assert "target_content_already_exists" in plan.issues


def test_build_cross_seed_link_plan_allows_same_inode_target_for_repoint(tmp_path: Path) -> None:
    source_root = tmp_path / "data-media" / "torrents" / "seeding" / "cross-seed-link" / "hawke-uno"
    target_root = tmp_path / "data-media" / "torrents" / "seeding" / "cross-seed" / "hawke-uno"
    source_root.mkdir(parents=True, exist_ok=True)
    target_root.mkdir(parents=True, exist_ok=True)

    target_file = target_root / "Movie.mkv"
    target_file.write_text("payload", encoding="utf-8")
    source_file = source_root / "Movie.mkv"
    source_file.hardlink_to(target_file)

    qb = QBitTorrent(
        hash="abc123",
        name="Movie.mkv",
        save_path=str(source_root),
        content_path=str(source_file),
        category="cross-seed",
        tags="",
        state="stoppedUP",
        size=10,
        progress=1.0,
        amount_left=0,
        auto_tmm=False,
    )
    rt_row = {
        "hash": "abc123",
        "directory": str(source_root),
        "state": "stalledUP",
    }

    plan = build_cross_seed_link_normalization_plan("abc123", qb_torrent=qb, rt_row=rt_row)

    assert plan.ready is True
    assert "target_content_already_exists" not in plan.issues


class _FakeQBClient:
    def __init__(self, info: QBitTorrent):
        self.info = info
        self.pause_calls = 0
        self.resume_calls = 0
        self.set_location_calls: list[str] = []
        self.last_error = None

    def get_torrent_info(self, torrent_hash: str):
        assert torrent_hash == self.info.hash
        return self.info

    def pause_torrent(self, torrent_hash: str) -> bool:
        assert torrent_hash == self.info.hash
        self.pause_calls += 1
        return True

    def resume_torrent(self, torrent_hash: str) -> bool:
        assert torrent_hash == self.info.hash
        self.resume_calls += 1
        self.info.state = "uploading"
        return True

    def set_location(self, torrent_hash: str, new_location: str) -> bool:
        assert torrent_hash == self.info.hash
        self.set_location_calls.append(new_location)
        self.info.save_path = new_location
        self.info.content_path = str(Path(new_location) / self.info.name)
        return True


def test_apply_cross_seed_link_normalization_preserves_stopped_qb(tmp_path: Path, monkeypatch) -> None:
    source_root = tmp_path / "pool-media" / "torrents" / "seeding" / "cross-seed-link" / "FileList.io"
    source_content = source_root / "Release.One"
    target_root = tmp_path / "pool-media" / "torrents" / "seeding" / "cross-seed" / "FileList.io"
    source_content.mkdir(parents=True, exist_ok=True)
    target_root.mkdir(parents=True, exist_ok=True)

    info = QBitTorrent(
        hash="abc123",
        name="Release.One",
        save_path=str(source_root),
        content_path=str(source_content),
        category="cross-seed",
        tags="",
        state="stoppedUP",
        size=10,
        progress=1.0,
        amount_left=0,
        auto_tmm=False,
    )
    rt_row = {
        "hash": "abc123",
        "directory": str(source_content),
        "state": "stoppedUP",
    }
    plan = build_cross_seed_link_normalization_plan("abc123", qb_torrent=info, rt_row=rt_row)
    fake_qb = _FakeQBClient(info)
    rt_calls: list[tuple[str, str, bool]] = []
    wait_calls: list[tuple[bool, bool]] = []

    def fake_rt_apply(torrent_hash: str, target_directory: str, *, rpc_url: str, restart: bool = True):
        rt_calls.append((torrent_hash, target_directory, restart))
        return ["d.stop", "d.close", "d.directory.set", "d.save_full_session", "session.save", "d.open"]

    def fake_wait_rt(
        torrent_hash: str,
        *,
        expected_directory: str,
        expected_save_path: str = "",
        expected_content_path: str = "",
        rpc_url: str,
        timeout_seconds: float = 10.0,
        interval_seconds: float = 0.5,
        reject_bad_state: bool = False,
        stop_preserved: bool = False,
    ):
        wait_calls.append((reject_bad_state, stop_preserved))
        if reject_bad_state and is_rt_bad_terminal_state("stoppedUP", stop_preserved=stop_preserved):
            return None
        return {"hash": torrent_hash, "directory": expected_directory, "state": "stoppedUP"}

    monkeypatch.setattr("hashall.path_normalize.rt_apply_directory_repoint", fake_rt_apply)
    monkeypatch.setattr("hashall.path_normalize._wait_for_rt_target", fake_wait_rt)

    result = apply_cross_seed_link_normalization(plan, qb_client=fake_qb)

    assert fake_qb.pause_calls == 1
    assert fake_qb.resume_calls == 0
    assert fake_qb.set_location_calls == [plan.qb_new_save_path]
    assert rt_calls == [("abc123", plan.rt_new_apply_directory, False)]
    assert result.actions == ["qb.pause", "qb.set_location", "rt.repoint"]
    assert result.outcome == "verified"
    assert result.qb_final_save_path == plan.qb_new_save_path
    assert result.rt_final_directory == plan.rt_new_directory
    assert plan.rt_should_restart is False
    assert wait_calls and all(call == (True, True) for call in wait_calls)


def test_rt_bad_terminal_state_stop_preserved_only_exempts_stopped_states() -> None:
    # hashall#19: a deliberately preserved stop may end stopped; nothing else is exempt.
    assert is_rt_bad_terminal_state("stoppedUP") is True
    assert is_rt_bad_terminal_state("stoppedDL") is True
    assert is_rt_bad_terminal_state("stoppedUP", stop_preserved=True) is False
    assert is_rt_bad_terminal_state("stoppedDL", stop_preserved=True) is False
    assert is_rt_bad_terminal_state("error", stop_preserved=True) is True
    assert is_rt_bad_terminal_state("pausedDL", stop_preserved=True) is True


def test_outcome_stopped_rt_is_bad_unless_stop_preserved() -> None:
    common = dict(
        qb_state="stoppedUP",
        rt_state="stoppedUP",
        qb_path_converged=True,
        rt_path_converged=True,
        recovery_performed=False,
        ambiguous=False,
    )
    assert derive_normalization_outcome_with_context(**common) == "ambiguous_needs_review"
    assert derive_normalization_outcome_with_context(**common, rt_stop_preserved=True) == "verified"
    assert (
        derive_normalization_outcome_with_context(**{**common, "rt_state": "error"}, rt_stop_preserved=True)
        == "ambiguous_needs_review"
    )


def test_wait_for_rt_target_rejects_stopped_unless_stop_preserved(monkeypatch) -> None:
    from hashall import path_normalize

    row = {"hash": "abc123", "directory": "/pool/new/Release.One", "state": "stoppedUP"}
    monkeypatch.setattr(path_normalize, "fetch_rt_status_rows", lambda rpc_url: [row])
    kwargs = dict(
        expected_directory="/pool/new/Release.One",
        rpc_url="http://unused.invalid",
        timeout_seconds=0.0,
        interval_seconds=0.0,
        reject_bad_state=True,
    )
    assert path_normalize._wait_for_rt_target("abc123", **kwargs) is None
    assert path_normalize._wait_for_rt_target("abc123", **kwargs, stop_preserved=True) == row
    row["state"] = "error"
    assert path_normalize._wait_for_rt_target("abc123", **kwargs, stop_preserved=True) is None


def test_build_cross_seed_link_plan_uses_rt_apply_parent_for_multi_file(tmp_path: Path) -> None:
    source_root = tmp_path / "pool-media" / "torrents" / "seeding" / "cross-seed-link" / "FileList.io"
    source_content = source_root / "Release.One"
    target_root = tmp_path / "pool-media" / "torrents" / "seeding" / "cross-seed" / "FileList.io"
    source_content.mkdir(parents=True, exist_ok=True)
    target_root.mkdir(parents=True, exist_ok=True)

    qb = QBitTorrent(
        hash="abc123",
        name="Release.One",
        save_path=str(source_root),
        content_path=str(source_content),
        category="cross-seed",
        tags="",
        state="stoppedUP",
        size=10,
        progress=1.0,
        amount_left=0,
        auto_tmm=False,
    )
    rt_row = {
        "hash": "abc123",
        "directory": str(source_content),
        "state": "stoppedUP",
    }
    rt_meta = RTTorrentMeta(
        torrent_hash="abc123",
        info_name="Release.One",
        is_multi_file=True,
        file_count=2,
        total_bytes=10,
    )

    plan = build_cross_seed_link_normalization_plan("abc123", qb_torrent=qb, rt_row=rt_row, rt_meta=rt_meta)

    assert plan.rt_new_directory == str(target_root)
    assert plan.rt_new_apply_directory == str(target_root)


def test_apply_cross_seed_link_normalization_tolerates_rt_timeout_then_verifies(tmp_path: Path, monkeypatch) -> None:
    source_root = tmp_path / "pool-media" / "torrents" / "seeding" / "cross-seed-link" / "FileList.io"
    source_content = source_root / "Release.One"
    target_root = tmp_path / "pool-media" / "torrents" / "seeding" / "cross-seed" / "FileList.io"
    source_content.mkdir(parents=True, exist_ok=True)
    target_root.mkdir(parents=True, exist_ok=True)

    info = QBitTorrent(
        hash="abc123",
        name="Release.One",
        save_path=str(source_root),
        content_path=str(source_content),
        category="cross-seed",
        tags="",
        state="stoppedUP",
        size=10,
        progress=1.0,
        amount_left=0,
        auto_tmm=False,
    )
    rt_row = {
        "hash": "abc123",
        "directory": str(source_content),
        "state": "stoppedUP",
    }
    plan = build_cross_seed_link_normalization_plan("abc123", qb_torrent=info, rt_row=rt_row)
    fake_qb = _FakeQBClient(info)
    wait_calls: list[float] = []

    def fake_rt_apply(torrent_hash: str, target_directory: str, *, rpc_url: str, restart: bool = True):
        raise RuntimeError("HTTPConnectionPool(host='127.0.0.1', port=18000): Read timed out. (read timeout=20)")

    def fake_wait_rt(
        torrent_hash: str,
        *,
        expected_directory: str,
        expected_save_path: str = "",
        expected_content_path: str = "",
        rpc_url: str,
        timeout_seconds: float = 10.0,
        interval_seconds: float = 0.5,
        reject_bad_state: bool = False,
        stop_preserved: bool = False,
    ):
        wait_calls.append(timeout_seconds)
        return {"hash": torrent_hash, "directory": expected_directory, "state": "checking"}

    monkeypatch.setattr("hashall.path_normalize.rt_apply_directory_repoint", fake_rt_apply)
    monkeypatch.setattr("hashall.path_normalize._wait_for_rt_target", fake_wait_rt)

    result = apply_cross_seed_link_normalization(plan, qb_client=fake_qb)

    assert fake_qb.set_location_calls == [plan.qb_new_save_path]
    assert result.actions == ["qb.pause", "qb.set_location", "rt.repoint"]
    assert result.outcome == "verifying"
    assert result.warnings and result.warnings[0].startswith("rt_apply_timeout:")
    assert 45.0 in wait_calls


def test_verification_state_helpers() -> None:
    assert is_qb_verifying_state("checkingUP") is True
    assert is_qb_verifying_state("stoppedUP") is False
    assert is_rt_verifying_state("checking") is True
    assert is_rt_verifying_state("stalledUP") is False
    assert derive_normalization_outcome(qb_state="stoppedUP", rt_state="stalledUP") == "verified"
    assert derive_normalization_outcome(qb_state="stoppedUP", rt_state="checkingUP") == "verifying"
    assert derive_normalization_outcome(qb_state="stoppedUP", rt_state="error") == "ambiguous_needs_review"
    assert derive_normalization_outcome_with_context(
        qb_state="",
        rt_state="stalledUP",
        qb_path_converged=True,
        rt_path_converged=True,
        recovery_performed=False,
        ambiguous=False,
    ) == "path_converged"
    assert derive_normalization_outcome_with_context(
        qb_state="stoppedUP",
        rt_state="stalledUP",
        qb_path_converged=False,
        rt_path_converged=True,
        recovery_performed=False,
        ambiguous=True,
    ) == "ambiguous_needs_review"
    assert derive_normalization_outcome_with_context(
        qb_state="stoppedUP",
        rt_state="stalledUP",
        qb_path_converged=True,
        rt_path_converged=True,
        recovery_performed=True,
        ambiguous=False,
    ) == "partial_state"


def test_derive_expected_rt_runtime_directory_ignores_empty_qb_paths() -> None:
    assert _derive_expected_rt_runtime_directory(
        qb_save_path="",
        qb_content_path="",
        rt_meta=None,
    ) == ""


def test_derive_expected_rt_runtime_directory_uses_rtorrent_target_rules_for_single_file_multifile() -> None:
    meta = RTTorrentMeta(
        torrent_hash="abc123",
        info_name="Release.One",
        is_multi_file=True,
        file_count=1,
        total_bytes=10,
    )

    assert _derive_expected_rt_runtime_directory(
        qb_save_path="/pool/media/torrents/seeding/cross-seed/FileList.io/Release.One",
        qb_content_path="/pool/media/torrents/seeding/cross-seed/FileList.io/Release.One/Release.One/Movie.mkv",
        rt_meta=meta,
    ) == "/pool/media/torrents/seeding/cross-seed/FileList.io/Release.One"


def test_apply_cross_seed_link_normalization_marks_qb_checking_as_verifying(tmp_path: Path, monkeypatch) -> None:
    source_root = tmp_path / "pool-media" / "torrents" / "seeding" / "cross-seed-link" / "FearNoPeer"
    source_content = source_root / "Movie.mkv"
    target_root = tmp_path / "pool-media" / "torrents" / "seeding" / "cross-seed" / "FearNoPeer"
    source_content.parent.mkdir(parents=True, exist_ok=True)
    source_content.write_text("x", encoding="utf-8")
    target_root.mkdir(parents=True, exist_ok=True)

    info = QBitTorrent(
        hash="abc123",
        name="Movie.mkv",
        save_path=str(source_root),
        content_path=str(source_content),
        category="cross-seed",
        tags="",
        state="stoppedUP",
        size=10,
        progress=1.0,
        amount_left=0,
        auto_tmm=False,
    )
    rt_row = {
        "hash": "abc123",
        "directory": str(source_root),
        "state": "stalledUP",
    }
    plan = build_cross_seed_link_normalization_plan("abc123", qb_torrent=info, rt_row=rt_row)
    fake_qb = _FakeQBClient(info)
    rt_calls: list[tuple[str, str, bool]] = []

    def fake_rt_apply(torrent_hash: str, target_directory: str, *, rpc_url: str, restart: bool = True):
        rt_calls.append((torrent_hash, target_directory, restart))
        return ["d.stop", "d.close", "d.directory.set", "d.save_full_session", "session.save", "d.open"]

    def fake_wait_rt(
        torrent_hash: str,
        *,
        expected_directory: str,
        expected_save_path: str = "",
        expected_content_path: str = "",
        rpc_url: str,
        timeout_seconds: float = 10.0,
        interval_seconds: float = 0.5,
        reject_bad_state: bool = False,
        stop_preserved: bool = False,
    ):
        fake_qb.info.state = "checkingUP"
        return {"hash": torrent_hash, "directory": expected_directory, "state": "stalledUP"}

    monkeypatch.setattr("hashall.path_normalize.rt_apply_directory_repoint", fake_rt_apply)
    monkeypatch.setattr("hashall.path_normalize._wait_for_rt_target", fake_wait_rt)

    result = apply_cross_seed_link_normalization(plan, qb_client=fake_qb)

    assert rt_calls == [("abc123", plan.rt_new_apply_directory, True)]
    assert result.outcome == "verifying"
    assert result.error is None


def test_apply_cross_seed_link_normalization_returns_partial_state_on_rt_failure(tmp_path: Path, monkeypatch) -> None:
    source_root = tmp_path / "pool-media" / "torrents" / "seeding" / "cross-seed-link" / "FileList.io"
    source_content = source_root / "Release.One"
    target_root = tmp_path / "pool-media" / "torrents" / "seeding" / "cross-seed" / "FileList.io"
    source_content.mkdir(parents=True, exist_ok=True)
    target_root.mkdir(parents=True, exist_ok=True)

    info = QBitTorrent(
        hash="abc123",
        name="Release.One",
        save_path=str(source_root),
        content_path=str(source_content),
        category="cross-seed",
        tags="",
        state="stoppedUP",
        size=10,
        progress=1.0,
        amount_left=0,
        auto_tmm=False,
    )
    rt_row = {
        "hash": "abc123",
        "directory": str(source_content),
        "state": "stoppedUP",
    }
    plan = build_cross_seed_link_normalization_plan("abc123", qb_torrent=info, rt_row=rt_row)
    fake_qb = _FakeQBClient(info)

    def fake_rt_apply(torrent_hash: str, target_directory: str, *, rpc_url: str, restart: bool = True):
        if target_directory == plan.rt_new_apply_directory:
            raise RuntimeError("rt_repoint_failed")
        return ["d.stop", "d.close", "d.directory.set", "d.save_full_session", "session.save", "d.open"]

    monkeypatch.setattr("hashall.path_normalize.rt_apply_directory_repoint", fake_rt_apply)

    result = apply_cross_seed_link_normalization(plan, qb_client=fake_qb)

    assert result.outcome == "partial_state"
    assert result.error is not None and "rt_repoint_failed" in result.error
    assert "qb.rollback" in result.actions


def test_apply_cross_seed_link_normalization_prefers_verified_rt_row_over_bad_terminal_state(
    tmp_path: Path,
    monkeypatch,
) -> None:
    source_root = tmp_path / "pool-media" / "torrents" / "seeding" / "cross-seed-link" / "FileList.io"
    source_content = source_root / "Release.One"
    target_root = tmp_path / "pool-media" / "torrents" / "seeding" / "cross-seed" / "FileList.io"
    source_content.mkdir(parents=True, exist_ok=True)
    target_root.mkdir(parents=True, exist_ok=True)

    info = QBitTorrent(
        hash="abc123",
        name="Release.One",
        save_path=str(source_root),
        content_path=str(source_content),
        category="cross-seed",
        tags="",
        state="stoppedUP",
        size=10,
        progress=1.0,
        amount_left=0,
        auto_tmm=False,
    )
    rt_row = {
        "hash": "abc123",
        "directory": str(source_content),
        "state": "stoppedUP",
    }
    plan = build_cross_seed_link_normalization_plan("abc123", qb_torrent=info, rt_row=rt_row)
    fake_qb = _FakeQBClient(info)

    def fake_rt_apply(torrent_hash: str, target_directory: str, *, rpc_url: str, restart: bool = True):
        return ["d.stop", "d.close", "d.directory.set", "d.save_full_session", "session.save", "d.open"]

    def fake_wait_rt(
        torrent_hash: str,
        *,
        expected_directory: str,
        expected_save_path: str = "",
        expected_content_path: str = "",
        rpc_url: str,
        timeout_seconds: float = 10.0,
        interval_seconds: float = 0.5,
        reject_bad_state: bool = False,
        stop_preserved: bool = False,
    ):
        if timeout_seconds > 0.0:
            return {"hash": torrent_hash, "directory": expected_directory, "state": "checkingDL"}
        if reject_bad_state:
            return None
        return {"hash": torrent_hash, "directory": expected_directory, "state": "error"}

    monkeypatch.setattr("hashall.path_normalize.rt_apply_directory_repoint", fake_rt_apply)
    monkeypatch.setattr("hashall.path_normalize._wait_for_rt_target", fake_wait_rt)

    result = apply_cross_seed_link_normalization(plan, qb_client=fake_qb)

    assert result.outcome == "verifying"
    assert result.rt_final_state == "checkingDL"


def test_apply_cross_seed_link_normalization_returns_ambiguous_on_pre_mutation_failure(tmp_path: Path) -> None:
    source_root = tmp_path / "pool-media" / "torrents" / "seeding" / "cross-seed-link" / "FileList.io"
    source_content = source_root / "Release.One"
    target_root = tmp_path / "pool-media" / "torrents" / "seeding" / "cross-seed" / "FileList.io"
    source_content.mkdir(parents=True, exist_ok=True)
    target_root.mkdir(parents=True, exist_ok=True)

    info = QBitTorrent(
        hash="abc123",
        name="Release.One",
        save_path=str(source_root),
        content_path=str(source_content),
        category="cross-seed",
        tags="",
        state="stoppedUP",
        size=10,
        progress=1.0,
        amount_left=0,
        auto_tmm=False,
    )
    rt_row = {
        "hash": "abc123",
        "directory": str(source_content),
        "state": "stoppedUP",
    }
    plan = build_cross_seed_link_normalization_plan("abc123", qb_torrent=info, rt_row=rt_row)

    class _PauseFailQB(_FakeQBClient):
        def pause_torrent(self, torrent_hash: str) -> bool:
            self.last_error = "nope"
            return False

    result = apply_cross_seed_link_normalization(plan, qb_client=_PauseFailQB(info))

    assert result.outcome == "ambiguous_needs_review"
    assert result.error is not None and "qb_pause_failed" in result.error


def test_payload_normalize_cross_seed_link_cli_dry_run(monkeypatch) -> None:
    fake_plan = CrossSeedLinkNormalizationPlan(
        torrent_hash="abc123",
        qb_state="stoppedUP",
        qb_should_resume=False,
        qb_old_save_path="/pool/media/torrents/seeding/cross-seed-link/FileList.io",
        qb_new_save_path="/pool/media/torrents/seeding/cross-seed/FileList.io",
        qb_old_content_path="/pool/media/torrents/seeding/cross-seed-link/FileList.io/Release.One",
        qb_new_content_path="/pool/media/torrents/seeding/cross-seed/FileList.io/Release.One",
        rt_state="stoppedUP",
        rt_should_restart=False,
        rt_old_directory="/pool/media/torrents/seeding/cross-seed-link/FileList.io/Release.One",
        rt_new_directory="/pool/media/torrents/seeding/cross-seed/FileList.io/Release.One",
        rt_old_apply_directory="/pool/media/torrents/seeding/cross-seed-link/FileList.io/Release.One",
        rt_new_apply_directory="/pool/media/torrents/seeding/cross-seed/FileList.io/Release.One",
        source_exists=True,
        target_exists=False,
        same_filesystem=True,
        source_device=1,
        target_device=1,
        issues=[],
    )

    monkeypatch.setattr("hashall.path_normalize.plan_cross_seed_link_normalization", lambda _hash: fake_plan)

    runner = CliRunner()
    result = runner.invoke(cli, ["payload", "normalize-cross-seed-link", "--hash", "abc123"])

    assert result.exit_code == 0
    assert "payload normalize-cross-seed-link" in result.output
    assert "ready: True" in result.output
    assert "lane: cross-seed-link -> cross-seed" in result.output


def test_plan_cross_seed_link_normalization_handles_qb_info_unavailable(monkeypatch) -> None:
    class _FailingQB:
        def get_torrent_info(self, _torrent_hash: str):
            raise RuntimeError("transport_cooldown_active:login reset")

    monkeypatch.setattr("hashall.path_normalize.load_rt_torrent_meta", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("hashall.path_normalize.fetch_rt_status_rows", lambda: [])

    plan = plan_cross_seed_link_normalization(
        "abc123",
        qb_client=_FailingQB(),
    )

    assert plan.ready is False
    assert plan.issues[0] == "qb_info_unavailable:transport_cooldown_active:login reset"
    assert "qb_torrent_missing" in plan.issues
