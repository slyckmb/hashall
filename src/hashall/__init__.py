
# gptrail: pyco-hashall-003-26Jun25-smart-verify-2cfc4c
# Script: src/hashall/__init__.py
# Version: 0.8.87
# Last-updated: 2026-12-14T14:55:00-05:00
# v0.8.78: feat: Phase 3 single periodic add-only RT->qB reconciler (PR #10, Issue #6).
# v0.8.79: fix: reconciler safety brake stays active through verification polling,
#   and live RT fault confirmation no longer normalizes unrecognized XML-RPC
#   faults into the stale-hash skip path (PR #10 review findings).
# v0.8.80: fix: reconciler already_present path classifies a live stoppedDL/pausedDL
#   qB mirror as already_present_unhealthy (fail/alert, never auto-recheck) instead
#   of silently reporting it as a healthy already_present success (PR #10 review
#   finding, issuecomment-5849848962).
# v0.8.81: fix: catalog liveness/identity (Issue #12). Interrupted/partial scans never
#   tombstone unvisited rows; a reused kernel device_id no longer rebinds another
#   filesystem's catalog; tombstoned-but-present files reactivate with reused hashes;
#   new `doctor repair-liveness`, `sha256-files`, `sha256-lookup`.
# v0.8.82: fix: verify filesystem identity before catalog lookups that act on files (PR #15).
# v0.8.83: harden live qB pre-mutation authority and clarify reconciler/drift UX (PR #11).
# v0.8.84: test: autouse guard blocks network connections from the test suite (stopped
#   unmocked calls reaching the live rTorrent); fix 2 leaking tests, a stale qB relocation
#   test, and bin/qb-hash-root-report.sh `python` -> python3 (Issue #18).
# v0.8.85: fix: identity-verify remaining device_id-keyed catalog lookups, cache
#   filesystem UUID per run, and harden the legacy files-table fallback (Issue #16).
# v0.8.86: fix: reconciler adds only on a positive qB not_found marker; a raising live
#   lookup becomes a qb_live_lookup_failed event; safety_brake is its own summary class;
#   clearer would_add / policy-ignore / re-mirror guidance (Issue #17).
# v0.8.87: fix: a deliberately preserved rTorrent stop (rt_should_restart False) may end
#   stoppedUP/stoppedDL and still verify; error/pausedDL stay bad (Issue #19).
__version__ = "0.8.87"
