from __future__ import annotations

import json
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from updater.extract import sync_worker
from updater.model3d_manifest import (
    MODEL_BUNDLE_INDEX_PATH,
    build_model_bundle_index,
    build_model_bundle_manifest,
    validate_model_bundle_index,
    validate_model_bundle_manifest,
)
from updater.model3d_producer import produce_bundle_publication_candidate
from updater.model3d_publication import (
    BundlePublication,
    publish_model3d_transaction,
    resume_model3d_transaction,
)
from updater.model3d_state import Model3DStateStore
from updater.unity_rs_adapter import FbxPayload, ModelFilePayload

_CONTAINER_BASE = "assets/sekai/assetbundle/resources/ondemand"
_HISTORY_BUNDLE = "archive/legacy"
_MODEL_BUNDLE = "models/char/hero"
_ANIMATION_BUNDLE = "models/event/dance"
_TARGETS = ("a" * 64, "b" * 64)
_GENERATED_AT = "2026-11-15T00:00:00Z"
_OLD_HERO_FILES = {
    "fbx/model.fbx": b"old hero model",
    "fbx/skin.png": b"old hero texture",
    "fbx/avatar.fbx": b'{"m_Name":"old hero avatar"}',
    "materials/body.mat": b'{"m_Name":"old hero material"}',
    "clips/idle.anim": b'{"m_Name":"old hero idle"}',
}


class _UnityObject:
    def __init__(
        self,
        class_id: int,
        path_id: int,
        unity_type: str,
        tree: dict[str, object],
    ) -> None:
        self.class_id = class_id
        self.path_id = path_id
        self.file_index = 0
        self.type = SimpleNamespace(name=unity_type)
        self._tree = tree

    def read_typetree(self) -> dict[str, object]:
        return self._tree


class _UnityFile:
    def __init__(self, container: dict[str, _UnityObject]) -> None:
        self.container = container
        self.objects = list(container.values())


def _container_path(path: str) -> str:
    return f"{_CONTAINER_BASE}/{path}"


def _json_bytes(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )


def _baseline() -> dict[str, dict[str, object]]:
    return {
        _HISTORY_BUNDLE: {
            "models": True,
            "animationClips": [{"name": "legacy_idle", "path": "clips/old_idle.anim"}],
        },
        _MODEL_BUNDLE: {
            "models": True,
            "animationClips": [{"name": "old_hero_idle", "path": "clips/idle.anim"}],
        },
    }


def _initial_remote_files() -> dict[str, bytes]:
    history_manifest = build_model_bundle_manifest(region="jp", bundle_path=_HISTORY_BUNDLE)
    hero_manifest = build_model_bundle_manifest(
        region="jp",
        bundle_path=_MODEL_BUNDLE,
        textures=("fbx/skin.png",),
        avatars=("fbx/avatar.fbx",),
        materials=("materials/body.mat",),
    )
    files = {
        f"{_HISTORY_BUNDLE}/fbx/model.fbx": b"trusted legacy model",
        f"{_HISTORY_BUNDLE}/clips/old_idle.anim": b"trusted legacy animation",
        f"{_HISTORY_BUNDLE}/fbx/manifest.json": _json_bytes(history_manifest),
        f"{_MODEL_BUNDLE}/fbx/manifest.json": _json_bytes(hero_manifest),
    }
    files.update({f"{_MODEL_BUNDLE}/{path}": data for path, data in _OLD_HERO_FILES.items()})
    initial_index = build_model_bundle_index(
        region="jp",
        generated_at=_GENERATED_AT,
        model_bundle_paths=(_HISTORY_BUNDLE, _MODEL_BUNDLE),
        animation_clips=(
            {
                "bundlePath": _HISTORY_BUNDLE,
                "name": "legacy_idle",
                "path": "clips/old_idle.anim",
            },
            {
                "bundlePath": _MODEL_BUNDLE,
                "name": "old_hero_idle",
                "path": "clips/idle.anim",
            },
        ),
    )
    files[MODEL_BUNDLE_INDEX_PATH] = _json_bytes(initial_index)
    return files


def _expected_categories() -> dict[str, dict[str, object]]:
    return {
        _HISTORY_BUNDLE: {
            "textures": [],
            "avatars": [],
            "materials": [],
            "prefabs": [],
        },
        _MODEL_BUNDLE: {
            "textures": ["fbx/skin.png"],
            "avatars": [{"path": "fbx/avatar.fbx", "format": "unity-typetree-json"}],
            "materials": [{"path": "materials/body.mat", "format": "unity-typetree-json"}],
            "prefabs": [],
        },
    }


def _assert_storage_contracts(
    storages: dict[str, dict[str, bytes]],
    expected_files: dict[str, bytes],
    expected_models: set[str],
    expected_animations: set[str],
) -> None:
    for storage in storages.values():
        assert MODEL_BUNDLE_INDEX_PATH in storage
        index = json.loads(storage[MODEL_BUNDLE_INDEX_PATH])
        validate_model_bundle_index(index)
        model_entries = index["models"]
        animation_entries = index["animations"]
        assert {entry["bundlePath"] for entry in model_entries} == expected_models
        assert {entry["bundlePath"] for entry in animation_entries} == expected_animations

        for model_entry in model_entries:
            bundle_path = model_entry["bundlePath"]
            manifest_key = f"{bundle_path}/fbx/manifest.json"
            assert manifest_key in storage
            manifest = json.loads(storage[manifest_key])
            validate_model_bundle_manifest(manifest)
            assert manifest["bundlePath"] == bundle_path
            assert manifest["model"]["path"] == "fbx/model.fbx"
            assert manifest["textures"] == _expected_categories()[bundle_path]["textures"]
            assert manifest["avatars"] == _expected_categories()[bundle_path]["avatars"]
            assert manifest["materials"] == _expected_categories()[bundle_path]["materials"]
            assert manifest["prefabs"] == _expected_categories()[bundle_path]["prefabs"]

            references: list[str] = [manifest["model"]["path"]]
            references.extend(manifest["textures"])
            for category in ("avatars", "materials", "prefabs"):
                references.extend(item["path"] for item in manifest[category])
            for relative_path in references:
                remote_key = f"{bundle_path}/{relative_path}"
                assert remote_key in storage, f"{remote_key} referenced by {manifest_key} is absent"
                assert remote_key in expected_files
                assert storage[remote_key] == expected_files[remote_key]

        for animation_entry in animation_entries:
            bundle_path = animation_entry["bundlePath"]
            for clip in animation_entry["clips"]:
                remote_key = f"{bundle_path}/{clip['path']}"
                assert remote_key in storage, f"{remote_key} referenced by index is absent"
                assert remote_key in expected_files
                assert storage[remote_key] == expected_files[remote_key]


def _mixed_unity_file() -> _UnityFile:
    bundle = _MODEL_BUNDLE
    return _UnityFile(
        {
            _container_path(f"{bundle}/fbx/avatar.fbx"): _UnityObject(
                90, 101, "Avatar", {"m_Name": "new hero avatar"}
            ),
            _container_path(f"{bundle}/materials/body.mat"): _UnityObject(
                21, 102, "Material", {"m_Name": "new hero material"}
            ),
            _container_path(f"{bundle}/clips/idle.anim"): _UnityObject(
                74, 103, "AnimationClip", {"m_Name": "hero_idle"}
            ),
        }
    )


def _pure_animation_unity_file() -> _UnityFile:
    bundle = _ANIMATION_BUNDLE
    return _UnityFile(
        {
            _container_path(f"{bundle}/clips/intro.anim"): _UnityObject(
                74, 201, "AnimationClip", {"m_Name": "dance_intro"}
            ),
        }
    )


def _extract_candidate(
    bundle_name: str,
    input_path: str,
    extracted_root: Path,
    unity_file: _UnityFile,
    final_fbx: FbxPayload | None,
) -> tuple[BundlePublication, dict[str, bytes], sync_worker.Model3DExtractionFacts]:
    result = sync_worker._extract_bundle_files_sync(
        input_path,
        {"bundleName": bundle_name, "_enable_model3d_fbx_export": True},
        extracted_root.as_posix(),
        "2022.3",
        ("png",),
        collect_model3d_facts=True,
    )
    exported, audio_jobs, video_jobs, facts = result
    assert audio_jobs == []
    assert video_jobs == []
    assert all(Path(path).is_file() for path in exported)

    result = produce_bundle_publication_candidate(
        extracted_root=extracted_root,
        bundle_name=bundle_name,
        region="jp",
        facts=facts,
        final_upload_paths=exported,
    )
    assert result.candidate is not None
    candidate = result.candidate
    extracted_bytes = {
        relative_path: (extracted_root / bundle_name / relative_path).read_bytes()
        for relative_path in candidate.files
    }
    assert candidate.files == extracted_bytes
    if final_fbx is None:
        assert candidate.manifest is None
        assert candidate.include_model is False
    else:
        assert candidate.manifest is not None
        assert candidate.include_model is True
    return candidate, extracted_bytes, facts


def _prepare_stage(path: Path) -> None:
    path.mkdir(mode=0o700)
    path.chmod(stat.S_IRWXU)
    from updater.model3d_publication import _fsync_directory

    _fsync_directory(path.parent)


def test_model3d_extract_produce_publish_resume_and_incremental_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    extracted_root = tmp_path / "extracted"
    extracted_root.mkdir()
    mixed_unity = _mixed_unity_file()
    animation_unity = _pure_animation_unity_file()
    fixtures = {"hero.bundle": mixed_unity, "dance.bundle": animation_unity}
    fbx_payload = FbxPayload(
        b"new hero model bytes",
        (ModelFilePayload("skin.png", b"new hero texture bytes"),),
        (),
    )

    monkeypatch.setattr(
        sync_worker,
        "_load_unity_bundle",
        lambda path, _version: fixtures[Path(path).name],
    )
    monkeypatch.setattr(
        sync_worker,
        "_has_mesh_scene",
        lambda unity_file: unity_file is mixed_unity,
    )
    monkeypatch.setattr(
        sync_worker,
        "_read_fbx_with_textures",
        lambda *_args, **_kwargs: fbx_payload,
    )

    mixed_candidate, mixed_extracted, mixed_facts = _extract_candidate(
        _MODEL_BUNDLE, "hero.bundle", extracted_root, mixed_unity, fbx_payload
    )
    records_by_type = {record.unity_type: record.path for record in mixed_facts.object_records}
    assert records_by_type == {
        "Avatar": f"{_MODEL_BUNDLE}/fbx/avatar.fbx",
        "Material": f"{_MODEL_BUNDLE}/materials/body.mat",
        "AnimationClip": f"{_MODEL_BUNDLE}/clips/idle.anim",
    }
    assert mixed_facts.textures == (f"{_MODEL_BUNDLE}/fbx/skin.png",)
    assert mixed_candidate.manifest is not None
    assert mixed_candidate.manifest["avatars"] == [
        {"path": "fbx/avatar.fbx", "format": "unity-typetree-json"}
    ]
    assert mixed_candidate.manifest["materials"] == [
        {"path": "materials/body.mat", "format": "unity-typetree-json"}
    ]
    assert mixed_candidate.manifest["textures"] == ["fbx/skin.png"]
    assert set(mixed_candidate.files) == {
        "fbx/model.fbx",
        "fbx/skin.png",
        "fbx/avatar.fbx",
        "materials/body.mat",
        "clips/idle.anim",
    }
    assert mixed_extracted["fbx/model.fbx"] == b"new hero model bytes"
    assert mixed_extracted["fbx/skin.png"] == b"new hero texture bytes"

    animation_candidate, animation_extracted, animation_facts = _extract_candidate(
        _ANIMATION_BUNDLE, "dance.bundle", extracted_root, animation_unity, None
    )
    assert animation_facts.fbx_exports[0].status == "not_attempted"
    assert animation_candidate.manifest is None
    assert animation_candidate.files == {
        "clips/intro.anim": animation_extracted["clips/intro.anim"]
    }
    assert animation_candidate.animation_clips == (
        {"name": "dance_intro", "path": "clips/intro.anim"},
    )

    store = Model3DStateStore(tmp_path / "state" / "model3d-state.json")
    store.path.parent.mkdir()
    baseline = _baseline()
    store.bootstrap(
        region="jp",
        baseline=baseline,
        source={"kind": "trusted-integration-fixture", "reference": "seed-v1"},
        trusted=True,
        target_digests=_TARGETS,
    )
    assert store.load()["baseline"]["trusted"] is True

    initial_files = _initial_remote_files()
    storages = {target: dict(initial_files) for target in _TARGETS}
    expected_files = dict(initial_files)
    _assert_storage_contracts(
        storages,
        expected_files,
        {_HISTORY_BUNDLE, _MODEL_BUNDLE},
        {_HISTORY_BUNDLE, _MODEL_BUNDLE},
    )

    mixed_remote_files = {
        f"{_MODEL_BUNDLE}/{path}": payload for path, payload in mixed_candidate.files.items()
    }
    changed_keys = {
        key for key, payload in mixed_remote_files.items() if initial_files[key] != payload
    }
    assert changed_keys
    assert all(
        storages[target][key] == initial_files[key] for target in _TARGETS for key in changed_keys
    )

    stage = tmp_path / "protected-stage"
    _prepare_stage(stage)
    first_transaction_id = "integration-model-update"
    first_calls: list[tuple[str, str, bytes]] = []
    injected_failures = 0

    def fail_once_after_index_write(target: str, key: str, payload: bytes) -> None:
        nonlocal injected_failures
        assert store.lock_path != store.publication_lease_path
        assert store.lock_path.name == ".model3d-state.json.lock"
        assert store.publication_lease_path.name == ".model3d-state.json.publication.lock"
        assert store.lock_path.is_file()
        assert store.publication_lease_path.is_file()
        assert (stage / "active" / "intent.json").is_file()
        # This state read takes the state lock while publication holds its independent lease.
        state = store.load()
        assert state["transactions"][first_transaction_id]["status"] == "pending"
        first_calls.append((target, key, payload))
        storages[target][key] = payload
        if target == _TARGETS[1] and key == MODEL_BUNDLE_INDEX_PATH and injected_failures == 0:
            injected_failures += 1
            raise OSError("single injected write acknowledgement failure")

    with pytest.raises(OSError, match="single injected write acknowledgement failure"):
        publish_model3d_transaction(
            store,
            stage,
            first_transaction_id,
            [mixed_candidate],
            generated_at=_GENERATED_AT,
            target_digests=_TARGETS,
            upload=fail_once_after_index_write,
            authorized=True,
        )

    assert injected_failures == 1
    pending = store.load()
    assert pending["transactions"][first_transaction_id]["status"] == "pending"
    assert pending["transactions"][first_transaction_id]["target_progress"] == {
        _TARGETS[0]: "succeeded",
        _TARGETS[1]: "failed",
    }
    assert pending["inventory"] == baseline
    assert (stage / "active" / "intent.json").is_file()
    for target in _TARGETS:
        for key, payload in mixed_remote_files.items():
            assert storages[target][key] == payload
    assert (
        storages[_TARGETS[0]][MODEL_BUNDLE_INDEX_PATH]
        == storages[_TARGETS[1]][MODEL_BUNDLE_INDEX_PATH]
    )

    replayed: list[tuple[str, str, bytes]] = []

    def resume_upload(target: str, key: str, payload: bytes) -> None:
        assert store.lock_path != store.publication_lease_path
        state = store.load()
        assert state["transactions"][first_transaction_id]["status"] == "pending"
        replayed.append((target, key, payload))
        storages[target][key] = payload

    result = resume_model3d_transaction(
        store,
        stage,
        first_transaction_id,
        target_digests=_TARGETS,
        upload=resume_upload,
        authorized=True,
    )
    assert result.status == "completed"
    failed_target_calls = [
        (key, payload) for target, key, payload in first_calls if target == _TARGETS[1]
    ]
    assert [(key, payload) for target, key, payload in replayed] == failed_target_calls
    assert {target for target, _key, _payload in replayed} == {_TARGETS[1]}
    assert not (stage / "active").exists()

    expected_files.update(mixed_remote_files)
    for target in _TARGETS:
        manifest_key = f"{_MODEL_BUNDLE}/fbx/manifest.json"
        assert json.loads(storages[target][manifest_key]) == mixed_candidate.manifest
        for path, payload in mixed_candidate.files.items():
            remote_key = f"{_MODEL_BUNDLE}/{path}"
            assert storages[target][remote_key] == payload
            assert payload != _OLD_HERO_FILES[path]
    completed = store.load()
    assert completed["baseline"]["inventory"] == baseline
    assert completed["inventory"][_HISTORY_BUNDLE] == baseline[_HISTORY_BUNDLE]
    assert completed["inventory"][_MODEL_BUNDLE]["models"] is True
    _assert_storage_contracts(
        storages,
        expected_files,
        {_HISTORY_BUNDLE, _MODEL_BUNDLE},
        {_HISTORY_BUNDLE, _MODEL_BUNDLE},
    )

    second_transaction_id = "integration-pure-animation-increment"
    second_result = publish_model3d_transaction(
        store,
        stage,
        second_transaction_id,
        [animation_candidate],
        generated_at=_GENERATED_AT,
        target_digests=_TARGETS,
        upload=lambda target, key, payload: storages[target].__setitem__(key, payload),
        authorized=True,
    )
    assert second_result.status == "completed"
    pure_animation_key = f"{_ANIMATION_BUNDLE}/clips/intro.anim"
    expected_files[pure_animation_key] = animation_candidate.files["clips/intro.anim"]
    for target in _TARGETS:
        assert storages[target][pure_animation_key] == animation_candidate.files["clips/intro.anim"]
    final_state = store.load()
    assert set(final_state["inventory"]) == {_HISTORY_BUNDLE, _MODEL_BUNDLE, _ANIMATION_BUNDLE}
    assert final_state["inventory"][_HISTORY_BUNDLE] == baseline[_HISTORY_BUNDLE]
    assert final_state["inventory"][_MODEL_BUNDLE]["models"] is True
    assert final_state["inventory"][_ANIMATION_BUNDLE]["models"] is False
    assert final_state["baseline"]["inventory"] == baseline
    _assert_storage_contracts(
        storages,
        expected_files,
        {_HISTORY_BUNDLE, _MODEL_BUNDLE},
        {_HISTORY_BUNDLE, _MODEL_BUNDLE, _ANIMATION_BUNDLE},
    )
