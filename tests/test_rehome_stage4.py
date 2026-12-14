"""
Tests for rehome Stage 4 features (qBittorrent integration + batch demotion).

Covers:
- qBittorrent relocation (pause/set_location/resume)
- Batch demotion by payload hash
- Batch demotion by tag
- Relocation failure handling and rollback
"""

import pytest
import requests
import sqlite3
import json
import tempfile
from pathlib import Path
from unittest.mock import Mock, patch, MagicMock
from typing import List

# Import rehome modules
import sys
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
from rehome.planner import DemotionPlanner
from rehome.executor import DemotionExecutor
from hashall.qbittorrent import QBittorrentClient, QBitServerProfile, QBitTorrent


class TestDatabase:
    """Helper class to create test database with payload schema."""

    @staticmethod
    def create_test_db(tmp_path: Path) -> Path:
        """Create a test database with payload tables."""
        db_path = tmp_path / "test_catalog.db"
        conn = sqlite3.connect(db_path)

        # Create minimal schema for testing
        conn.executescript("""
            -- Session-based files table (used by current hashall)
            CREATE TABLE files (
                path TEXT PRIMARY KEY,
                inode INTEGER NOT NULL,
                size INTEGER NOT NULL,
                mtime REAL NOT NULL,
                sha1 TEXT,
                scan_session_id INTEGER
            );

            -- Payload tables (Stage 2)
            CREATE TABLE payloads (
                payload_id INTEGER PRIMARY KEY AUTOINCREMENT,
                payload_hash TEXT,
                device_id INTEGER,
                root_path TEXT NOT NULL,
                file_count INTEGER NOT NULL DEFAULT 0,
                total_bytes INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'incomplete',
                last_built_at REAL
            );

            CREATE TABLE torrent_instances (
                torrent_hash TEXT PRIMARY KEY,
                payload_id INTEGER NOT NULL,
                device_id INTEGER,
                save_path TEXT,
                root_name TEXT,
                category TEXT,
                tags TEXT,
                last_seen_at REAL,
                FOREIGN KEY (payload_id) REFERENCES payloads(payload_id)
            );
        """)

        conn.commit()
        conn.close()
        return db_path


class TestQBittorrentRelocation:
    """Test real qBittorrent relocation logic."""

    def test_pause_resume_relocate_flow(self, tmp_path, monkeypatch):
        """Test that qBittorrent client properly pauses, relocates, and resumes."""
        # Create mock session
        mock_session = Mock()

        # Mock successful responses
        mock_pause_response = Mock()
        mock_pause_response.text = "Ok."
        mock_pause_response.raise_for_status = Mock()

        mock_set_location_response = Mock()
        mock_set_location_response.text = "Ok."
        mock_set_location_response.raise_for_status = Mock()

        mock_resume_response = Mock()
        mock_resume_response.text = "Ok."
        mock_resume_response.raise_for_status = Mock()

        mock_session.post.side_effect = [
            Mock(text="Ok."),  # login
            mock_pause_response,
            mock_set_location_response,
            mock_resume_response
        ]

        # Create client
        client = QBittorrentClient()
        client.session = mock_session
        client._authenticated = True

        # Test pause
        mock_session.post.reset_mock()
        mock_session.post.return_value = mock_pause_response
        assert client.pause_torrent("abc123") is True
        assert mock_session.post.call_count == 1  # pause only (already authenticated)

        # Test set_location. Since f5c8248, set_location reads torrent info for a
        # same-device guard, pauses and waits for a paused state, posts setLocation,
        # then resumes. Use real same-device paths and a paused info stub.
        import hashall.qbittorrent as qb_mod
        old_dir = tmp_path / "old"
        new_dir = tmp_path / "new"
        old_dir.mkdir()
        new_dir.mkdir()
        monkeypatch.setattr(qb_mod.time, "sleep", lambda *_: None)
        monkeypatch.setattr(
            client, "get_torrent_info",
            lambda _hash: Mock(save_path=str(old_dir), state="pausedUP"),
        )
        mock_session.post.reset_mock(side_effect=True)
        mock_session.post.return_value = mock_set_location_response
        assert client.set_location("abc123", str(new_dir)) is True
        posted = [call.args[0] for call in mock_session.post.call_args_list]
        assert [url.rsplit("/", 1)[-1] for url in posted][1] == "setLocation"
        assert mock_session.post.call_count == 3  # pause, setLocation, resume

        # Test resume
        mock_session.post.reset_mock()
        mock_session.post.return_value = mock_resume_response
        assert client.resume_torrent("abc123") is True
        assert mock_session.post.call_count == 1

    def test_pause_falls_back_to_stop_on_404(self):
        """qB variants without pause endpoint should use stop endpoint."""
        mock_session = Mock()

        not_found = Mock()
        not_found.status_code = 404
        not_found.raise_for_status.side_effect = requests.HTTPError("404 Not Found")

        ok = Mock()
        ok.raise_for_status = Mock()

        mock_session.post.side_effect = [not_found, ok]

        client = QBittorrentClient()
        client.session = mock_session
        client._authenticated = True
        client._server_profile = QBitServerProfile(
            state_alias_mode="",
            pause_endpoint="/api/v2/torrents/pause",
            pause_fallback_endpoint="/api/v2/torrents/stop",
            resume_endpoint="/api/v2/torrents/resume",
            resume_fallback_endpoint="/api/v2/torrents/start",
        )

        assert client.pause_torrent("abc123") is True
        assert mock_session.post.call_args_list[0].args[0].endswith("/api/v2/torrents/pause")
        assert mock_session.post.call_args_list[1].args[0].endswith("/api/v2/torrents/stop")

    def test_get_torrents_by_hashes_uses_single_info_request(self):
        """Batch hash lookup should issue one torrents/info request and return hash map."""
        mock_session = Mock()

        ok = Mock()
        ok.raise_for_status = Mock()
        ok.json.return_value = [
            {
                "hash": "abc123",
                "name": "A",
                "save_path": "/save/a",
                "content_path": "/save/a/A.mkv",
                "category": "cross-seed",
                "tags": "tag1",
                "state": "stoppedUP",
                "size": 10,
                "progress": 1.0,
                "auto_tmm": False,
                "amount_left": 0,
                "completed": 10,
                "downloaded": 10,
                "completion_on": 0,
            },
            {
                "hash": "def456",
                "name": "B",
                "save_path": "/save/b",
                "content_path": "/save/b/B.mkv",
                "category": "cross-seed",
                "tags": "tag2",
                "state": "stoppedDL",
                "size": 20,
                "progress": 0.5,
                "auto_tmm": False,
                "amount_left": 10,
                "completed": 10,
                "downloaded": 10,
                "completion_on": 0,
            },
        ]
        mock_session.get.return_value = ok

        client = QBittorrentClient()
        client.session = mock_session
        client._authenticated = True

        out = client.get_torrents_by_hashes(["abc123", "def456"])
        assert set(out.keys()) == {"abc123", "def456"}
        args, kwargs = mock_session.get.call_args
        assert args[0].endswith("/api/v2/torrents/info")
        assert kwargs["params"]["hashes"] == "abc123|def456"

    def test_resume_falls_back_to_start_on_404(self):
        """qB variants without resume endpoint should use start endpoint."""
        mock_session = Mock()

        not_found = Mock()
        not_found.status_code = 404
        not_found.raise_for_status.side_effect = requests.HTTPError("404 Not Found")

        ok = Mock()
        ok.raise_for_status = Mock()

        mock_session.post.side_effect = [not_found, ok]

        client = QBittorrentClient()
        client.session = mock_session
        client._authenticated = True
        client._server_profile = QBitServerProfile(
            state_alias_mode="",
            pause_endpoint="/api/v2/torrents/pause",
            pause_fallback_endpoint="/api/v2/torrents/stop",
            resume_endpoint="/api/v2/torrents/resume",
            resume_fallback_endpoint="/api/v2/torrents/start",
        )

        assert client.resume_torrent("abc123") is True
        assert mock_session.post.call_args_list[0].args[0].endswith("/api/v2/torrents/resume")
        assert mock_session.post.call_args_list[1].args[0].endswith("/api/v2/torrents/start")

    def test_set_auto_management_calls_api(self):
        mock_session = Mock()
        ok = Mock()
        ok.raise_for_status = Mock()
        mock_session.post.return_value = ok

        client = QBittorrentClient()
        client.session = mock_session
        client._authenticated = True

        assert client.set_auto_management("abc123", False) is True
        args, kwargs = mock_session.post.call_args
        assert args[0].endswith("/api/v2/torrents/setAutoManagement")
        assert kwargs["data"]["hashes"] == "abc123"
        assert kwargs["data"]["enable"] == "false"

    def test_relocation_failure_handling(self, tmp_path):
        """Test that executor handles relocation failures gracefully."""
        # Create test database
        db_path = TestDatabase.create_test_db(tmp_path)
        conn = sqlite3.connect(db_path)

        # Create test payload
        conn.executescript(f"""
            INSERT INTO files (path, inode, size, mtime, sha1) VALUES
                ('/stash/torrents/seeding/Movie.2024/video.mkv', 1001, 1000000, 1234567890, 'abc123');

            INSERT INTO payloads (payload_id, payload_hash, device_id, root_path, file_count, total_bytes, status)
            VALUES (1, 'payload_hash_fail', 50, '/stash/torrents/seeding/Movie.2024', 1, 1000000, 'complete');

            INSERT INTO torrent_instances (torrent_hash, payload_id, device_id, save_path, root_name)
            VALUES ('torrent_fail_test', 1, 50, '/stash/torrents/seeding', 'Movie.2024');
        """)
        conn.commit()
        conn.close()

        # Create executor with mocked qBit client
        executor = DemotionExecutor(catalog_path=db_path)

        # Mock qBit client to fail on set_location
        mock_client = Mock()
        mock_client.pause_torrent.return_value = True
        mock_client.set_location.return_value = False  # Fail here
        mock_client.resume_torrent.return_value = True
        mock_client.set_auto_management.return_value = True
        mock_client.get_torrent_info.return_value = QBitTorrent(
            hash="torrent_fail_test",
            name="Test",
            save_path="/stash/torrents/seeding",
            content_path="/stash/torrents/seeding/Movie.2024",
            category="",
            tags="",
            state="uploading",
            size=1000000,
            progress=1.0,
            auto_tmm=False,
        )

        executor.qbit_client = mock_client

        # Create plan
        plan = {
            'version': '1.0',
            'decision': 'MOVE',
            'torrent_hash': 'torrent_fail_test',
            'payload_id': 1,
            'payload_hash': 'payload_hash_fail',
            'reasons': ['Test failure'],
            'affected_torrents': ['torrent_fail_test'],
            'source_path': '/stash/torrents/seeding/Movie.2024',
            'target_path': '/pool/torrents/content/Movie.2024',
            'file_count': 1,
            'total_bytes': 1000000
        }

        # Execution should raise error
        with pytest.raises(RuntimeError, match="Failed to set location"):
            executor._relocate_torrent('torrent_fail_test', '/pool/torrents/content')


class TestBatchDemotionByPayloadHash:
    """Test batch demotion by payload hash."""

    def test_batch_by_payload_hash(self, tmp_path):
        """Test planning batch demotion for all torrents with same payload hash."""
        # Setup database
        db_path = TestDatabase.create_test_db(tmp_path)
        conn = sqlite3.connect(db_path)

        # Create payload with multiple torrents (siblings)
        payload_hash = "shared_payload_batch_test"
        conn.executescript(f"""
            INSERT INTO files (path, inode, size, mtime, sha1) VALUES
                ('/stash/torrents/seeding/Movie.2024/video.mkv', 2001, 1000000, 1234567890, 'abc123');

            INSERT INTO payloads (payload_id, payload_hash, device_id, root_path, file_count, total_bytes, status)
            VALUES (1, '{payload_hash}', 50, '/stash/torrents/seeding/Movie.2024', 1, 1000000, 'complete');

            -- Three torrents pointing to same payload
            INSERT INTO torrent_instances (torrent_hash, payload_id, device_id, save_path, root_name)
            VALUES
                ('torrent_batch_1', 1, 50, '/stash/torrents/seeding', 'Movie.2024'),
                ('torrent_batch_2', 1, 50, '/stash/torrents/seeding', 'Movie.2024'),
                ('torrent_batch_3', 1, 50, '/stash/torrents/seeding', 'Movie.2024');
        """)
        conn.commit()
        conn.close()

        # Create planner
        planner = DemotionPlanner(
            catalog_path=db_path,
            seeding_roots=["/stash/torrents/seeding"],
            library_roots=[],
            stash_device=50,
            pool_device=49
        )

        # Plan batch demotion by payload hash
        plan = planner.plan_batch_demotion_by_payload_hash(payload_hash)

        # Verify plan
        assert plan['batch_mode'] == 'payload_hash'
        assert plan['batch_filter'] == payload_hash
        assert plan['payload_hash'] == payload_hash
        assert len(plan['affected_torrents']) == 3
        assert 'torrent_batch_1' in plan['affected_torrents']
        assert 'torrent_batch_2' in plan['affected_torrents']
        assert 'torrent_batch_3' in plan['affected_torrents']


class TestBatchDemotionByTag:
    """Test batch demotion by qBittorrent tag."""

    def test_batch_by_tag_multiple_payloads(self, tmp_path):
        """Test planning batch demotion for all torrents with a specific tag."""
        # Setup database
        db_path = TestDatabase.create_test_db(tmp_path)
        conn = sqlite3.connect(db_path)

        # Create multiple payloads with tagged torrents
        conn.executescript(f"""
            -- Payload 1
            INSERT INTO files (path, inode, size, mtime, sha1) VALUES
                ('/stash/torrents/seeding/Movie1/video.mkv', 3001, 1000000, 1234567890, 'abc123');

            INSERT INTO payloads (payload_id, payload_hash, device_id, root_path, file_count, total_bytes, status)
            VALUES (1, 'payload_hash_1', 50, '/stash/torrents/seeding/Movie1', 1, 1000000, 'complete');

            INSERT INTO torrent_instances (torrent_hash, payload_id, device_id, save_path, root_name, tags)
            VALUES ('torrent_tag_1', 1, 50, '/stash/torrents/seeding', 'Movie1', '~noHL,seed');

            -- Payload 2
            INSERT INTO files (path, inode, size, mtime, sha1) VALUES
                ('/stash/torrents/seeding/Movie2/video.mkv', 3002, 2000000, 1234567890, 'def456');

            INSERT INTO payloads (payload_id, payload_hash, device_id, root_path, file_count, total_bytes, status)
            VALUES (2, 'payload_hash_2', 50, '/stash/torrents/seeding/Movie2', 1, 2000000, 'complete');

            INSERT INTO torrent_instances (torrent_hash, payload_id, device_id, save_path, root_name, tags)
            VALUES ('torrent_tag_2', 2, 50, '/stash/torrents/seeding', 'Movie2', '~noHL');

            -- Payload 3 (no tag)
            INSERT INTO files (path, inode, size, mtime, sha1) VALUES
                ('/stash/torrents/seeding/Movie3/video.mkv', 3003, 3000000, 1234567890, 'ghi789');

            INSERT INTO payloads (payload_id, payload_hash, device_id, root_path, file_count, total_bytes, status)
            VALUES (3, 'payload_hash_3', 50, '/stash/torrents/seeding/Movie3', 1, 3000000, 'complete');

            INSERT INTO torrent_instances (torrent_hash, payload_id, device_id, save_path, root_name, tags)
            VALUES ('torrent_no_tag', 3, 50, '/stash/torrents/seeding', 'Movie3', 'other');
        """)
        conn.commit()
        conn.close()

        # Create planner
        planner = DemotionPlanner(
            catalog_path=db_path,
            seeding_roots=["/stash/torrents/seeding"],
            library_roots=[],
            stash_device=50,
            pool_device=49
        )

        # Plan batch demotion by tag
        plans = planner.plan_batch_demotion_by_tag('~noHL')

        # Verify plans
        assert len(plans) == 2  # Two payloads have ~noHL tag

        # Check that each plan is for a different payload
        payload_hashes = [p['payload_hash'] for p in plans]
        assert 'payload_hash_1' in payload_hashes
        assert 'payload_hash_2' in payload_hashes
        assert 'payload_hash_3' not in payload_hashes

        # Check batch metadata
        for plan in plans:
            assert plan['batch_mode'] == 'tag'
            assert plan['batch_filter'] == '~noHL'


    def test_batch_by_tag_still_blocks_external_consumers(self, tmp_path):
        """~noHL is advisory; external hardlinks must still force BLOCK."""
        db_path = TestDatabase.create_test_db(tmp_path)
        conn = sqlite3.connect(db_path)

        conn.executescript("""
            CREATE TABLE devices (
                device_id INTEGER PRIMARY KEY,
                fs_uuid TEXT,
                mount_point TEXT NOT NULL,
                preferred_mount_point TEXT
            );

            INSERT INTO devices (device_id, fs_uuid, mount_point, preferred_mount_point)
            VALUES (50, 'fs-test-50', '/stash', '/stash');

            CREATE TABLE files_50 (
                path TEXT PRIMARY KEY,
                inode INTEGER NOT NULL,
                size INTEGER NOT NULL,
                mtime REAL NOT NULL,
                sha1 TEXT,
                status TEXT DEFAULT 'active'
            );

            INSERT INTO files_50 (path, inode, size, mtime, sha1, status) VALUES
                ('torrents/seeding/MovieHL/video.mkv', 7001, 1000000, 1234567890, 'sha-video', 'active'),
                ('media/library/MovieHL/video.mkv', 7001, 1000000, 1234567890, 'sha-video', 'active');

            INSERT INTO payloads (payload_id, payload_hash, device_id, root_path, file_count, total_bytes, status)
            VALUES (1, 'payload_hash_hl', 50, '/stash/torrents/seeding/MovieHL', 1, 1000000, 'complete');

            INSERT INTO torrent_instances (torrent_hash, payload_id, device_id, save_path, root_name, tags)
            VALUES ('torrent_hl_tagged', 1, 50, '/stash/torrents/seeding', 'MovieHL', '~noHL');
        """)
        conn.commit()
        conn.close()

        planner = DemotionPlanner(
            catalog_path=db_path,
            seeding_roots=["/stash/torrents/seeding"],
            library_roots=[],
            stash_device=50,
            pool_device=49,
        )

        plans = planner.plan_batch_demotion_by_tag('~noHL')

        assert len(plans) == 1
        assert plans[0]['batch_filter'] == '~noHL'
        assert plans[0]['decision'] == 'BLOCK'
        assert any('outside' in r.lower() or 'external' in r.lower() for r in plans[0]['reasons'])


class TestRelocationVerification:
    """Test that relocation is verified after execution."""

    def test_verification_catches_failed_relocation(self, tmp_path):
        """Test that executor verifies torrent location after relocation."""
        db_path = TestDatabase.create_test_db(tmp_path)

        # Create executor with mocked qBit client
        executor = DemotionExecutor(catalog_path=db_path)

        # Mock qBit client
        mock_client = Mock()
        mock_client.pause_torrent.return_value = True
        mock_client.set_location.return_value = True
        mock_client.resume_torrent.return_value = True
        mock_client.set_auto_management.return_value = True

        # Mock get_torrent_info to return WRONG location
        wrong_location_torrent = QBitTorrent(
            hash="verify_test",
            name="Test",
            save_path="/wrong/path",  # Wrong location!
            content_path="/wrong/path/Test",
            category="",
            tags="",
            state="uploading",
            size=1000000,
            progress=1.0,
            auto_tmm=False,
        )
        mock_client.get_torrent_info.return_value = wrong_location_torrent

        executor.qbit_client = mock_client

        # Try to relocate - should fail verification
        with pytest.raises(RuntimeError, match="location verification failed"):
            executor._relocate_torrent('verify_test', '/pool/torrents/content')

    def test_relocation_disables_auto_management_before_move(self, tmp_path):
        db_path = TestDatabase.create_test_db(tmp_path)
        executor = DemotionExecutor(catalog_path=db_path)

        mock_client = Mock()
        mock_client.pause_torrent.return_value = True
        mock_client.set_location.return_value = True
        mock_client.resume_torrent.return_value = True
        mock_client.set_auto_management.return_value = True
        mock_client.get_torrent_info.side_effect = [
            QBitTorrent(
                hash="atm_test",
                name="Test",
                save_path="/stash/torrents/seeding",
                content_path="/stash/torrents/seeding/Test",
                category="tv",
                tags="",
                state="uploading",
                size=100,
                progress=1.0,
                auto_tmm=True,
            ),
            QBitTorrent(
                hash="atm_test",
                name="Test",
                save_path="/pool/torrents/content",
                content_path="/pool/torrents/content/Test",
                category="tv",
                tags="",
                state="uploading",
                size=100,
                progress=1.0,
                auto_tmm=False,
            ),
        ]
        executor.qbit_client = mock_client

        executor._relocate_torrent("atm_test", "/pool/torrents/content")

        mock_client.set_auto_management.assert_called_once_with("atm_test", False)


class TestSingleFileVerification:
    """Ensure MOVE preflight works for single-file payload roots."""

    def test_verify_helpers_handle_single_file_paths(self, tmp_path):
        db_path = TestDatabase.create_test_db(tmp_path)
        executor = DemotionExecutor(catalog_path=db_path)

        file_path = tmp_path / "single-file.epub"
        payload_bytes = b"hello-world"
        file_path.write_bytes(payload_bytes)

        assert executor._verify_file_count(file_path, 1) is True
        assert executor._verify_total_bytes(file_path, len(payload_bytes)) is True
        assert executor._verify_file_count(file_path, 2) is False
        assert executor._verify_total_bytes(file_path, len(payload_bytes) + 1) is False


class TestQBittorrentTagOps:
    """Test qBittorrent tag helper API calls."""

    def test_add_tags_calls_api(self):
        mock_session = Mock()
        ok = Mock()
        ok.raise_for_status = Mock()
        mock_session.post.return_value = ok

        client = QBittorrentClient()
        client.session = mock_session
        client._authenticated = True

        assert client.add_tags("abc123", ["rehome", "rehome_to_pool", "rehome"]) is True
        assert mock_session.post.call_count == 1
        args, kwargs = mock_session.post.call_args
        assert args[0].endswith("/api/v2/torrents/addTags")
        assert kwargs["data"]["hashes"] == "abc123"
        assert kwargs["data"]["tags"] == "rehome,rehome_to_pool"

    def test_remove_tags_calls_api(self):
        mock_session = Mock()
        ok = Mock()
        ok.raise_for_status = Mock()
        mock_session.post.return_value = ok

        client = QBittorrentClient()
        client.session = mock_session
        client._authenticated = True

        assert client.remove_tags("abc123", ["rehome_at_20260211", "rehome_from_stash"]) is True
        assert mock_session.post.call_count == 1
        args, kwargs = mock_session.post.call_args
        assert args[0].endswith("/api/v2/torrents/removeTags")
        assert kwargs["data"]["hashes"] == "abc123"
        assert kwargs["data"]["tags"] == "rehome_at_20260211,rehome_from_stash"


class TestRehomeTagging:
    """Test automatic provenance tag updates after rehome."""

    def test_apply_rehome_provenance_tags_demote(self, tmp_path, monkeypatch):
        import rehome.executor as executor_module

        class FakeDateTime:
            @classmethod
            def now(cls):
                from datetime import datetime as _dt
                return _dt(2026, 2, 12, 10, 0, 0)

        monkeypatch.setattr(executor_module, "datetime", FakeDateTime)

        db_path = TestDatabase.create_test_db(tmp_path)
        executor = DemotionExecutor(catalog_path=db_path)

        old_tags = "keep,rehome_from_pool,rehome_to_stash,rehome_at_20260210"
        mock_info = QBitTorrent(
            hash="torrent_tagged",
            name="Tagged Torrent",
            save_path="/stash/torrents/seeding",
            content_path="/stash/torrents/seeding/Tagged Torrent",
            category="",
            tags=old_tags,
            state="stalledUP",
            size=100,
            progress=1.0,
        )

        mock_client = Mock()
        mock_client.get_torrent_info.return_value = mock_info
        mock_client.remove_tags.return_value = True
        mock_client.add_tags.return_value = True
        executor.qbit_client = mock_client

        plan = {
            "direction": "demote",
            "affected_torrents": ["torrent_tagged"],
        }

        executor._apply_rehome_provenance_tags(plan)

        mock_client.remove_tags.assert_called_once_with(
            "torrent_tagged",
            ["rehome_from_pool", "rehome_to_stash", "rehome_at_20260210"],
        )
        mock_client.add_tags.assert_called_once_with(
            "torrent_tagged",
            ["rehome", "rehome_from_stash", "rehome_to_pool", "rehome_at_20260212", "rehome_verify_pending"],
        )

    def test_apply_rehome_provenance_tags_cleanup_deferred(self, tmp_path, monkeypatch):
        import rehome.executor as executor_module

        class FakeDateTime:
            @classmethod
            def now(cls):
                from datetime import datetime as _dt
                return _dt(2026, 2, 12, 10, 0, 0)

        monkeypatch.setattr(executor_module, "datetime", FakeDateTime)

        db_path = TestDatabase.create_test_db(tmp_path)
        executor = DemotionExecutor(catalog_path=db_path)

        old_tags = "keep,rehome_cleanup_source_required,rehome_at_20260210"
        mock_info = QBitTorrent(
            hash="torrent_cleanup",
            name="Cleanup Torrent",
            save_path="/stash/torrents/seeding",
            content_path="/stash/torrents/seeding/Cleanup Torrent",
            category="",
            tags=old_tags,
            state="stalledUP",
            size=100,
            progress=1.0,
        )

        mock_client = Mock()
        mock_client.get_torrent_info.return_value = mock_info
        mock_client.remove_tags.return_value = True
        mock_client.add_tags.return_value = True
        executor.qbit_client = mock_client

        plan = {
            "direction": "demote",
            "affected_torrents": ["torrent_cleanup"],
            "cleanup_source_deferred": True,
        }

        executor._apply_rehome_provenance_tags(plan)

        mock_client.remove_tags.assert_called_once_with(
            "torrent_cleanup",
            ["rehome_cleanup_source_required", "rehome_at_20260210"],
        )
        mock_client.add_tags.assert_called_once_with(
            "torrent_cleanup",
            [
                "rehome",
                "rehome_from_stash",
                "rehome_to_pool",
                "rehome_at_20260212",
                "rehome_verify_pending",
                "rehome_cleanup_source_required",
            ],
        )

    def test_apply_rehome_provenance_tags_promote(self, tmp_path, monkeypatch):
        import rehome.executor as executor_module

        class FakeDateTime:
            @classmethod
            def now(cls):
                from datetime import datetime as _dt
                return _dt(2026, 2, 12, 10, 0, 0)

        monkeypatch.setattr(executor_module, "datetime", FakeDateTime)

        db_path = TestDatabase.create_test_db(tmp_path)
        executor = DemotionExecutor(catalog_path=db_path)

        mock_info = QBitTorrent(
            hash="torrent_promote",
            name="Promote Torrent",
            save_path="/pool/data/cross-seed",
            content_path="/pool/data/cross-seed/Promote Torrent",
            category="",
            tags="seed",
            state="stalledUP",
            size=100,
            progress=1.0,
        )

        mock_client = Mock()
        mock_client.get_torrent_info.return_value = mock_info
        mock_client.remove_tags.return_value = True
        mock_client.add_tags.return_value = True
        executor.qbit_client = mock_client

        plan = {
            "direction": "promote",
            "affected_torrents": ["torrent_promote"],
        }

        executor._apply_rehome_provenance_tags(plan)

        mock_client.remove_tags.assert_not_called()
        mock_client.add_tags.assert_called_once_with(
            "torrent_promote",
            ["rehome", "rehome_from_pool", "rehome_to_stash", "rehome_at_20260212", "rehome_verify_pending"],
        )


def test_apply_rehome_provenance_tags_strict_mode_raises(tmp_path, monkeypatch):
    monkeypatch.setenv("HASHALL_REHOME_TAG_STRICT", "1")

    db_path = TestDatabase.create_test_db(tmp_path)
    executor = DemotionExecutor(catalog_path=db_path)

    mock_info = QBitTorrent(
        hash="torrent_strict",
        name="Strict Torrent",
        save_path="/stash/torrents/seeding",
        content_path="/stash/torrents/seeding/Strict Torrent",
        category="",
        tags="seed",
        state="stalledUP",
        size=100,
        progress=1.0,
    )

    mock_client = Mock()
    mock_client.get_torrent_info.return_value = mock_info
    mock_client.add_tags.return_value = False
    mock_client.remove_tags.return_value = True
    executor.qbit_client = mock_client

    with pytest.raises(RuntimeError, match="strict mode"):
        executor._apply_rehome_provenance_tags(
            {
                "direction": "demote",
                "affected_torrents": ["torrent_strict"],
            }
        )


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
