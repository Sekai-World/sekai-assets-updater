from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from updater.model3d_state import Model3DStateStore
from updater.state import (
    StateAlreadyExistsError,
    StateLockError,
    StateNotFoundError,
    StateValidationError,
)

_TARGET_A = "a" * 64
_TARGET_B = "b" * 64


def _store(path: Path) -> Model3DStateStore:
    return Model3DStateStore(path)


def _bootstrap(store: Model3DStateStore, target_digests: tuple[str, ...] = (_TARGET_A,)) -> dict:
    return store.bootstrap(
        region="jp",
        baseline={"old": {"revision": "v1", "hash": "abc"}},
        source={"kind": "operator-baseline", "reference": "snapshot-1"},
        trusted=True,
        target_digests=list(target_digests),
    )


def test_missing_state_fails_closed_and_bootstrap_is_explicit(tmp_path: Path) -> None:
    store = _store(tmp_path / "model3d-state.json")

    with pytest.raises(StateNotFoundError):
        store.load()
    with pytest.raises(StateValidationError, match="trusted=True"):
        store.bootstrap(
            region="jp",
            baseline={},
            source={"kind": "operator"},
            trusted=False,
        )
    with pytest.raises(StateNotFoundError):
        store.load()

    initialized = store.bootstrap(
        region="jp",
        baseline={},
        source={"kind": "operator", "reference": "explicit-empty-baseline"},
        trusted=True,
    )
    assert initialized["baseline"]["trusted"] is True
    assert initialized["inventory"] == {}
    with pytest.raises(StateAlreadyExistsError):
        store.bootstrap(
            region="jp",
            baseline={},
            source={"kind": "operator"},
            trusted=True,
        )


def test_inventory_cannot_advance_without_a_completed_transaction(tmp_path: Path) -> None:
    store = _store(tmp_path / "model3d-state.json")
    initialized = _bootstrap(store)

    with pytest.raises(StateValidationError, match="direct inventory deltas are disabled"):
        store.apply_inventory_delta({"new": {"revision": "v1"}})
    assert store.load() == initialized


def test_new_targets_require_separate_trusted_enrollment_and_full_target_set(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path / "model3d-state.json")
    _bootstrap(store)

    with pytest.raises(StateValidationError, match="not independently enrolled"):
        store.begin_transaction("untrusted-target", {"new": {"hash": "x"}}, [_TARGET_A, _TARGET_B])
    assert store.load()["target_identities"] == [_TARGET_A]
    with pytest.raises(StateValidationError, match="trusted=True"):
        store.record_target_identities([_TARGET_B], trusted=False)

    enrolled = store.record_target_identities([_TARGET_B], trusted=True)
    assert enrolled["target_identities"] == [_TARGET_A, _TARGET_B]
    with pytest.raises(StateValidationError, match="complete independently enrolled target set"):
        store.begin_transaction("incomplete-target-set", {"new": {"hash": "x"}}, [_TARGET_A])
    started = store.begin_transaction(
        "complete-target-set", {"new": {"hash": "x"}}, [_TARGET_A, _TARGET_B]
    )
    assert started["transactions"]["complete-target-set"]["target_progress"] == {
        _TARGET_A: "pending",
        _TARGET_B: "pending",
    }


def test_pending_transaction_survives_restart_then_explicitly_completes(tmp_path: Path) -> None:
    path = tmp_path / "model3d-state.json"
    store = _store(path)
    _bootstrap(store)
    candidate = {"new": {"revision": "v2", "hash": "xyz"}}
    store.record_target_identities([_TARGET_B], trusted=True)

    started = store.begin_transaction("tx-1", candidate, [_TARGET_A, _TARGET_B])
    assert started["transactions"]["tx-1"]["status"] == "pending"
    assert started["transactions"]["tx-1"]["target_progress"] == {
        _TARGET_A: "pending",
        _TARGET_B: "pending",
    }
    store.update_target_progress("tx-1", _TARGET_A, "failed")
    with pytest.raises(StateValidationError, match="another publication is already pending"):
        store.begin_transaction("tx-2", {"other": {"revision": "v1"}}, [_TARGET_A, _TARGET_B])
    restarted = _store(path).load()
    pending = restarted["transactions"]["tx-1"]
    assert pending["status"] == "pending"
    assert pending["candidate"] == candidate
    assert pending["target_progress"][_TARGET_A] == "failed"
    assert "new" not in restarted["inventory"]

    with pytest.raises(StateValidationError, match="unfinished"):
        _store(path).complete_transaction("tx-1")
    resumed = _store(path)
    assert resumed.begin_transaction("tx-1", candidate, [_TARGET_A, _TARGET_B]) == restarted
    resumed.update_target_progress("tx-1", _TARGET_A, "in_progress")
    resumed.update_target_progress("tx-1", _TARGET_A, "succeeded")
    resumed.update_target_progress("tx-1", _TARGET_B, "succeeded")
    completed = resumed.complete_transaction("tx-1")
    assert completed["transactions"]["tx-1"]["status"] == "completed"
    assert completed["inventory"]["new"] == candidate["new"]
    committed_bytes = path.read_bytes()
    assert resumed.complete_transaction("tx-1") == completed
    assert path.read_bytes() == committed_bytes


def test_repeated_transaction_submission_is_idempotent_but_id_reuse_is_rejected(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path / "model3d-state.json")
    _bootstrap(store)
    first = store.begin_transaction("same-id", {"bundle": {"hash": "one"}}, [_TARGET_A])
    first_bytes = store.path.read_bytes()

    repeated = store.begin_transaction("same-id", {"bundle": {"hash": "one"}}, [_TARGET_A])
    assert repeated == first
    assert store.path.read_bytes() == first_bytes
    with pytest.raises(StateValidationError, match="different content"):
        store.begin_transaction("same-id", {"bundle": {"hash": "two"}}, [_TARGET_A])


def test_retry_cannot_drop_failed_target_from_pending_transaction(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path / "model3d-state.json")
    _bootstrap(store, (_TARGET_A, _TARGET_B))
    candidate = {"bundle": {"hash": "retry-me"}}
    store.begin_transaction("retry-id", candidate, [_TARGET_A, _TARGET_B])
    store.update_target_progress("retry-id", _TARGET_A, "succeeded")
    store.update_target_progress("retry-id", _TARGET_B, "failed")
    before_rejected_retry = store.load()

    with pytest.raises(StateValidationError, match="cannot change its target set"):
        store.begin_transaction("retry-id", candidate, [_TARGET_A], retry=True)
    after_rejected_retry = store.load()
    assert after_rejected_retry == before_rejected_retry
    assert after_rejected_retry["transactions"]["retry-id"]["status"] == "pending"
    assert after_rejected_retry["transactions"]["retry-id"]["target_progress"] == {
        _TARGET_A: "succeeded",
        _TARGET_B: "failed",
    }
    with pytest.raises(StateValidationError, match="unfinished"):
        store.complete_transaction("retry-id")

    retried = store.begin_transaction("retry-id", candidate, [_TARGET_A, _TARGET_B], retry=True)
    assert retried["transactions"]["retry-id"]["target_progress"] == {
        _TARGET_A: "pending",
        _TARGET_B: "pending",
    }
    with pytest.raises(StateValidationError, match="not independently enrolled"):
        store.begin_transaction("retry-id", candidate, ["c" * 64], retry=True)


@pytest.mark.parametrize("contents", [b"{", b'{"schema_version": 99}'])
def test_corrupt_or_unsupported_state_fails_closed_and_is_not_bootstrapped_over(
    tmp_path: Path, contents: bytes
) -> None:
    path = tmp_path / "model3d-state.json"
    path.write_bytes(contents)
    store = _store(path)

    with pytest.raises(StateValidationError):
        store.load()
    with pytest.raises(StateAlreadyExistsError):
        store.bootstrap(
            region="jp",
            baseline={},
            source={"kind": "operator"},
            trusted=True,
        )
    assert path.read_bytes() == contents


def test_duplicate_json_keys_are_corrupt_state(tmp_path: Path) -> None:
    path = tmp_path / "model3d-state.json"
    _bootstrap(_store(path))
    path.write_text(path.read_text().replace('"region": "jp"', '"region": "jp", "region": "en"'))

    with pytest.raises(StateValidationError, match="duplicate JSON object key"):
        _store(path).load()


def test_target_identity_records_only_digests_and_merges_without_removal(tmp_path: Path) -> None:
    store = _store(tmp_path / "model3d-state.json")
    _bootstrap(store)

    result = store.record_target_identities([_TARGET_B], trusted=True)
    assert result["target_identities"] == [_TARGET_A, _TARGET_B]
    with pytest.raises(StateValidationError, match="SHA-256"):
        store.record_target_identities(["https://user:password@example.test"], trusted=True)
    assert store.load()["target_identities"] == [_TARGET_A, _TARGET_B]
    assert "password" not in store.path.read_text()


def test_publication_lease_serializes_publication_but_not_state_lock_calls(tmp_path: Path) -> None:
    store = _store(tmp_path / "model3d-state.json")
    _bootstrap(store)

    with store.publication_lease():
        # The publication lease has a distinct lock from per-method state I/O.
        assert store.load()["region"] == "jp"

    locker = """
import fcntl, sys
stream = open(sys.argv[1], 'a+')
fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
print('locked', flush=True)
sys.stdin.readline()
"""
    process = subprocess.Popen(
        [sys.executable, "-c", locker, str(store.publication_lease_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout is not None
        assert process.stdout.readline().strip() == "locked"
        with pytest.raises(StateLockError):
            with store.publication_lease():
                pass
        # Individual local state operations remain independent of the lease file.
        assert store.load()["region"] == "jp"
    finally:
        if process.stdin is not None:
            process.stdin.write("release\n")
            process.stdin.flush()
        process.wait(timeout=5)


def test_state_lock_conflict_blocks_a_second_process(tmp_path: Path) -> None:
    store = _store(tmp_path / "model3d-state.json")
    _bootstrap(store)
    locker = """
import fcntl, sys
stream = open(sys.argv[1], 'a+')
fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
print('locked', flush=True)
sys.stdin.readline()
"""
    process = subprocess.Popen(
        [sys.executable, "-c", locker, str(store.lock_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout is not None
        assert process.stdout.readline().strip() == "locked"
        with pytest.raises(StateLockError):
            store.load()
    finally:
        if process.stdin is not None:
            process.stdin.write("release\n")
            process.stdin.flush()
        process.wait(timeout=5)
