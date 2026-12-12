from __future__ import annotations

import json
from pathlib import Path

import pytest

import updater.model3d_publication as publication
import updater.state as updater_state
from updater.model3d_manifest import MODEL_BUNDLE_INDEX_PATH
from updater.model3d_publication import (
    BundlePublication,
    Model3DPublicationError,
    publish_model3d_transaction,
    resume_model3d_transaction,
)
from updater.model3d_state import Model3DStateStore
from updater.state import StateLock, StateNotFoundError, StateValidationError

_TARGET_A = "a" * 64
_TARGET_B = "b" * 64
_TX = "publication-1"


def _noop_upload(_target: str, _key: str, _payload: bytes) -> None:
    return None


def _stage_root(path: Path) -> Path:
    if not path.exists():
        path.mkdir(parents=True, mode=0o700)
        path.chmod(0o700)
        publication._fsync_directory(path.parent)
    return path


def _store(
    tmp_path: Path,
    targets: tuple[str, ...] = (_TARGET_A,),
    baseline: dict | None = None,
) -> Model3DStateStore:
    tmp_path.mkdir(parents=True, exist_ok=True)
    store = Model3DStateStore(tmp_path / "model3d-state.json")
    store.bootstrap(
        region="jp",
        baseline=baseline
        if baseline is not None
        else {
            "historical/model": {
                "models": True,
                "animationClips": [{"name": "old_idle", "path": "idle.anim"}],
            }
        },
        source={"kind": "test-trusted-snapshot", "reference": "fixture-1"},
        trusted=True,
        target_digests=list(targets),
    )
    return store


def _bundle(
    bundle_path: str = "new/model",
    *,
    include_model: bool = True,
    clips: tuple[dict[str, str], ...] = ({"name": "new_idle", "path": "clips/new_idle.anim"},),
) -> BundlePublication:
    manifest = {
        "schemaVersion": 1,
        "region": "jp",
        "bundlePath": bundle_path,
        "model": {"path": "fbx/model.fbx", "format": "fbx-ascii"},
        "textures": ["fbx/skin.png"],
        "avatars": [{"path": "fbx/avatar.json", "format": "unity-typetree-json"}],
        "materials": [],
        "prefabs": [],
    }
    return BundlePublication(
        bundle_path=bundle_path,
        manifest=manifest,
        files={
            "clips/new_idle.anim": b"animation-bytes",
            "fbx/model.fbx": b"model-bytes",
            "fbx/skin.png": b"texture-bytes",
            "fbx/avatar.json": b'{"avatar":true}',
        },
        include_model=include_model,
        animation_clips=clips,
    )


def _publish(store, stage, targets=(_TARGET_A,), callback=None, *, bundle=None):
    _stage_root(stage)
    if callback is None:
        callback = _noop_upload
    return publish_model3d_transaction(
        store,
        stage,
        _TX,
        [bundle or _bundle()],
        generated_at="2026-11-15T00:00:00Z",
        target_digests=targets,
        upload=callback,
        authorized=True,
    )


def _resume(store, stage, targets=(_TARGET_A,), callback=None):
    if callback is None:
        callback = _noop_upload
    return resume_model3d_transaction(
        store,
        stage,
        _TX,
        target_digests=targets,
        upload=callback,
        authorized=True,
    )


def _expected_keys() -> list[str]:
    return [
        "new/model/clips/new_idle.anim",
        "new/model/fbx/avatar.json",
        "new/model/fbx/model.fbx",
        "new/model/fbx/skin.png",
        "new/model/fbx/manifest.json",
        MODEL_BUNDLE_INDEX_PATH,
    ]


@pytest.mark.parametrize("entry_point", ["publish", "resume"])
def test_whitespace_transaction_id_fails_before_staging_and_valid_publish_still_works(
    tmp_path: Path, entry_point: str
) -> None:
    store = _store(tmp_path)
    stage = tmp_path / "not-created-yet"
    calls: list[tuple[str, str, bytes]] = []
    bundles = [_bundle()]

    def attempt() -> None:
        if entry_point == "publish":
            publish_model3d_transaction(
                store,
                stage,
                " \t ",
                bundles,
                generated_at="2026-11-15T00:00:00Z",
                target_digests=(_TARGET_A,),
                upload=lambda *args: calls.append(args),
                authorized=True,
            )
        else:
            resume_model3d_transaction(
                store,
                stage,
                " \t ",
                target_digests=(_TARGET_A,),
                upload=lambda *args: calls.append(args),
                authorized=True,
            )

    with pytest.raises(Model3DPublicationError, match="transaction_id must be a non-empty string"):
        attempt()

    assert not stage.exists()
    assert calls == []
    assert store.load()["transactions"] == {}

    assert _publish(store, stage).status == "completed"


def test_publishes_in_order_per_target_with_full_historical_index_and_cleans_after_commit(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path, (_TARGET_A, _TARGET_B))
    stage = tmp_path / "protected-stage"
    calls: list[tuple[str, str, bytes]] = []

    def upload(target: str, key: str, payload: bytes) -> None:
        assert (stage / "active" / "intent.json").is_file()
        assert store.load()["transactions"][_TX]["status"] == "pending"
        calls.append((target, key, payload))

    result = _publish(store, stage, (_TARGET_A, _TARGET_B), upload)

    assert result.status == "completed"
    assert [target for target, _key, _payload in calls] == [
        *([_TARGET_A] * len(_expected_keys())),
        *([_TARGET_B] * len(_expected_keys())),
    ]
    assert [key for _target, key, _payload in calls] == _expected_keys() * 2
    for target in (_TARGET_A, _TARGET_B):
        per_target = [key for current, key, _payload in calls if current == target]
        assert per_target[-2:] == ["new/model/fbx/manifest.json", MODEL_BUNDLE_INDEX_PATH]
        assert per_target[:-2] == sorted(per_target[:-2])

    index_bytes = calls[len(_expected_keys()) - 1][2]
    index = json.loads(index_bytes)
    assert [entry["bundlePath"] for entry in index["models"]] == [
        "historical/model",
        "new/model",
    ]
    assert [entry["bundlePath"] for entry in index["animations"]] == [
        "historical/model",
        "new/model",
    ]
    assert store.load()["transactions"][_TX]["status"] == "completed"
    assert "historical/model" in store.load()["inventory"]
    assert "new/model" in store.load()["inventory"]
    assert not (stage / "active").exists()


def test_failure_keeps_stage_and_resume_replays_only_failed_target_from_fixed_bytes(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path, (_TARGET_A, _TARGET_B))
    stage = tmp_path / "protected-stage"
    first_calls: list[tuple[str, str, bytes]] = []

    def fail_on_target_b(target: str, key: str, payload: bytes) -> None:
        first_calls.append((target, key, payload))
        if target == _TARGET_B:
            raise OSError("simulated remote failure")

    with pytest.raises(OSError, match="simulated remote failure"):
        _publish(store, stage, (_TARGET_A, _TARGET_B), fail_on_target_b)

    pending = store.load()["transactions"][_TX]
    assert pending["status"] == "pending"
    assert pending["target_progress"] == {_TARGET_A: "succeeded", _TARGET_B: "failed"}
    assert (stage / "active" / "intent.json").is_file()

    replayed: list[tuple[str, str, bytes]] = []
    _resume(store, stage, (_TARGET_A, _TARGET_B), lambda *call: replayed.append(call))
    assert [target for target, _key, _payload in replayed] == [_TARGET_B] * len(_expected_keys())
    assert [key for _target, key, _payload in replayed] == _expected_keys()
    # Retries use exactly the same bytes as the failed attempt.
    original_a = [call for call in first_calls if call[0] == _TARGET_A]
    assert [(key, payload) for _target, key, payload in replayed] == [
        (key, payload) for _target, key, payload in original_a
    ]
    assert store.load()["transactions"][_TX]["status"] == "completed"
    assert not (stage / "active").exists()


def test_interruption_is_persisted_failed_and_recovery_needs_no_extraction_inputs(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    stage = tmp_path / "protected-stage"
    calls: list[tuple[str, str, bytes]] = []

    def interrupt(target: str, key: str, payload: bytes) -> None:
        calls.append((target, key, payload))
        raise KeyboardInterrupt("simulated interruption")

    with pytest.raises(KeyboardInterrupt):
        _publish(store, stage, callback=interrupt)
    assert store.load()["transactions"][_TX]["target_progress"][_TARGET_A] == "failed"

    resumed: list[tuple[str, str, bytes]] = []
    _resume(store, stage, callback=lambda *args: resumed.append(args))
    assert [key for _target, key, _payload in resumed] == _expected_keys()
    assert resumed[0][2] == calls[0][2]
    assert store.load()["transactions"][_TX]["status"] == "completed"


def test_all_remote_writes_can_finish_before_commit_and_recovery_commits_without_reupload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    stage = tmp_path / "protected-stage"
    calls: list[tuple[str, str, bytes]] = []
    complete = store.complete_transaction

    def crash_before_commit(_transaction_id: str):
        raise OSError("simulated crash before local commit")

    monkeypatch.setattr(store, "complete_transaction", crash_before_commit)
    with pytest.raises(OSError, match="crash before local commit"):
        _publish(store, stage, callback=lambda *args: calls.append(args))
    assert len(calls) == len(_expected_keys())
    assert store.load()["transactions"][_TX]["target_progress"][_TARGET_A] == "succeeded"
    assert (stage / "active").exists()

    monkeypatch.setattr(store, "complete_transaction", complete)
    resumed: list[tuple[str, str, bytes]] = []
    _resume(store, stage, callback=lambda *args: resumed.append(args))
    assert resumed == []
    assert store.load()["transactions"][_TX]["status"] == "completed"
    assert not (stage / "active").exists()


def test_fully_staged_orphan_after_pre_state_crash_is_validated_then_recovered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    stage = tmp_path / "protected-stage"
    begin = store.begin_transaction

    def crash_before_state(*_args, **_kwargs):
        raise OSError("simulated crash after staging, before state transaction")

    monkeypatch.setattr(store, "begin_transaction", crash_before_state)
    first_calls: list[tuple[str, str, bytes]] = []
    with pytest.raises(OSError, match="before state transaction"):
        _publish(store, stage, callback=lambda *args: first_calls.append(args))
    assert first_calls == []
    assert _TX not in store.load()["transactions"]
    assert (stage / "active" / "intent.json").is_file()

    monkeypatch.setattr(store, "begin_transaction", begin)
    recovered: list[tuple[str, str, bytes]] = []
    _resume(store, stage, callback=lambda *args: recovered.append(args))
    assert [key for _target, key, _payload in recovered] == _expected_keys()
    assert store.load()["transactions"][_TX]["status"] == "completed"
    assert not (stage / "active").exists()


def test_complete_preparing_stage_survives_rename_crash_and_resumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    stage = _stage_root(tmp_path / "protected-stage")
    real_replace = publication.os.replace
    first_calls: list[tuple[str, str, bytes]] = []

    def crash_before_activation(source, destination) -> None:
        if Path(source).name == "preparing" and Path(destination).name == "active":
            raise OSError("simulated crash before active rename")
        real_replace(source, destination)

    monkeypatch.setattr(publication.os, "replace", crash_before_activation)
    with pytest.raises(OSError, match="before active rename"):
        _publish(store, stage, callback=lambda *args: first_calls.append(args))
    assert first_calls == []
    assert not (stage / "active").exists()
    assert (stage / "preparing" / "intent.json").is_file()
    assert _TX not in store.load()["transactions"]

    monkeypatch.setattr(publication.os, "replace", real_replace)
    recovered: list[tuple[str, str, bytes]] = []
    _resume(store, stage, callback=lambda *args: recovered.append(args))
    assert [key for _target, key, _payload in recovered] == _expected_keys()
    assert store.load()["transactions"][_TX]["status"] == "completed"
    assert not (stage / "preparing").exists()
    assert not (stage / "active").exists()


def test_recovery_syncs_preparing_directories_before_activation_after_intent_rename_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    stage = _stage_root(tmp_path / "protected-stage")
    real_fsync = publication._fsync_directory
    first_calls: list[tuple[str, str, bytes]] = []

    def crash_after_intent_rename(path: Path) -> None:
        path = Path(path)
        if path == stage / "preparing" and (path / "intent.json").exists():
            raise OSError("simulated crash after intent rename before directory fsync")
        real_fsync(path)

    monkeypatch.setattr(publication, "_fsync_directory", crash_after_intent_rename)
    with pytest.raises(OSError, match="after intent rename"):
        _publish(store, stage, callback=lambda *args: first_calls.append(args))
    assert first_calls == []
    assert (stage / "preparing" / "intent.json").is_file()
    assert not (stage / "preparing" / "intent.tmp").exists()
    assert _TX not in store.load()["transactions"]

    events: list[tuple[str, str]] = []

    def record_fsync(path: Path) -> None:
        path = Path(path)
        events.append(("fsync", str(path)))
        real_fsync(path)

    real_replace = publication.os.replace

    def record_replace(source, destination) -> None:
        source_path = Path(source)
        destination_path = Path(destination)
        if source_path == stage / "preparing" and destination_path == stage / "active":
            events.append(("activate", str(destination_path)))
        real_replace(source, destination)

    monkeypatch.setattr(publication, "_fsync_directory", record_fsync)
    monkeypatch.setattr(publication.os, "replace", record_replace)

    def upload(_target: str, key: str, _payload: bytes) -> None:
        events.append(("upload", key))

    _resume(store, stage, callback=upload)
    payload_barrier = events.index(("fsync", str(stage / "preparing" / "payloads")))
    preparing_barrier = events.index(("fsync", str(stage / "preparing")))
    activation = events.index(("activate", str(stage / "active")))
    first_upload = next(index for index, event in enumerate(events) if event[0] == "upload")
    assert payload_barrier < preparing_barrier < activation < first_upload
    assert [event[1] for event in events[first_upload:] if event[0] == "upload"] == _expected_keys()


def test_partial_preparing_is_safely_discarded_then_republication_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    stage = _stage_root(tmp_path / "protected-stage")
    real_write = publication._durable_create_file
    first_calls: list[tuple[str, str, bytes]] = []

    def crash_during_payload(path: Path, payload: bytes) -> None:
        real_write(path, payload)
        if path.parent.name == "payloads":
            raise OSError("simulated crash during staging")

    monkeypatch.setattr(publication, "_durable_create_file", crash_during_payload)
    with pytest.raises(OSError, match="during staging"):
        _publish(store, stage, callback=lambda *args: first_calls.append(args))
    assert first_calls == []
    assert not (stage / "active").exists()
    assert (stage / "preparing").exists()

    # Unknown user content under a reserved path is preserved and blocks
    # cleanup; only known coordinator-owned stage entries may be removed.
    user_file = stage / "preparing" / "user-owned.bin"
    user_file.write_bytes(b"keep me")
    with pytest.raises(Model3DPublicationError, match="unowned entries"):
        _publish(store, stage)
    assert user_file.read_bytes() == b"keep me"
    user_file.unlink()

    monkeypatch.setattr(publication, "_durable_create_file", real_write)
    calls: list[tuple[str, str, bytes]] = []
    _publish(store, stage, callback=lambda *args: calls.append(args))
    assert [key for _target, key, _payload in calls] == _expected_keys()
    assert store.load()["transactions"][_TX]["status"] == "completed"
    assert not (stage / "preparing").exists()


def test_partial_gc_after_persisted_completion_is_retried_without_blocking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    stage = _stage_root(tmp_path / "protected-stage")
    (stage / "user-owned.txt").write_bytes(b"keep")
    real_remove = publication._remove_managed_stage_directory
    first_calls: list[tuple[str, str, bytes]] = []

    def crash_during_gc(path: Path, root: Path, **kwargs) -> None:
        if path.name == "gc":
            payload_dir = path / "payloads"
            first_payload = next(payload_dir.iterdir())
            first_payload.unlink()
            publication._fsync_directory(payload_dir)
            raise OSError("simulated crash during stage garbage collection")
        real_remove(path, root, **kwargs)

    monkeypatch.setattr(publication, "_remove_managed_stage_directory", crash_during_gc)
    with pytest.raises(OSError, match="garbage collection"):
        _publish(store, stage, callback=lambda *args: first_calls.append(args))
    assert len(first_calls) == len(_expected_keys())
    assert store.load()["transactions"][_TX]["status"] == "completed"
    assert not (stage / "active").exists()
    assert (stage / "gc").exists()

    monkeypatch.setattr(publication, "_remove_managed_stage_directory", real_remove)
    resumed: list[tuple[str, str, bytes]] = []
    _resume(store, stage, callback=lambda *args: resumed.append(args))
    assert resumed == []
    assert not (stage / "gc").exists()
    assert (stage / "user-owned.txt").read_bytes() == b"keep"

    next_calls: list[tuple[str, str, bytes]] = []
    result = publish_model3d_transaction(
        store,
        stage,
        "publication-after-gc-recovery",
        [_bundle("later/model")],
        generated_at="2026-11-15T00:00:00Z",
        target_digests=(_TARGET_A,),
        upload=lambda *args: next_calls.append(args),
        authorized=True,
    )
    assert result.status == "completed"
    assert next_calls
    assert (stage / "user-owned.txt").read_bytes() == b"keep"


def test_gc_recovery_accepts_crash_after_payload_directory_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    stage = _stage_root(tmp_path / "protected-stage")
    real_remove = publication._remove_managed_stage_directory

    def crash_after_payload_directory_removal(path: Path, root: Path, **kwargs) -> None:
        if path.name == "gc":
            payload_directory = path / "payloads"
            for payload in payload_directory.iterdir():
                payload.unlink()
            publication._fsync_directory(payload_directory)
            payload_directory.rmdir()
            publication._fsync_directory(path)
            raise OSError("simulated crash after payload directory removal")
        real_remove(path, root, **kwargs)

    monkeypatch.setattr(
        publication,
        "_remove_managed_stage_directory",
        crash_after_payload_directory_removal,
    )
    with pytest.raises(OSError, match="payload directory removal"):
        _publish(store, stage)
    assert (stage / "gc" / "intent.json").is_file()
    assert not (stage / "gc" / "payloads").exists()

    monkeypatch.setattr(publication, "_remove_managed_stage_directory", real_remove)
    calls: list[tuple[str, str, bytes]] = []
    _resume(store, stage, callback=lambda *args: calls.append(args))
    assert calls == []
    assert not (stage / "gc").exists()


@pytest.mark.parametrize("unexpected_relative", ["payloads/999999.bin", "intent.tmp"])
def test_gc_refuses_uninventoried_files_without_deleting_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    unexpected_relative: str,
) -> None:
    store = _store(tmp_path)
    stage = _stage_root(tmp_path / "protected-stage")
    real_remove = publication._remove_managed_stage_directory

    def interrupt_after_retirement(path: Path, root: Path, **kwargs) -> None:
        if path.name == "gc":
            raise OSError("simulated interruption after active-to-gc rename")
        real_remove(path, root, **kwargs)

    monkeypatch.setattr(publication, "_remove_managed_stage_directory", interrupt_after_retirement)
    with pytest.raises(OSError, match="active-to-gc"):
        _publish(store, stage)
    monkeypatch.setattr(publication, "_remove_managed_stage_directory", real_remove)

    garbage = stage / "gc"
    before = {
        path.relative_to(garbage): path.read_bytes()
        for path in garbage.rglob("*")
        if path.is_file()
    }
    unexpected = garbage / unexpected_relative
    unexpected.parent.mkdir(exist_ok=True)
    unexpected.write_bytes(b"preserve unowned evidence")

    upload_calls: list[tuple[str, str, bytes]] = []
    with pytest.raises(Model3DPublicationError):
        _resume(store, stage, callback=lambda *args: upload_calls.append(args))

    assert upload_calls == []
    assert unexpected.read_bytes() == b"preserve unowned evidence"
    assert all((garbage / relative).read_bytes() == payload for relative, payload in before.items())
    assert store.load()["transactions"][_TX]["status"] == "completed"


def test_orphan_recovery_rejects_target_or_trusted_history_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    stage = tmp_path / "protected-stage"
    begin = store.begin_transaction

    def crash_before_state(*_args, **_kwargs):
        raise OSError("leave complete orphan stage")

    monkeypatch.setattr(store, "begin_transaction", crash_before_state)
    with pytest.raises(OSError):
        _publish(store, stage)
    monkeypatch.setattr(store, "begin_transaction", begin)

    # With no pending state transaction, target enrollment can still change;
    # recovery must not silently apply the stage to the new target set.
    store.record_target_identities([_TARGET_B], trusted=True)
    calls: list[tuple[str, str, bytes]] = []
    with pytest.raises(Model3DPublicationError, match="complete enrolled target set"):
        _resume(store, stage, (_TARGET_A,), lambda *args: calls.append(args))
    assert calls == []

    # Restore the original enrolled set in a separate fixture to test history
    # drift independently from target-set mismatch.
    store2 = _store(tmp_path / "history-drift")
    stage2 = tmp_path / "history-stage"
    begin2 = store2.begin_transaction
    monkeypatch.setattr(store2, "begin_transaction", crash_before_state)
    with pytest.raises(OSError):
        _publish(store2, stage2)
    monkeypatch.setattr(store2, "begin_transaction", begin2)
    changed = store2.load()
    changed["inventory"]["historical/model"]["animationClips"][0]["name"] = "changed"
    with StateLock(store2.lock_path):
        store2._write_unlocked(changed)
    with pytest.raises(Model3DPublicationError, match="historical inventory drifted"):
        _resume(store2, stage2)
    assert calls == []


def test_target_drift_and_missing_stage_fail_closed_without_upload(tmp_path: Path) -> None:
    store = _store(tmp_path, (_TARGET_A, _TARGET_B))
    stage = tmp_path / "protected-stage"

    def fail(_target: str, _key: str, _payload: bytes) -> None:
        raise RuntimeError("leave pending")

    with pytest.raises(RuntimeError):
        _publish(store, stage, (_TARGET_A, _TARGET_B), fail)
    calls: list[tuple[str, str, bytes]] = []
    with pytest.raises(Model3DPublicationError, match="exactly match"):
        _resume(store, stage, (_TARGET_A,), lambda *args: calls.append(args))
    assert calls == []

    import shutil

    shutil.rmtree(stage / "active")
    with pytest.raises(Model3DPublicationError, match="staging is missing"):
        _resume(store, stage, (_TARGET_A, _TARGET_B), lambda *args: calls.append(args))
    assert calls == []


def test_staging_hash_tamper_fails_before_recovery_upload(tmp_path: Path) -> None:
    store = _store(tmp_path)
    stage = tmp_path / "protected-stage"

    with pytest.raises(RuntimeError):
        _publish(
            store,
            stage,
            callback=lambda *_args: (_ for _ in ()).throw(RuntimeError("leave stage")),
        )
    payload = stage / "active" / "payloads" / "000000.bin"
    original = payload.read_bytes()
    payload.write_bytes(bytes([original[0] ^ 1]) + original[1:])

    calls: list[tuple[str, str, bytes]] = []
    with pytest.raises(Model3DPublicationError, match="SHA-256 mismatch"):
        _resume(store, stage, callback=lambda *args: calls.append(args))
    assert calls == []


def test_staging_mutation_during_upload_blocks_local_commit(tmp_path: Path) -> None:
    store = _store(tmp_path)
    stage = tmp_path / "protected-stage"
    calls: list[tuple[str, str, bytes]] = []
    changed = False

    def mutate_after_first_write(target: str, key: str, payload: bytes) -> None:
        nonlocal changed
        calls.append((target, key, payload))
        if not changed:
            changed = True
            staged = stage / "active" / "payloads" / "000000.bin"
            original = staged.read_bytes()
            staged.write_bytes(bytes([original[0] ^ 1]) + original[1:])

    with pytest.raises(Model3DPublicationError, match="SHA-256 mismatch"):
        _publish(store, stage, callback=mutate_after_first_write)
    assert len(calls) == len(_expected_keys())
    assert store.load()["transactions"][_TX]["status"] == "pending"
    assert store.load()["transactions"][_TX]["target_progress"][_TARGET_A] == "succeeded"
    assert (stage / "active").exists()


def test_staged_symlink_and_extra_files_are_rejected(tmp_path: Path) -> None:
    store = _store(tmp_path)
    stage = tmp_path / "protected-stage"
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"outside")
    with pytest.raises(RuntimeError):
        _publish(
            store,
            stage,
            callback=lambda *_args: (_ for _ in ()).throw(RuntimeError("leave stage")),
        )

    calls: list[tuple[str, str, bytes]] = []
    (stage / "active" / "payloads" / "unexpected.bin").write_bytes(b"extra")
    with pytest.raises(Model3DPublicationError, match="unexpected files"):
        _resume(store, stage, callback=lambda *args: calls.append(args))
    (stage / "active" / "payloads" / "unexpected.bin").unlink()

    payload = stage / "active" / "payloads" / "000000.bin"
    payload.unlink()
    payload.symlink_to(outside)
    with pytest.raises(Model3DPublicationError):
        _resume(store, stage, callback=lambda *args: calls.append(args))
    assert calls == []


def test_staging_permission_drift_fails_closed(tmp_path: Path) -> None:
    store = _store(tmp_path)
    stage = tmp_path / "protected-stage"
    with pytest.raises(RuntimeError):
        _publish(
            store,
            stage,
            callback=lambda *_args: (_ for _ in ()).throw(RuntimeError("leave stage")),
        )
    stage.chmod(0o755)
    calls: list[tuple[str, str, bytes]] = []
    with pytest.raises(Model3DPublicationError, match="permissions are not private"):
        _resume(store, stage, callback=lambda *args: calls.append(args))
    assert calls == []


def test_staging_root_must_be_precreated_private_and_parent_fsynced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path / "state-parent")
    absent_root = tmp_path / "not-created"
    calls: list[tuple[str, str, bytes]] = []
    bundles = [_bundle()]
    with pytest.raises(Model3DPublicationError, match="required local path is missing"):
        publish_model3d_transaction(
            store,
            absent_root,
            _TX,
            bundles,
            generated_at="2026-11-15T00:00:00Z",
            target_digests=(_TARGET_A,),
            upload=lambda *args: calls.append(args),
            authorized=True,
        )
    assert not absent_root.exists()
    assert calls == []

    state_parent = tmp_path / "separate-state"
    state_parent.mkdir()
    store = _store(state_parent)
    staging_parent = tmp_path / "separate-staging"
    staging_parent.mkdir()
    root = staging_parent / "stage-root"
    root.mkdir(mode=0o700)
    root.chmod(0o700)
    # The caller owns the durability of the pre-created root entry.
    publication._fsync_directory(staging_parent)

    staged_directories: list[Path] = []
    state_directories: list[Path] = []
    real_stage_fsync = publication._fsync_directory
    real_state_fsync = updater_state._fsync_parent

    def record_stage_fsync(path: Path) -> None:
        staged_directories.append(Path(path))
        real_stage_fsync(Path(path))

    def record_state_fsync(path: Path) -> None:
        state_directories.append(Path(path))
        real_state_fsync(Path(path))

    monkeypatch.setattr(publication, "_fsync_directory", record_stage_fsync)
    monkeypatch.setattr(updater_state, "_fsync_parent", record_state_fsync)
    _publish(store, root, callback=lambda *_args: None)

    assert root in staged_directories
    assert root / "preparing" in staged_directories
    assert root / "preparing" / "payloads" in staged_directories
    assert staging_parent not in staged_directories
    assert state_parent in state_directories
    assert root not in state_directories


def test_missing_corrupt_or_untrusted_bootstrap_never_uploads(tmp_path: Path) -> None:
    stage = tmp_path / "protected-stage"
    calls: list[tuple[str, str, bytes]] = []
    absent = Model3DStateStore(tmp_path / "absent-state.json")
    with pytest.raises(StateNotFoundError):
        _publish(absent, stage, callback=lambda *args: calls.append(args))
    assert calls == []

    corrupt = _store(tmp_path / "corrupt")
    corrupt.path.write_bytes(b"{")
    with pytest.raises(StateValidationError):
        _publish(corrupt, tmp_path / "corrupt-stage", callback=lambda *args: calls.append(args))
    assert calls == []

    untrusted = _store(tmp_path / "untrusted")
    bundles = [_bundle()]
    with pytest.raises(Model3DPublicationError, match="authorized=True"):
        publish_model3d_transaction(
            untrusted,
            tmp_path / "untrusted-stage",
            _TX,
            bundles,
            generated_at="2026-11-15T00:00:00Z",
            target_digests=(_TARGET_A,),
            upload=lambda *args: calls.append(args),
            authorized=False,
        )
    assert calls == []


def test_bundle_path_escape_case_collision_and_incomplete_manifest_files_are_rejected(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    calls: list[tuple[str, str, bytes]] = []
    stage = tmp_path / "stage"

    escaping = _bundle("../escape")
    with pytest.raises(Model3DPublicationError):
        _publish(store, stage, callback=lambda *args: calls.append(args), bundle=escaping)
    assert not (stage / "active").exists()

    incomplete = BundlePublication(
        bundle_path="new/model",
        manifest=_bundle().manifest,
        files={"fbx/model.fbx": b"model-bytes"},
    )
    with pytest.raises(Model3DPublicationError, match="exactly match"):
        _publish(store, stage, callback=lambda *args: calls.append(args), bundle=incomplete)
    assert not (stage / "active").exists()
    assert calls == []


def test_manifest_presence_controls_model_entry_and_manifest_files_stay_consistent(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    stage = tmp_path / "stage"
    calls: list[tuple[str, str, bytes]] = []

    without_model = _bundle(include_model=False)
    with pytest.raises(Model3DPublicationError, match="agree with manifest presence"):
        _publish(
            store,
            stage,
            callback=lambda *args: calls.append(args),
            bundle=without_model,
        )
    assert calls == []

    # The model manifest's declared files and the bundle's clip files are both
    # required; unrelated bytes cannot be smuggled into the bundle either.
    manifest = _bundle().manifest
    bad_files = {
        "clips/new_idle.anim": b"animation-bytes",
        "fbx/model.fbx": b"model-bytes",
        "unlisted.bin": b"not in manifest or clips",
    }
    with pytest.raises(Model3DPublicationError, match="exactly match"):
        _publish(
            store,
            stage,
            callback=lambda *args: calls.append(args),
            bundle=BundlePublication("new/model", manifest, bad_files),
        )
    assert calls == []


def test_animation_only_bundle_requires_and_uploads_real_clip_data_without_manifest(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    stage = tmp_path / "stage"
    calls: list[tuple[str, str, bytes]] = []
    bundle = BundlePublication(
        bundle_path="motion/common",
        manifest=None,
        files={"clips/idle.anim": b"real-animation-data"},
        animation_clips=[{"name": "idle", "path": "clips/idle.anim"}],
    )

    _publish(store, stage, callback=lambda *args: calls.append(args), bundle=bundle)
    assert [key for _target, key, _payload in calls] == [
        "motion/common/clips/idle.anim",
        MODEL_BUNDLE_INDEX_PATH,
    ]
    assert calls[0][2] == b"real-animation-data"
    index = json.loads(calls[-1][2])
    assert [entry["bundlePath"] for entry in index["models"]] == ["historical/model"]
    assert index["animations"][-1] == {
        "bundlePath": "motion/common",
        "clips": [{"name": "idle", "path": "clips/idle.anim", "format": "unity-typetree-json"}],
    }


def test_historical_nested_bundle_namespace_cannot_overwrite_parent_manifest(
    tmp_path: Path,
) -> None:
    store = _store(
        tmp_path,
        baseline={
            "old/model": {"models": True, "animationClips": []},
        },
    )
    stage = tmp_path / "stage"
    _stage_root(stage)
    historical_manifest = b"historical-parent-manifest"
    historical_index = b"historical-index-bytes"
    remote = {
        "old/model/fbx/manifest.json": historical_manifest,
        MODEL_BUNDLE_INDEX_PATH: historical_index,
    }
    attempted: list[str] = []

    child_animation = BundlePublication(
        "old/model/fbx",
        None,
        {"manifest.json": b"child-animation-bytes"},
        animation_clips=[{"name": "idle", "path": "manifest.json"}],
    )
    with pytest.raises(Model3DPublicationError, match="overlaps historical bundle"):
        publish_model3d_transaction(
            store,
            stage,
            "nested-history",
            [child_animation],
            generated_at="2026-11-15T00:00:00Z",
            target_digests=(_TARGET_A,),
            upload=lambda _target, key, payload: (
                attempted.append(key) or remote.__setitem__(key, payload)
            ),
            authorized=True,
        )

    assert attempted == []
    assert remote["old/model/fbx/manifest.json"] == historical_manifest
    assert remote[MODEL_BUNDLE_INDEX_PATH] == historical_index
    assert "nested-history" not in store.load()["transactions"]


def test_nested_bundles_in_one_transaction_are_rejected_before_upload(tmp_path: Path) -> None:
    store = _store(tmp_path)
    stage = tmp_path / "stage"
    _stage_root(stage)
    bundles = [
        BundlePublication(
            "new/parent",
            None,
            {"clips/a.json": b"a"},
            animation_clips=[{"name": "a", "path": "clips/a.json"}],
        ),
        BundlePublication(
            "new/parent/child",
            None,
            {"clips/b.json": b"b"},
            animation_clips=[{"name": "b", "path": "clips/b.json"}],
        ),
    ]
    calls: list[str] = []
    with pytest.raises(Model3DPublicationError, match="transaction bundle namespaces overlap"):
        publish_model3d_transaction(
            store,
            stage,
            "nested-transaction",
            bundles,
            generated_at="2026-11-15T00:00:00Z",
            target_digests=(_TARGET_A,),
            upload=lambda _target, key, _payload: calls.append(key),
            authorized=True,
        )
    assert calls == []


def test_historical_clip_cannot_claim_reserved_index_key_or_be_overwritten(
    tmp_path: Path,
) -> None:
    store = _store(
        tmp_path,
        baseline={
            "model3d-manifest": {
                "models": False,
                "animationClips": [{"name": "legacy_clip", "path": "v1/index.json"}],
            }
        },
    )
    stage = _stage_root(tmp_path / "protected-stage")
    historical_clip_bytes = b"legacy animation clip bytes"
    remote = {MODEL_BUNDLE_INDEX_PATH: historical_clip_bytes}
    attempted: list[tuple[str, str, bytes]] = []
    before_inventory = store.load()["inventory"]

    bundles = [_bundle("unrelated/model")]
    with pytest.raises(Model3DPublicationError, match="reserved index key"):
        publish_model3d_transaction(
            store,
            stage,
            "reserved-index-collision",
            bundles,
            generated_at="2026-11-15T00:00:00Z",
            target_digests=(_TARGET_A,),
            upload=lambda target, key, payload: (
                attempted.append((target, key, payload)) or remote.__setitem__(key, payload)
            ),
            authorized=True,
        )

    assert attempted == []
    assert remote[MODEL_BUNDLE_INDEX_PATH] == historical_clip_bytes
    assert store.load()["inventory"] == before_inventory
    assert "reserved-index-collision" not in store.load()["transactions"]
    assert not (stage / "active").exists()


def test_legacy_history_without_artifacts_fails_closed_on_index_namespace(
    tmp_path: Path,
) -> None:
    store = _store(
        tmp_path,
        baseline={"model3d-manifest": {"models": False, "animationClips": []}},
    )
    stage = _stage_root(tmp_path / "protected-stage")
    remote = {MODEL_BUNDLE_INDEX_PATH: b"legacy remote object"}
    calls: list[tuple[str, str, bytes]] = []

    bundles = [_bundle("unrelated/model")]
    with pytest.raises(Model3DPublicationError, match="may contain the reserved model3d index"):
        publish_model3d_transaction(
            store,
            stage,
            "incomplete-history-index-namespace",
            bundles,
            generated_at="2026-11-15T00:00:00Z",
            target_digests=(_TARGET_A,),
            upload=lambda target, key, payload: (
                calls.append((target, key, payload)) or remote.__setitem__(key, payload)
            ),
            authorized=True,
        )

    assert calls == []
    assert remote[MODEL_BUNDLE_INDEX_PATH] == b"legacy remote object"
    assert not (stage / "active").exists()


def test_missing_or_conflicting_animation_clip_paths_are_rejected(tmp_path: Path) -> None:
    store = _store(tmp_path)
    stage = tmp_path / "stage"
    calls: list[tuple[str, str, bytes]] = []
    missing = BundlePublication(
        bundle_path="motion/common",
        manifest=None,
        files={},
        animation_clips=[{"name": "idle", "path": "clips/idle.anim"}],
    )
    with pytest.raises(Model3DPublicationError, match="missing=.*clips/idle.anim"):
        _publish(store, stage, callback=lambda *args: calls.append(args), bundle=missing)

    conflicting = BundlePublication(
        bundle_path="motion/common",
        manifest=None,
        files={"clips/idle.anim": b"animation"},
        animation_clips=[
            {"name": "idle", "path": "clips/idle.anim"},
            {"name": "stand", "path": "clips/idle.anim"},
        ],
    )
    with pytest.raises(Model3DPublicationError, match="conflicts"):
        _publish(store, stage, callback=lambda *args: calls.append(args), bundle=conflicting)

    overlaps_model_manifest = _bundle(
        clips=({"name": "not-a-model-file", "path": "fbx/model.fbx"},)
    )
    with pytest.raises(Model3DPublicationError, match="conflict with manifest files"):
        _publish(
            store,
            stage,
            callback=lambda *args: calls.append(args),
            bundle=overlaps_model_manifest,
        )
    assert calls == []

    colliding = [_bundle("New/model"), _bundle("new/model")]
    with pytest.raises(Model3DPublicationError, match="case-colliding"):
        publish_model3d_transaction(
            store,
            stage,
            "case-collision",
            colliding,
            generated_at="2026-11-15T00:00:00Z",
            target_digests=(_TARGET_A,),
            upload=lambda *args: calls.append(args),
            authorized=True,
        )
    assert calls == []


def test_history_without_index_metadata_fails_closed_instead_of_dropping_bundles(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path, baseline={"old/bundle": {"revision": "v1"}})
    calls: list[tuple[str, str, bytes]] = []
    with pytest.raises(Model3DPublicationError, match="models boolean"):
        _publish(store, tmp_path / "stage", callback=lambda *args: calls.append(args))
    assert calls == []


def test_async_or_non_none_upload_callback_result_is_rejected(tmp_path: Path) -> None:
    store = _store(tmp_path)
    stage = tmp_path / "stage"
    with pytest.raises(Model3DPublicationError, match="return None"):
        _publish(store, stage, callback=lambda *_args: True)
    assert store.load()["transactions"][_TX]["target_progress"][_TARGET_A] == "failed"
    assert (stage / "active" / "intent.json").is_file()
