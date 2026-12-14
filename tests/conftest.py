"""
Shared pytest fixtures and skip guards.
"""

import socket
import subprocess

import pytest


# --- Live-client network guard (hashall#18) --------------------------------
# The suite is offline by design, but this host runs live rTorrent/qBittorrent
# instances (e.g. rTorrent XML-RPC on 127.0.0.1:18000, qB Web UI on :8080/:9003).
# An unmocked client call in a test therefore reaches a real torrent client.
# This guard refuses every in-process IPv4/IPv6 connection made during a test
# and fails the test, so any future unmocked live call is loud rather than
# silently touching a live client. Unix-domain sockets are unaffected.
# Limitation: subprocesses started by a test are not covered.
_GUARDED_FAMILIES = {socket.AF_INET, socket.AF_INET6}


class LiveNetworkBlocked(ConnectionRefusedError):
    """Raised when a test attempts an IP network connection."""


@pytest.fixture(autouse=True)
def _block_live_network(monkeypatch, request):
    attempts: list[str] = []
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def _check(sock, address):
        if sock.family in _GUARDED_FAMILIES:
            attempts.append(repr(address))
            raise LiveNetworkBlocked(
                f"test attempted a network connection to {address!r}; "
                "mock the client call instead (hashall#18 guard)"
            )

    def guarded_connect(sock, address):
        _check(sock, address)
        return real_connect(sock, address)

    def guarded_connect_ex(sock, address):
        _check(sock, address)
        return real_connect_ex(sock, address)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
    yield
    if attempts:
        pytest.fail(
            "network connection attempted during test (blocked by the "
            "hashall#18 live-client guard): " + ", ".join(attempts),
            pytrace=False,
        )


def _tmp_is_on_separate_mount() -> bool:
    """Return True if /tmp lives on a different mount than /."""
    def _source(path: str) -> str:
        result = subprocess.run(
            ["findmnt", "-T", path, "-no", "SOURCE"],
            capture_output=True,
            text=True,
        )
        return result.stdout.strip()

    return _source("/tmp") != _source("/")


@pytest.fixture(scope="session")
def require_separate_tmp_mount():
    """Skip the test if /tmp shares the root partition.

    test_scan_integration.py creates temp dirs under /tmp, then calls
    scan_path() which uses ``findmnt -T`` to discover the device.  On hosts
    where /tmp is not a separate mount the device ID collides with real catalog
    data, causing table-name mismatches and assertion failures.
    """
    if not _tmp_is_on_separate_mount():
        pytest.skip(
            "test_scan_integration requires /tmp on a separate mount; "
            "on this host /tmp resolves to the root partition device. "
            "Run tests with TMPDIR pointing to a separately mounted path, "
            "or see docs/project/KNOWN-TEST-FAILURES.md for alternatives."
        )
