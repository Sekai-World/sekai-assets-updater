"""The publication seam: staged artifacts must match the evidence, and uploads are receipted."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

import updater.model3d_publication as publication
from updater.model3d_evidence import (
    BINDING_BYTES_ONLY,
    BINDING_DERIVED,
    BINDING_PAYLOAD_IDENTICAL,
    DIGEST_ORIGIN_POST_WRITE_READ,
    ENTRY_SERIALIZED_FILE,
    ORIGIN_EXTRACTION_READ,
    ROLE_DATA,
    ROLE_INDEX,
    ROLE_MANIFEST,
    EntryRecord,
    EvidenceCollector,
    FileObservation,
    Model3DEvidenceError,
    SnapshotRecord,
    sha256_hex,
    validate_evidence_document,
)
from updater.model3d_manifest import MODEL_BUNDLE_INDEX_PATH
from updater.model3d_publication import BundlePublication, publish_model3d_transaction
from updater.model3d_state import Model3DStateStore

TARGET_A = "a" * 64
TARGET_B = "b" * 64
BUNDLE = "new/model"
CLIP = b"animation-bytes"
AVATAR = b'{"avatar":true}'
MODEL = b"model-bytes"
TEXTURE = b"texture-bytes"
CLIP_KEY = f"{BUNDLE}/clips/new_idle.anim"
AVATAR_KEY = f"{BUNDLE}/fbx/avatar.json"
MODEL_KEY = f"{BUNDLE}/fbx/model.fbx"
TEXTURE_KEY = f"{BUNDLE}/fbx/skin.png"
MANIFEST_KEY = f"{BUNDLE}/fbx/manifest.json"


def _store(tmp_path: Path) -> Model3DStateStore:
    tmp_path.mkdir(parents=True, exist_ok=True)
    store = Model3DStateStore(tmp_path / "model3d-state.json")
    store.bootstrap(
        region="jp",
        baseline={"historical/model": {"models": True, "animationClips": []}},
        source={"kind": "test-trusted-snapshot", "reference": "fixture-1"},
        trusted=True,
        target_digests=[TARGET_A, TARGET_B],
    )
    return store


def _stage(path: Path) -> Path:
    path.mkdir(parents=True, mode=0o700)
    path.chmod(0o700)
    publication._fsync_directory(path.parent)
    return path


def _bundle(files: dict[str, bytes] | None = None) -> BundlePublication:
    manifest = {
        "schemaVersion": 1,
        "region": "jp",
        "bundlePath": BUNDLE,
        "model": {"path": "fbx/model.fbx", "format": "fbx-ascii"},
        "textures": ["fbx/skin.png"],
        "avatars": [{"path": "fbx/avatar.json", "format": "unity-typetree-json"}],
        "materials": [],
        "prefabs": [],
    }
    return BundlePublication(
        bundle_path=BUNDLE,
        manifest=manifest,
        files=files
        or {
            "clips/new_idle.anim": CLIP,
            "fbx/model.fbx": MODEL,
            "fbx/skin.png": TEXTURE,
            "fbx/avatar.json": AVATAR,
        },
        include_model=True,
        animation_clips=({"name": "new_idle", "path": "clips/new_idle.anim"},),
    )


def _collector(*, skip: str | None = None, extra: bool = False) -> EvidenceCollector:
    collector = EvidenceCollector(
        SnapshotRecord(
            sha256="a" * 64,
            size=10,
            origin=ORIGIN_EXTRACTION_READ,
            observation=FileObservation(10, 1, 2, 3),
            loader_name="unity-rs.load_unityfs_v8_snapshot",
            loader_version="0.8.0",
            budget={"maximum_total_objects": 1},
            usage={"objects": 2},
            unity_version="fixture-version",
        ),
        [EntryRecord(0, 5, ENTRY_SERIALIZED_FILE, file_index=0)],
    )
    for path_id, (key, payload, type_name, class_id) in enumerate(
        ((CLIP_KEY, CLIP, "AnimationClip", 74), (AVATAR_KEY, AVATAR, "Avatar", 90))
    ):
        collector.record_object(
            path=key,
            file_index=0,
            path_id=path_id,
            class_id=class_id,
            unity_type=type_name,
            native_json=payload,
            payload=payload,
            transform_id="fixture",
            transform_version="0",
        )
        if key != skip:
            collector.record_output(
                key=key,
                role=ROLE_DATA,
                payload=payload,
                binding=BINDING_PAYLOAD_IDENTICAL,
                source_path=key,
            )
    for key, payload in ((MODEL_KEY, MODEL), (TEXTURE_KEY, TEXTURE)):
        if key != skip:
            collector.record_output(
                key=key,
                role=ROLE_DATA,
                payload=payload,
                binding=BINDING_BYTES_ONLY,
                digest_origin=DIGEST_ORIGIN_POST_WRITE_READ,
            )
    if extra:
        collector.record_output(
            key=f"{BUNDLE}/fbx/unpublished.bin",
            role=ROLE_DATA,
            payload=b"x",
            binding=BINDING_BYTES_ONLY,
            digest_origin=DIGEST_ORIGIN_POST_WRITE_READ,
        )
    return collector


def _publish(
    tmp_path: Path,
    evidence: EvidenceCollector | None,
    upload: Any,
    *,
    bundle: BundlePublication | None = None,
) -> Path:
    stage = _stage(tmp_path / "stage")
    publish_model3d_transaction(
        _store(tmp_path),
        stage,
        "publication-1",
        [bundle or _bundle()],
        generated_at="2026-11-15T00:00:00Z",
        target_digests=(TARGET_A, TARGET_B),
        upload=upload,
        authorized=True,
        evidence=evidence,
    )
    return stage


def test_evidence_covers_every_staged_artifact_and_every_upload(tmp_path: Path) -> None:
    evidence = _collector()
    uploads: list[tuple[str, str, bytes]] = []
    _publish(
        tmp_path, evidence, lambda target, key, payload: uploads.append((target, key, payload))
    )

    document = evidence.to_document()
    validate_evidence_document(document)
    outputs = {output["key"]: output for output in document["outputs"]}
    assert set(outputs) == {
        CLIP_KEY,
        AVATAR_KEY,
        MODEL_KEY,
        TEXTURE_KEY,
        MANIFEST_KEY,
        MODEL_BUNDLE_INDEX_PATH,
    }
    assert outputs[MANIFEST_KEY]["role"] == ROLE_MANIFEST
    assert outputs[MANIFEST_KEY]["binding"] == BINDING_DERIVED
    assert outputs[MANIFEST_KEY]["inputs"] == [AVATAR_KEY, MODEL_KEY, TEXTURE_KEY]
    assert outputs[MODEL_BUNDLE_INDEX_PATH]["role"] == ROLE_INDEX
    assert outputs[MODEL_BUNDLE_INDEX_PATH]["inputs"] == []
    # The receipts are exactly the bytes handed to each target's writer, in order.
    assert [
        (write["target_digest"], write["key"], write["sha256"]) for write in document["writes"]
    ] == [(target, key, sha256_hex(payload)) for target, key, payload in uploads]
    assert len(uploads) == 12
    assert {write["outcome"] for write in document["writes"]} == {"returned"}
    assert document["coverage"] == {"proven": False}


@pytest.mark.parametrize(
    "evidence",
    [
        pytest.param(_collector(skip=CLIP_KEY), id="missing-data-row"),
        pytest.param(_collector(skip=MODEL_KEY), id="missing-bytes-only-row"),
        pytest.param(_collector(extra=True), id="row-for-an-unpublished-key"),
    ],
)
def test_mismatching_evidence_fails_before_anything_is_staged_or_uploaded(
    tmp_path: Path, evidence: EvidenceCollector
) -> None:
    uploads: list[str] = []
    with pytest.raises(Model3DEvidenceError, match="do not match"):
        _publish(tmp_path, evidence, lambda *_args: uploads.append("called"))
    assert uploads == []
    assert not os.path.lexists(tmp_path / "stage" / "active")
    assert not os.path.lexists(tmp_path / "stage" / "preparing")
    assert _store_transactions(tmp_path) == {}


def test_staged_bytes_that_differ_from_the_evidence_fail_before_staging(tmp_path: Path) -> None:
    evidence = _collector()
    changed = _bundle(
        {
            "clips/new_idle.anim": CLIP[:-1] + b"X",
            "fbx/model.fbx": MODEL,
            "fbx/skin.png": TEXTURE,
            "fbx/avatar.json": AVATAR,
        }
    )
    with pytest.raises(Model3DEvidenceError, match="differ from the recorded evidence"):
        _publish(tmp_path, evidence, lambda *_args: None, bundle=changed)
    assert not os.path.lexists(tmp_path / "stage" / "active")
    assert _store_transactions(tmp_path) == {}


def test_a_failing_writer_is_receipted_as_raised_and_the_error_propagates(
    tmp_path: Path,
) -> None:
    evidence = _collector()

    def failing(_target: str, key: str, _payload: bytes) -> None:
        if key == MANIFEST_KEY:
            raise OSError("remote refused")

    with pytest.raises(OSError, match="remote refused"):
        _publish(tmp_path, evidence, failing)
    writes = evidence.to_document()["writes"]
    assert [write["outcome"] for write in writes][-1] == "raised"
    assert writes[-1]["key"] == MANIFEST_KEY
    assert {write["outcome"] for write in writes[:-1]} == {"returned"}


def test_an_asynchronous_writer_is_receipted_as_raised_not_returned(tmp_path: Path) -> None:
    evidence = _collector()

    async def asynchronous(_target: str, _key: str, _payload: bytes) -> None:
        return None

    with pytest.raises(Model3DEvidenceError, match="return None"):
        _publish(tmp_path, evidence, asynchronous)
    writes = evidence.to_document()["writes"]
    assert [write["outcome"] for write in writes] == ["raised"]


def test_a_collector_describes_one_attempt_and_cannot_be_reused(tmp_path: Path) -> None:
    evidence = _collector()
    _publish(tmp_path / "first", evidence, lambda *_args: None)
    with pytest.raises(Model3DEvidenceError):
        _publish(tmp_path / "second", evidence, lambda *_args: None)


def test_without_evidence_publication_is_unchanged(tmp_path: Path) -> None:
    uploads: list[str] = []
    _publish(tmp_path, None, lambda _target, key, _payload: uploads.append(key))
    assert uploads.count(MODEL_BUNDLE_INDEX_PATH) == 2
    assert len(uploads) == 12


def _store_transactions(tmp_path: Path) -> dict[str, Any]:
    return Model3DStateStore(tmp_path / "model3d-state.json").load()["transactions"]
