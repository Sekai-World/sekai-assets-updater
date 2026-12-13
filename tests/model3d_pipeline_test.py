from __future__ import annotations

import asyncio
import contextlib
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from anyio import Path as AnyPath

from updater import model3d_pipeline as model3d_pipeline_module
from updater import model3d_publication, pipeline
from updater import model3d_rclone as model3d_rclone_module
from updater.cli import configuration, entry, runner
from updater.extract.sync_worker import FbxExportFact, Model3DExtractionFacts
from updater.extract.unity_objects import AnimationClipCoverage, UnityObjectFact
from updater.model3d_evidence import (
    BINDING_BYTES_ONLY,
    DIGEST_ORIGIN_POST_WRITE_READ,
    ENTRY_SERIALIZED_FILE,
    ORIGIN_EXTRACTION_READ,
    ROLE_DATA,
    EntryRecord,
    EvidenceCollector,
    FileObservation,
    Model3DEvidenceError,
    SnapshotRecord,
)
from updater.model3d_manifest import MODEL_BUNDLE_INDEX_PATH, UNITY_TYPETREE_FORMAT
from updater.model3d_pipeline import (
    Model3DPipelineError,
    _resolve_targets,
    publish_model3d_candidate,
    recover_model3d_publication,
    require_proven_animation_coverage,
)
from updater.model3d_producer import (
    Model3DProducerResult,
    produce_bundle_publication_candidate,
)
from updater.model3d_publication import (
    BundlePublication,
    Model3DPublicationError,
    _fsync_directory,
)
from updater.model3d_rclone import (
    Model3DRcloneError,
    OwnerNamespaceAttestation,
    RcloneExactKeyWriter,
)
from updater.model3d_state import Model3DStateStore
from updater.pipeline import PipelineArtifact

_TEST_TEMP_BASE = Path(__file__).resolve().parents[1] / ".pytest-model3d-tmp"


@pytest.fixture(scope="module")
def _private_temp_base() -> Iterator[Path]:
    """One private base directory below the checkout, removed after the module.

    The rclone writer rejects any temp root, binary or config path that has a
    group- or world-writable ancestor. pytest's default base lives under ``/tmp``,
    which is mode 1777 on Linux (and so on CI runners), so tests that reach the
    real writer must not use it.
    """
    _TEST_TEMP_BASE.mkdir(mode=0o700, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix="run-", dir=_TEST_TEMP_BASE))
    yield base
    shutil.rmtree(base, ignore_errors=True)
    with contextlib.suppress(OSError):
        _TEST_TEMP_BASE.rmdir()


@pytest.fixture
def private_tmp_path(_private_temp_base: Path) -> Path:
    """A per-test directory whose ancestors the rclone writer accepts."""
    return Path(tempfile.mkdtemp(prefix="t-", dir=_private_temp_base))


@pytest.fixture
def hermetic_rclone_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drop the host's ``RCLONE_*`` and cloud variables, which the writer refuses.

    Hosted CI runners export some (for example ``AZURE_EXTENSION_DIR``).
    """
    for name in list(os.environ):
        upper = name.upper()
        if upper.startswith("RCLONE_") or upper.startswith(
            model3d_rclone_module._CLOUD_ENV_PREFIXES
        ):
            monkeypatch.delenv(name)


_HISTORY = "archive/trusted"
_MODEL = "models/character/hero"
_ANIMATION = "models/event/dance"
_PURE_MODEL = "models/character/pure"


def _baseline() -> dict[str, dict[str, object]]:
    return {
        _HISTORY: {
            "models": True,
            "animationClips": [{"name": "old", "path": "clips/old.anim"}],
        }
    }


def _config(tmp_path: Path, *, target_count: int = 2) -> SimpleNamespace:
    state_dir = tmp_path / "private-state"
    state_dir.mkdir()
    staging_root = tmp_path / "private-staging"
    staging_root.mkdir(mode=0o700)
    staging_root.chmod(0o700)
    _fsync_directory(staging_root.parent)
    storages: list[dict[str, Any]] = []
    for index in range(target_count):
        root = tmp_path / f"target-{index}"
        root.mkdir()
        storages.append(
            {
                "type": "normal",
                "backend": "opendal",
                "scheme": "fs",
                "prefix": "",
                "options": {"root": root.as_posix()},
            }
        )
    return SimpleNamespace(
        ENABLE_MODEL3D_PUBLICATION=True,
        MODEL3D_PUBLICATION_AUTHORIZED=True,
        MODEL3D_SINGLE_WRITER_CONFIRMED=True,
        MODEL3D_STATE_PATH=(state_dir / "model3d-state.json").as_posix(),
        MODEL3D_STAGING_ROOT=staging_root.as_posix(),
        MODEL3D_BOOTSTRAP={
            "trusted": True,
            "source": {"kind": "operator-verified-test-fixture", "reference": "fixture-v1"},
            "inventory": _baseline(),
        },
        REGION="jp",
        UPDATER_MODE="assets",
        DL_LIST_CACHE_PATH=(state_dir / "dl-list.json").as_posix(),
        ASSET_BUNDLE_INFO_CACHE_PATH=(state_dir / "asset-bundle-info.json").as_posix(),
        GAME_VERSION_JSON_CACHE_PATH=(state_dir / "version.json").as_posix(),
        ASSET_REMOTE_STORAGE=storages,
        MAX_CONCURRENCY_UPLOADS=1,
    )


def _rclone_storage(
    root: Path,
    *,
    remote_name: str = "target",
    container: str = "bucket",
    prefix: str = "model3d",
    secret_access_key: str = "test-secret-key",
) -> dict[str, Any]:
    target_root = root / f"rclone-{remote_name}"
    target_root.mkdir(parents=True, exist_ok=True)
    config_path = target_root / "rclone.conf"
    config_bytes = (
        f"[{remote_name}]\n"
        "type = s3\n"
        "provider = Other\n"
        "env_auth = false\n"
        "access_key_id = test-access-key\n"
        f"secret_access_key = {secret_access_key}\n"
        "region = us-east-1\n"
        "endpoint = https://s3.example.test\n"
        "encoding = Slash,InvalidUtf8,Dot\n"
        "directory_markers = false\n"
        "no_check_bucket = true\n"
        "force_path_style = true\n"
    ).encode()
    config_path.write_bytes(config_bytes)
    config_path.chmod(0o600)
    binary_path = target_root / "rclone-stub"
    binary_path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    binary_path.chmod(0o700)
    temp_root = target_root / "private-temp"
    temp_root.mkdir(mode=0o700)
    temp_root.chmod(0o700)
    attestation = OwnerNamespaceAttestation(
        authority="s3.example.test",
        container=container,
        prefix=prefix,
        backend="s3",
        attested_by="pipeline-test-owner",
        owner_attested=True,
    )
    remote_base = f"{remote_name}:{container}/{prefix}" if prefix else f"{remote_name}:{container}"
    return {
        "type": "normal",
        "backend": "model3d-rclone",
        "attestation": {
            "authority": attestation.authority,
            "container": attestation.container,
            "prefix": attestation.prefix,
            "backend": attestation.backend,
            "attested_by": attestation.attested_by,
            "owner_attested": attestation.owner_attested,
        },
        "binding": {
            "binary": binary_path.as_posix(),
            "binary_sha256": hashlib.sha256(binary_path.read_bytes()).hexdigest(),
            "config": config_path.as_posix(),
            "config_sha256": hashlib.sha256(config_bytes).hexdigest(),
            "temp_root": temp_root.as_posix(),
            "remote_name": remote_name,
            "remote_base": remote_base,
            "timeout_seconds": 1,
        },
    }


def _configure_rclone(config: SimpleNamespace, targets: list[dict[str, Any]]) -> None:
    config.ASSET_REMOTE_STORAGE = targets


def _inventory_artifacts(candidate) -> list[dict[str, object]]:
    artifacts = [
        {
            "role": "data",
            "key": f"{candidate.bundle_path}/{relative_path}",
            "size": len(payload),
            "sha256": hashlib.sha256(payload).hexdigest(),
        }
        for relative_path, payload in candidate.files.items()
    ]
    if candidate.manifest is not None:
        payload = json.dumps(
            candidate.manifest,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        artifacts.append(
            {
                "role": "manifest",
                "key": f"{candidate.bundle_path}/fbx/manifest.json",
                "size": len(payload),
                "sha256": hashlib.sha256(payload).hexdigest(),
            }
        )
    return artifacts


def _load_example_config():
    path = Path(__file__).resolve().parents[1] / "config.example.py"
    spec = importlib.util.spec_from_file_location("model3d_pipeline_example_config", path)
    assert spec is not None and spec.loader is not None
    config = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(config)
    return config


def _write_entry_config(tmp_path: Path, target: dict[str, Any]) -> tuple[Path, Path]:
    example_path = Path(__file__).resolve().parents[1] / "config.example.py"
    state_dir = tmp_path / "private-state"
    state_dir.mkdir(mode=0o700)
    staging_root = tmp_path / "private-staging"
    staging_root.mkdir(mode=0o700)
    overrides = {
        "ENABLE_MODEL3D_PUBLICATION": True,
        "MODEL3D_PUBLICATION_AUTHORIZED": True,
        "MODEL3D_SINGLE_WRITER_CONFIRMED": True,
        "MODEL3D_BOOTSTRAP": {
            "trusted": True,
            "source": {
                "kind": "operator-verified-test-fixture",
                "reference": "example-shape",
            },
            "inventory": _baseline(),
        },
        "ASSET_REMOTE_STORAGE": [target],
    }
    assignments = "\n".join(f"{name} = {value!r}" for name, value in overrides.items())
    path_assignments = "\n".join(
        f"{name} = Path({str(path)!r})"
        for name, path in (
            ("MODEL3D_STATE_PATH", state_dir / "model3d-state.json"),
            ("MODEL3D_STAGING_ROOT", staging_root),
            ("DL_LIST_CACHE_PATH", state_dir / "dl-list.json"),
            ("ASSET_BUNDLE_INFO_CACHE_PATH", state_dir / "asset-bundle-info.json"),
            ("GAME_VERSION_JSON_CACHE_PATH", state_dir / "version.json"),
        )
    )
    config_path = tmp_path / "entry-config.py"
    config_path.write_text(
        "import runpy\n"
        "globals().update(\n"
        f"    {{key: value for key, value in runpy.run_path({str(example_path)!r}).items() "
        "if not key.startswith('__')}\n"
        ")\n"
        f"{assignments}\n"
        f"{path_assignments}\n",
        encoding="utf-8",
    )
    config_path.chmod(0o600)
    return config_path, state_dir


def _candidate(
    root: Path,
    bundle_path: str,
    *,
    animation_only: bool = False,
    model_only: bool = False,
):
    exported: list[Path] = []
    records: list[UnityObjectFact] = []
    fbx_exports: tuple[FbxExportFact, ...]
    if animation_only:
        clip_path = f"{bundle_path}/clips/intro.anim"
        file_path = root / clip_path
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_bytes(b"animation-bytes")
        exported.append(file_path)
        records.append(
            UnityObjectFact(
                clip_path,
                "AnimationClip",
                (bundle_path, 74, 21),
                "dance_intro",
            )
        )
        fbx_exports = (FbxExportFact(bundle_path, "not_attempted"),)
    else:
        file_payloads = {
            "fbx/model.fbx": b"model-bytes",
            "fbx/skin.png": b"texture-bytes",
            "fbx/avatar.fbx": b'{"m_Name":"hero"}',
        }
        if not model_only:
            file_payloads["clips/idle.anim"] = b'{"m_Name":"idle"}'
        for relative, payload in file_payloads.items():
            file_path = root / bundle_path / relative
            file_path.parent.mkdir(parents=True, exist_ok=True)
            file_path.write_bytes(payload)
            exported.append(file_path)
        records.append(
            UnityObjectFact(
                f"{bundle_path}/fbx/avatar.fbx",
                "Avatar",
                (bundle_path, 90, 20),
            )
        )
        if not model_only:
            records.append(
                UnityObjectFact(
                    f"{bundle_path}/clips/idle.anim",
                    "AnimationClip",
                    (bundle_path, 74, 22),
                    "hero_idle",
                )
            )
        fbx_exports = (
            FbxExportFact(
                bundle_path,
                "written",
                model_path=f"{bundle_path}/fbx/model.fbx",
                texture_paths=(f"{bundle_path}/fbx/skin.png",),
            ),
        )
    facts = Model3DExtractionFacts(
        tuple(records),
        AnimationClipCoverage(
            "container_entries_only",
            len([record for record in records if record.unity_type == "AnimationClip"]),
            0,
            False,
            "test fixture covers container entries only",
        ),
        fbx_exports,
    )
    result = produce_bundle_publication_candidate(
        extracted_root=root.as_posix(),
        bundle_name=bundle_path,
        region="jp",
        facts=facts,
        final_upload_paths=exported,
    )
    assert result.candidate is not None
    assert not result.animation_clip_coverage_proven
    # The fixture below is used only by downstream publication tests, which
    # deliberately start after the extraction coverage gate. Model that gate
    # explicitly here; production still receives the producer's unproven result.
    downstream_result = Model3DProducerResult(
        result.candidate,
        True,
        "test-only simulated upstream complete-coverage gate",
    )
    assert downstream_result.animation_clip_coverage_proven
    assert downstream_result.candidate is not None
    return downstream_result.candidate, exported


def _artifact(root: Path, bundle_path: str, candidate, exported: list[Path]) -> PipelineArtifact:
    return PipelineArtifact(
        url="https://example.invalid/bundle",
        bundle={"bundleName": bundle_path},
        bundle_save_path=AnyPath((root / "bundle.bin").as_posix()),
        extracted_save_path=AnyPath(root.as_posix()),
        exported_list=[AnyPath(path.as_posix()) for path in exported],
        model3d_candidate=candidate,
    )


def test_opt_in_off_keeps_fact_collection_and_recovery_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    extracted_root = tmp_path / "extracted"
    extracted_root.mkdir()
    calls: list[bool] = []

    async def fake_extract(*_args, **kwargs):
        calls.append(kwargs.get("collect_model3d_facts", False))
        return []

    monkeypatch.setattr(pipeline, "get_bundle_cache_root", lambda *_args: None)
    monkeypatch.setattr(
        pipeline,
        "_prepare_extraction_destination",
        lambda *_args: AnyPath(extracted_root.as_posix()),
    )
    monkeypatch.setattr(pipeline, "extract_asset_bundle", fake_extract)
    config = SimpleNamespace(
        ENABLE_MODEL3D_PUBLICATION=False,
        UPDATER_MODE="assets",
        ASSET_LOCAL_EXTRACTED_DIR=None,
        UNITY_VERSION="2022.3.21f1",
    )
    artifact = PipelineArtifact(
        url="bundle-url",
        bundle={"bundleName": _MODEL},
        bundle_save_path=AnyPath((tmp_path / "bundle.bin").as_posix()),
    )

    asyncio.run(pipeline.extract_single_bundle(artifact, config))
    assert calls == [False]
    assert artifact.model3d_candidate is None
    assert asyncio.run(recover_model3d_publication(config)) is None


def test_flag_off_keeps_the_existing_generic_rclone_upload_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "extracted"
    root.mkdir()
    source = root / "ordinary.bin"
    source.write_bytes(b"legacy bytes")
    artifact = _artifact(root, "ordinary", None, [source])
    config = SimpleNamespace(
        ENABLE_MODEL3D_PUBLICATION=False,
        ASSET_REMOTE_STORAGE=[
            {
                "type": "normal",
                "base": "remote:assets/",
                "program": "rclone",
                "args": ["copy", "src", "dst"],
            }
        ],
        MAX_CONCURRENCY_UPLOADS=1,
    )
    calls: list[tuple[str, str, list[str]]] = []

    async def fake_upload(files, _root, remote_base, program, args, **_kwargs):
        calls.append((remote_base, program, list(args)))

    monkeypatch.setattr(pipeline, "upload_to_storage", fake_upload)
    asyncio.run(pipeline._upload_artifact_to_storages(artifact, config, "ordinary"))

    assert calls == [("remote:assets/", "rclone", ["copy", "src", "dst"])]


def test_fact_collection_is_required_and_unproven_coverage_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    extracted_root = tmp_path / "extracted"
    extracted_root.mkdir()
    calls: list[bool] = []
    facts = Model3DExtractionFacts(
        (),
        AnimationClipCoverage(
            "container_entries_only", 0, None, False, "non-container coverage unknown"
        ),
        (),
    )

    async def fake_extract(*_args, **kwargs):
        collect = kwargs.get("collect_model3d_facts", False)
        calls.append(collect)
        return ([], facts) if collect else []

    monkeypatch.setattr(pipeline, "get_bundle_cache_root", lambda *_args: None)
    monkeypatch.setattr(
        pipeline,
        "_prepare_extraction_destination",
        lambda *_args: AnyPath(extracted_root.as_posix()),
    )
    monkeypatch.setattr(pipeline, "extract_asset_bundle", fake_extract)
    config = SimpleNamespace(
        ENABLE_MODEL3D_PUBLICATION=True,
        UPDATER_MODE="assets",
        ASSET_LOCAL_EXTRACTED_DIR=None,
        UNITY_VERSION="2022.3.21f1",
        REGION="jp",
    )
    artifact = PipelineArtifact(
        url="bundle-url",
        bundle={"bundleName": _MODEL},
        bundle_save_path=AnyPath((tmp_path / "bundle.bin").as_posix()),
    )

    with pytest.raises(Model3DPipelineError, match="coverage is unproven"):
        asyncio.run(pipeline.extract_single_bundle(artifact, config))
    assert calls == [True]


def test_pipeline_passes_final_outputs_and_facts_to_producer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    extracted_root = tmp_path / "extracted"
    extracted_root.mkdir()
    output_paths = {
        f"{_MODEL}/fbx/model.fbx": b"model-bytes",
        f"{_MODEL}/clips/idle.anim": b"animation-bytes",
    }
    exported = []
    for relative, payload in output_paths.items():
        file_path = extracted_root / relative
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_bytes(payload)
        exported.append(AnyPath(file_path.as_posix()))
    facts = Model3DExtractionFacts(
        (
            UnityObjectFact(
                f"{_MODEL}/clips/idle.anim",
                "AnimationClip",
                (_MODEL, 74, 31),
                "hero_idle",
            ),
        ),
        AnimationClipCoverage(
            "container_entries_only", 1, 0, False, "container-only extraction coverage"
        ),
        (
            FbxExportFact(
                _MODEL,
                "written",
                model_path=f"{_MODEL}/fbx/model.fbx",
            ),
        ),
    )
    extraction_calls: list[bool] = []
    producer_inputs: dict[str, Any] = {}

    async def fake_extract(*_args, **kwargs):
        collect = kwargs.get("collect_model3d_facts", False)
        extraction_calls.append(collect)
        return (exported, facts) if collect else exported

    original_producer = pipeline.produce_bundle_publication_candidate

    def observe_producer(**kwargs):
        producer_inputs.update(kwargs)
        produced = original_producer(**kwargs)
        assert not produced.animation_clip_coverage_proven
        # This test checks output/fact hand-off and downstream attachment, not
        # the production coverage proof. Mock only the upstream gate result.
        return Model3DProducerResult(
            produced.candidate,
            True,
            "test-only simulated upstream complete-coverage gate",
        )

    monkeypatch.setattr(pipeline, "get_bundle_cache_root", lambda *_args: None)
    monkeypatch.setattr(
        pipeline,
        "_prepare_extraction_destination",
        lambda *_args: AnyPath(extracted_root.as_posix()),
    )
    monkeypatch.setattr(pipeline, "extract_asset_bundle", fake_extract)
    monkeypatch.setattr(pipeline, "produce_bundle_publication_candidate", observe_producer)
    config = SimpleNamespace(
        ENABLE_MODEL3D_PUBLICATION=True,
        UPDATER_MODE="assets",
        ASSET_LOCAL_EXTRACTED_DIR=None,
        UNITY_VERSION="2022.3.21f1",
        REGION="jp",
    )
    artifact = PipelineArtifact(
        url="bundle-url",
        bundle={"bundleName": _MODEL},
        bundle_save_path=AnyPath((tmp_path / "bundle.bin").as_posix()),
    )

    asyncio.run(pipeline.extract_single_bundle(artifact, config))

    assert extraction_calls == [True]
    assert producer_inputs["facts"] is facts
    assert {path.as_posix() for path in producer_inputs["final_upload_paths"]} == {
        path.as_posix() for path in artifact.exported_list or []
    }
    assert artifact.model3d_candidate is not None
    assert artifact.model3d_candidate.files == {
        key.removeprefix(f"{_MODEL}/"): value for key, value in output_paths.items()
    }


def test_model_animation_and_incremental_history_publish_through_transaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    root = tmp_path / "extracted"
    root.mkdir()
    mixed, mixed_files = _candidate(root, _MODEL)
    ordinary = root / "ordinary.txt"
    ordinary.write_bytes(b"ordinary asset")
    artifact = _artifact(root, _MODEL, mixed, [*mixed_files, ordinary])
    targets, target_digests = _resolve_targets(config)
    remote: dict[str, dict[str, bytes]] = {digest: {} for digest in target_digests}
    generic_uploads: list[str] = []
    publication_writes: list[tuple[str, str, bytes]] = []
    event_loop_thread = threading.get_ident()

    async def fake_generic_upload(files, _root, _storage, **_kwargs):
        generic_uploads.extend(Path(path.as_posix()).relative_to(root).as_posix() for path in files)

    def fake_transaction_upload(target, key: str, payload: bytes) -> None:
        assert threading.get_ident() != event_loop_thread
        publication_writes.append((target.digest, key, payload))
        remote[target.digest][key] = payload

    monkeypatch.setattr(model3d_pipeline_module, "upload_to_storage_opendal", fake_generic_upload)
    monkeypatch.setattr(
        "updater.model3d_pipeline._write_payload_to_target", fake_transaction_upload
    )

    asyncio.run(pipeline._upload_artifact_to_storages(artifact, config, _MODEL))

    assert generic_uploads == ["ordinary.txt", "ordinary.txt"]
    for digest in target_digests:
        writes = [(key, payload) for target, key, payload in publication_writes if target == digest]
        data_count = len(mixed.files)
        assert [key for key, _payload in writes[:data_count]] == [
            f"{_MODEL}/{path}" for path in sorted(mixed.files)
        ]
        assert writes[data_count][0] == f"{_MODEL}/fbx/manifest.json"
        assert writes[data_count + 1][0] == MODEL_BUNDLE_INDEX_PATH
        assert json.loads(remote[digest][MODEL_BUNDLE_INDEX_PATH])["models"] == [
            {"bundlePath": _HISTORY},
            {"bundlePath": _MODEL},
        ]
        assert f"{_MODEL}/fbx/manifest.json" in remote[digest]

    animation, _animation_files = _candidate(root, _ANIMATION, animation_only=True)
    asyncio.run(publish_model3d_candidate(config, animation))
    pure_model, _pure_model_files = _candidate(root, _PURE_MODEL, model_only=True)
    asyncio.run(publish_model3d_candidate(config, pure_model))
    state = Model3DStateStore(config.MODEL3D_STATE_PATH).load()
    assert set(state["inventory"]) == {_HISTORY, _MODEL, _ANIMATION, _PURE_MODEL}
    assert state["baseline"]["inventory"] == _baseline()
    for digest in target_digests:
        index = json.loads(remote[digest][MODEL_BUNDLE_INDEX_PATH])
        assert {item["bundlePath"] for item in index["models"]} == {
            _HISTORY,
            _MODEL,
            _PURE_MODEL,
        }
        assert {item["bundlePath"] for item in index["animations"]} == {
            _HISTORY,
            _MODEL,
            _ANIMATION,
        }
        assert f"{_ANIMATION}/clips/intro.anim" in remote[digest]
        assert f"{_ANIMATION}/fbx/manifest.json" not in remote[digest]
        assert f"{_PURE_MODEL}/fbx/manifest.json" in remote[digest]


def test_partial_target_failure_is_pending_and_zero_download_recovery_resumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    root = tmp_path / "extracted"
    root.mkdir()
    candidate, exported = _candidate(root, _MODEL)
    artifact = _artifact(root, _MODEL, candidate, exported)
    _targets, target_digests = _resolve_targets(config)
    remote: dict[str, dict[str, bytes]] = {digest: {} for digest in target_digests}
    calls: list[tuple[str, str]] = []
    failure_injected = False

    async def fake_generic_upload(*_args, **_kwargs):
        return None

    def flaky_transaction_upload(target, key: str, payload: bytes) -> None:
        nonlocal failure_injected
        calls.append((target.digest, key))
        remote[target.digest][key] = payload
        if (
            target.digest == target_digests[1]
            and key == MODEL_BUNDLE_INDEX_PATH
            and not failure_injected
        ):
            failure_injected = True
            raise OSError("injected target acknowledgement failure")

    monkeypatch.setattr(model3d_pipeline_module, "upload_to_storage_opendal", fake_generic_upload)
    monkeypatch.setattr(
        "updater.model3d_pipeline._write_payload_to_target", flaky_transaction_upload
    )
    failed: list[tuple[str, dict[str, str]]] = []
    asyncio.run(
        pipeline._upload_one_artifact(
            "pipeline",
            "upload_worker-0",
            artifact,
            config,
            failed,
            asyncio.Lock(),
        )
    )

    assert failure_injected
    assert len(failed) == 1
    state_store = Model3DStateStore(config.MODEL3D_STATE_PATH)
    pending = state_store.load()
    pending_id = next(
        key for key, value in pending["transactions"].items() if value["status"] == "pending"
    )
    assert pending["transactions"][pending_id]["target_progress"] == {
        target_digests[0]: "succeeded",
        target_digests[1]: "failed",
    }
    assert (Path(config.MODEL3D_STAGING_ROOT) / "active" / "intent.json").is_file()
    calls_before_recovery = list(calls)

    def successful_transaction_upload(target, key: str, payload: bytes) -> None:
        calls.append((target.digest, key))
        remote[target.digest][key] = payload

    monkeypatch.setattr(
        "updater.model3d_pipeline._write_payload_to_target", successful_transaction_upload
    )
    result = asyncio.run(recover_model3d_publication(config))

    assert result is not None and result.status == "completed"
    replayed = calls[len(calls_before_recovery) :]
    assert replayed
    assert {target for target, _key in replayed} == {target_digests[1]}
    assert state_store.load()["transactions"][pending_id]["status"] == "completed"
    assert not (Path(config.MODEL3D_STAGING_ROOT) / "active").exists()


def test_legacy_upload_recovers_pending_multi_target_candidate_before_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path, target_count=2)
    root = tmp_path / "extracted"
    root.mkdir()
    candidate, candidate_files = _candidate(root, _MODEL)
    targets, target_digests = _resolve_targets(config)
    remote: dict[str, dict[str, bytes]] = {digest: {} for digest in target_digests}
    writes: list[tuple[str, str]] = []
    failed_once = False

    def fail_target_b_index_once(target, key: str, payload: bytes) -> None:
        nonlocal failed_once
        writes.append((target.digest, key))
        if (
            target.digest == target_digests[1]
            and key == MODEL_BUNDLE_INDEX_PATH
            and not failed_once
        ):
            failed_once = True
            raise OSError("injected second-target acknowledgement failure")
        remote[target.digest][key] = payload

    monkeypatch.setattr(
        "updater.model3d_pipeline._write_payload_to_target", fail_target_b_index_once
    )
    with pytest.raises(OSError, match="second-target acknowledgement failure"):
        asyncio.run(publish_model3d_candidate(config, candidate))

    store = Model3DStateStore(config.MODEL3D_STATE_PATH)
    pending = store.load()
    pending_id = next(
        transaction_id
        for transaction_id, transaction in pending["transactions"].items()
        if transaction["status"] == "pending"
    )
    assert pending["transactions"][pending_id]["target_progress"] == {
        target_digests[0]: "succeeded",
        target_digests[1]: "failed",
    }
    assert remote[target_digests[0]][f"{_MODEL}/fbx/model.fbx"] == candidate.files["fbx/model.fbx"]
    writes_before_recovery = len(writes)

    legacy_key = f"{_MODEL}/fbx/model.fbx"
    legacy_file = root / legacy_key
    legacy_file.write_bytes(b"stale legacy overwrite")
    legacy_artifact = _artifact(root, "ordinary/non-3d", None, [legacy_file])
    legacy_uploader_calls: list[str] = []

    async def fake_generic_upload(files, *_args, **_kwargs):
        legacy_uploader_calls.extend(path.as_posix() for path in files)

    def successful_recovery_upload(target, key: str, payload: bytes) -> None:
        writes.append((target.digest, key))
        remote[target.digest][key] = payload

    monkeypatch.setattr(model3d_pipeline_module, "upload_to_storage_opendal", fake_generic_upload)
    monkeypatch.setattr(
        "updater.model3d_pipeline._write_payload_to_target", successful_recovery_upload
    )

    with pytest.raises(
        Model3DPipelineError,
        match="collides with a retained model3d key",
    ):
        asyncio.run(pipeline._upload_artifact_to_storages(legacy_artifact, config, "ordinary"))

    recovered_writes = writes[writes_before_recovery:]
    assert recovered_writes
    assert {target_digest for target_digest, _key in recovered_writes} == {target_digests[1]}
    assert legacy_uploader_calls == []
    completed = store.load()
    assert completed["transactions"][pending_id]["status"] == "completed"
    assert _MODEL in completed["inventory"]
    assert not (Path(config.MODEL3D_STAGING_ROOT) / "active").exists()
    for target_digest in target_digests:
        assert remote[target_digest][legacy_key] == candidate.files["fbx/model.fbx"]
        assert remote[target_digest][MODEL_BUNDLE_INDEX_PATH]


def test_missing_bootstrap_and_opaque_target_fail_closed(tmp_path: Path) -> None:
    config = _config(tmp_path, target_count=1)
    config.MODEL3D_BOOTSTRAP = None
    with pytest.raises(Model3DPipelineError, match="state is absent"):
        asyncio.run(recover_model3d_publication(config))

    opaque_root = tmp_path / "opaque"
    opaque_root.mkdir()
    opaque = _config(opaque_root, target_count=1)
    opaque.ASSET_REMOTE_STORAGE = [
        {
            "type": "normal",
            "base": "remote:assets/",
            "program": "rclone",
            "args": ["copy", "src", "dst"],
        }
    ]
    with pytest.raises(Model3DPipelineError, match="unknown or aliased identity"):
        asyncio.run(recover_model3d_publication(opaque))

    incomplete_history_root = tmp_path / "incomplete-history"
    incomplete_history_root.mkdir()
    incomplete_history = _config(incomplete_history_root, target_count=1)
    incomplete_history.MODEL3D_BOOTSTRAP["inventory"] = {_HISTORY: {"models": True}}
    with pytest.raises(Model3DPipelineError, match="lacks complete metadata"):
        asyncio.run(recover_model3d_publication(incomplete_history))


def test_rclone_target_aliases_do_not_establish_physical_identity(tmp_path: Path) -> None:
    config = _config(tmp_path, target_count=1)
    first = _rclone_storage(
        tmp_path / "target-one", remote_name="first-alias", container="same-bucket"
    )
    second = _rclone_storage(
        tmp_path / "target-two", remote_name="second-alias", container="same-bucket"
    )
    config.ASSET_REMOTE_STORAGE = [first, second]

    with pytest.raises(Model3DPipelineError, match="duplicate model3d targets"):
        _resolve_targets(config)


def test_rclone_alias_reuse_and_overlapping_s3_namespaces_are_rejected(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path, target_count=1)
    first = _rclone_storage(
        tmp_path / "target-one", remote_name="shared-alias", container="bucket-one"
    )
    second = _rclone_storage(
        tmp_path / "target-two", remote_name="shared-alias", container="bucket-two"
    )
    config.ASSET_REMOTE_STORAGE = [first, second]
    with pytest.raises(Model3DPipelineError, match="must not reuse a remote alias"):
        _resolve_targets(config)

    first = _rclone_storage(
        tmp_path / "target-three", remote_name="alias-three", container="same-bucket"
    )
    second = _rclone_storage(
        tmp_path / "target-four",
        remote_name="alias-four",
        container="same-bucket",
        prefix="model3d/nested",
    )
    config.ASSET_REMOTE_STORAGE = [first, second]
    with pytest.raises(Model3DPipelineError, match="namespaces must be disjoint"):
        _resolve_targets(config)


def test_model3d_rclone_cli_validation_and_entry_preflight_use_example_shape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path, state_dir = _write_entry_config(tmp_path, _rclone_storage(tmp_path / "target"))
    monkeypatch.setattr(configuration.shutil, "which", lambda _program: "/usr/bin/fake")
    monkeypatch.setattr(configuration, "config", None)
    monkeypatch.delitem(sys.modules, "config", raising=False)
    monkeypatch.setattr(sys, "argv", ["updater", "--config", str(config_path)])

    validated_configs: list[Any] = []
    validate_config = entry.validate_config

    def record_validation(config: Any, mode: str = "assets") -> None:
        validated_configs.append(config)
        validate_config(config, mode=mode)

    monkeypatch.setattr(entry, "validate_config", record_validation)

    async def unexpected_remote_write(*_args, **_kwargs):
        raise AssertionError("entry preflight must not start a remote write")

    async def no_cache_setup(*_args, **_kwargs):
        return None

    async def no_network_pipeline(*_args, **_kwargs):
        return None

    monkeypatch.setattr(RcloneExactKeyWriter, "write", unexpected_remote_write)
    monkeypatch.setattr(runner, "_ensure_run_cache_dirs", no_cache_setup)
    monkeypatch.setattr(runner, "_run_main_locked", no_network_pipeline)
    monkeypatch.setattr(runner, "replay_journal", lambda _paths: False)
    monkeypatch.setattr(entry, "setup_logging_queue", lambda: None)
    monkeypatch.setattr(entry, "shutdown_process_pools", lambda: None)

    entry.cli()

    assert len(validated_configs) == 1
    assert validated_configs[0].ASSET_REMOTE_STORAGE[0]["backend"] == "model3d-rclone"
    state_path = state_dir / "model3d-state.json"
    assert state_path.is_file()
    assert not state_path.with_name(".model3d-state.json.rclone-dirty.json").exists()


def test_model3d_rclone_target_requires_opt_in_but_legacy_program_rule_remains(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = cast(Any, _load_example_config())
    config.ASSET_REMOTE_STORAGE = [_rclone_storage(tmp_path / "target")]
    config.ENABLE_MODEL3D_PUBLICATION = False
    monkeypatch.setattr(configuration.shutil, "which", lambda _program: "/usr/bin/fake")
    with pytest.raises(ValueError, match="requires ENABLE_MODEL3D_PUBLICATION=True"):
        configuration.validate_config(config)

    config.ASSET_REMOTE_STORAGE = [
        {"type": "normal", "base": "remote:assets/", "args": ["copy", "src", "dst"]}
    ]
    monkeypatch.setattr(configuration.shutil, "which", lambda _program: None)
    with pytest.raises(ValueError, match="upload storage 0 executable is not configured"):
        configuration.validate_config(config)


def test_rclone_legacy_and_manifest_publication_share_one_exact_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path, target_count=1)
    _configure_rclone(config, [_rclone_storage(tmp_path / "target")])
    root = tmp_path / "extracted"
    root.mkdir()
    candidate, candidate_files = _candidate(root, _MODEL)
    ordinary = root / "ordinary.txt"
    ordinary.write_bytes(b"ordinary output")
    artifact = _artifact(root, _MODEL, candidate, [*candidate_files, ordinary])
    writes: list[tuple[int, str, str, bytes]] = []

    async def fake_exact_write(writer, key: str, payload: bytes) -> None:
        writes.append((id(writer), writer.target_digest, key, payload))

    monkeypatch.setattr(RcloneExactKeyWriter, "write", fake_exact_write)
    asyncio.run(pipeline._upload_artifact_to_storages(artifact, config, _MODEL))

    assert [key for _writer, _target, key, _payload in writes] == [
        "ordinary.txt",
        *[f"{_MODEL}/{path}" for path in sorted(candidate.files)],
        f"{_MODEL}/fbx/manifest.json",
        MODEL_BUNDLE_INDEX_PATH,
    ]
    assert len({writer_id for writer_id, _target, _key, _payload in writes}) == 1
    assert len({target for _writer, target, _key, _payload in writes}) == 1


@pytest.mark.parametrize("drift", ["binary", "config", "credential"])
@pytest.mark.usefixtures("hermetic_rclone_environment")
def test_rclone_binding_drift_is_rejected_before_process_start(
    private_tmp_path: Path, monkeypatch: pytest.MonkeyPatch, drift: str
) -> None:
    tmp_path = private_tmp_path
    config = _config(tmp_path, target_count=1)
    target = _rclone_storage(tmp_path / "target")
    _configure_rclone(config, [target])
    if drift == "binary":
        pinned_path = Path(target["binding"]["binary"])
        pinned_path.write_bytes(pinned_path.read_bytes() + b"\n# drift\n")
        pinned_path.chmod(0o700)
    else:
        config_path = Path(target["binding"]["config"])
        old_value, new_value = (
            (b"test-secret-key", b"changed-secret")
            if drift == "credential"
            else (b"us-east-1", b"us-west-2")
        )
        config_path.write_bytes(config_path.read_bytes().replace(old_value, new_value))
        config_path.chmod(0o600)
    root = tmp_path / "extracted"
    root.mkdir()
    candidate, _files = _candidate(root, _MODEL)
    process_calls: list[bool] = []

    async def unexpected_process(*_args, **_kwargs):
        process_calls.append(True)
        raise AssertionError("pinned binding drift reached process start")

    monkeypatch.setattr(
        model3d_pipeline_module.asyncio, "create_subprocess_exec", unexpected_process
    )
    with pytest.raises(Model3DRcloneError, match="pinned SHA-256"):
        asyncio.run(publish_model3d_candidate(config, candidate))

    marker = Path(config.MODEL3D_STATE_PATH).with_name(".model3d-state.json.rclone-dirty.json")
    assert marker.is_file()
    assert process_calls == []
    persisted = Path(config.MODEL3D_STATE_PATH).read_bytes() + marker.read_bytes()
    assert b"test-secret-key" not in persisted
    assert b"changed-secret" not in persisted


def test_rclone_pending_transaction_requires_single_use_manual_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path, target_count=1)
    _configure_rclone(
        config,
        [
            _rclone_storage(tmp_path / "target-a", remote_name="target-a", container="bucket-a"),
            _rclone_storage(tmp_path / "target-b", remote_name="target-b", container="bucket-b"),
        ],
    )
    root = tmp_path / "extracted"
    root.mkdir()
    candidate, _files = _candidate(root, _MODEL)
    _targets, target_digests = _resolve_targets(config)
    calls: list[tuple[str, str]] = []
    failures_remaining = 2

    async def flaky_write(writer, key: str, _payload: bytes) -> None:
        nonlocal failures_remaining
        calls.append((writer.target_digest, key))
        if (
            writer.target_digest == target_digests[-1]
            and key == MODEL_BUNDLE_INDEX_PATH
            and failures_remaining
        ):
            failures_remaining -= 1
            raise OSError("injected second-target failure")

    monkeypatch.setattr(RcloneExactKeyWriter, "write", flaky_write)
    with pytest.raises(OSError, match="second-target failure"):
        asyncio.run(publish_model3d_candidate(config, candidate))

    store = Model3DStateStore(config.MODEL3D_STATE_PATH)
    state = store.load()
    transaction_id = next(
        key for key, value in state["transactions"].items() if value["status"] == "pending"
    )
    assert state["transactions"][transaction_id]["target_progress"] == {
        target_digests[0]: "succeeded",
        target_digests[-1]: "failed",
    }
    marker_path = Path(config.MODEL3D_STATE_PATH).with_name(".model3d-state.json.rclone-dirty.json")
    marker = json.loads(marker_path.read_text(encoding="utf-8"))
    calls_before_confirmation = list(calls)
    with pytest.raises(Model3DPipelineError, match="automatic recovery is disabled"):
        asyncio.run(recover_model3d_publication(config))
    assert calls == calls_before_confirmation
    assert marker_path.is_file()

    config.MODEL3D_RCLONE_RECOVERY_CONFIRMATION = {
        "attempt_id": marker["attempt_id"],
        "transaction_id": marker["transaction_id"],
        "target_digests": marker["target_digests"],
        "binding_digests": marker["binding_digests"],
        "orphan_processes_stopped": True,
        "remote_state_checked": True,
    }
    with pytest.raises(OSError, match="second-target failure"):
        asyncio.run(recover_model3d_publication(config))

    assert config.MODEL3D_RCLONE_RECOVERY_CONFIRMATION is None
    failed_recovery_marker = json.loads(marker_path.read_text(encoding="utf-8"))
    assert failed_recovery_marker["attempt_id"] != marker["attempt_id"]
    calls_after_failed_recovery = list(calls)
    with pytest.raises(Model3DPipelineError, match="automatic recovery is disabled"):
        asyncio.run(recover_model3d_publication(config))
    assert calls == calls_after_failed_recovery

    config.MODEL3D_RCLONE_RECOVERY_CONFIRMATION = {
        "attempt_id": failed_recovery_marker["attempt_id"],
        "transaction_id": failed_recovery_marker["transaction_id"],
        "target_digests": failed_recovery_marker["target_digests"],
        "binding_digests": failed_recovery_marker["binding_digests"],
        "orphan_processes_stopped": True,
        "remote_state_checked": True,
    }
    result = asyncio.run(recover_model3d_publication(config))

    assert result is not None and result.status == "completed"
    assert config.MODEL3D_RCLONE_RECOVERY_CONFIRMATION is None
    assert not marker_path.exists()
    audit_path = Path(config.MODEL3D_STATE_PATH).with_name(
        ".model3d-state.json.rclone-recovery.jsonl"
    )
    assert len(audit_path.read_text(encoding="utf-8").splitlines()) == 2
    replayed = calls[len(calls_before_confirmation) :]
    assert replayed
    assert {target for target, _key in replayed} == {target_digests[-1]}
    assert store.load()["transactions"][transaction_id]["status"] == "completed"


def test_rclone_legacy_preflight_protects_historical_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path, target_count=1)
    _configure_rclone(config, [_rclone_storage(tmp_path / "target")])
    config.MODEL3D_BOOTSTRAP["inventory"] = {
        "historical/model": {"models": True, "animationClips": []}
    }
    root = tmp_path / "extracted"
    manifest = root / "historical/model/fbx/manifest.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_bytes(b"must not overwrite the retained manifest")
    artifact = _artifact(root, "ordinary", None, [manifest])
    writes: list[str] = []

    async def fake_write(_writer, key: str, _payload: bytes) -> None:
        writes.append(key)

    monkeypatch.setattr(RcloneExactKeyWriter, "write", fake_write)
    with pytest.raises(Model3DPipelineError, match="collides with a retained model3d key"):
        asyncio.run(pipeline._upload_artifact_to_storages(artifact, config, "ordinary"))
    assert writes == []


def test_cancelled_rclone_publication_waits_for_writer_before_releasing_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path, target_count=1)
    _configure_rclone(config, [_rclone_storage(tmp_path / "target")])
    root = tmp_path / "extracted"
    root.mkdir()
    candidate, _files = _candidate(root, _MODEL)
    started = threading.Event()
    release = threading.Event()

    async def delayed_write(_writer, _key: str, _payload: bytes) -> None:
        started.set()
        if not await asyncio.to_thread(release.wait, 5):
            raise TimeoutError("pinned rclone test writer was not released")

    monkeypatch.setattr(RcloneExactKeyWriter, "write", delayed_write)

    async def exercise() -> None:
        task = asyncio.create_task(publish_model3d_candidate(config, candidate))
        assert await asyncio.wait_for(asyncio.to_thread(started.wait, 2), timeout=3)
        task.cancel()
        await asyncio.sleep(0.03)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(exercise())
    assert (
        not Path(config.MODEL3D_STATE_PATH)
        .with_name(".model3d-state.json.rclone-dirty.json")
        .exists()
    )


def test_coverage_helper_rejects_unproven_inventory() -> None:
    from updater.model3d_producer import Model3DProducerResult

    result = Model3DProducerResult(None, False, "non-container clips are unknown")
    with pytest.raises(
        Model3DPipelineError,
        match="absence of a model3d candidate is not proof",
    ):
        require_proven_animation_coverage(result)


def test_legacy_upload_cannot_overwrite_historical_manifest_before_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path, target_count=1)
    config.MODEL3D_BOOTSTRAP["inventory"] = {
        "historical/model": {"models": True, "animationClips": []}
    }
    root = tmp_path / "extracted"
    manifest = root / "historical/model/fbx/manifest.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_bytes(b"legacy overwrite")
    artifact = _artifact(root, "ordinary/non-3d", None, [manifest])
    uploader_calls: list[list[str]] = []

    async def fake_generic_upload(files, *_args, **_kwargs):
        uploader_calls.append([path.as_posix() for path in files])

    monkeypatch.setattr(model3d_pipeline_module, "upload_to_storage_opendal", fake_generic_upload)

    with pytest.raises(Model3DPipelineError, match="collides with a retained model3d key"):
        asyncio.run(pipeline._upload_artifact_to_storages(artifact, config, "ordinary"))

    assert uploader_calls == []

    unindexed = root / "historical/model/unindexed.bin"
    unindexed.write_bytes(b"not enumerated in model3d history")
    artifact.exported_list = [AnyPath(unindexed.as_posix())]
    with pytest.raises(
        Model3DPipelineError,
        match="overlaps a retained historical model3d namespace",
    ):
        asyncio.run(pipeline._upload_artifact_to_storages(artifact, config, "ordinary"))
    assert uploader_calls == []


@pytest.mark.parametrize(
    "update_existing_bundle",
    [False, True],
    ids=["first-publication", "same-bundle-incremental-update"],
)
def test_legacy_texture_output_inside_candidate_namespace_is_retained(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    update_existing_bundle: bool,
) -> None:
    config = _config(tmp_path, target_count=1)
    if update_existing_bundle:
        config.MODEL3D_BOOTSTRAP["inventory"][_MODEL] = {
            "models": True,
            "animationClips": [{"name": "hero_idle", "path": "clips/idle.anim"}],
        }
    root = tmp_path / "extracted"
    root.mkdir()
    candidate, candidate_files = _candidate(root, _MODEL)
    if update_existing_bundle:
        config.MODEL3D_BOOTSTRAP["inventory"][_MODEL]["artifacts"] = _inventory_artifacts(candidate)
    texture = root / _MODEL / "textures" / "ornament.webp"
    texture.parent.mkdir(parents=True)
    texture.write_bytes(b"texture-webp")
    artifact = _artifact(root, _MODEL, candidate, [*candidate_files, texture])
    legacy_uploads: list[str] = []

    async def fake_generic_upload(files, _extracted_root, *_args, **_kwargs):
        legacy_uploads.extend(Path(path.as_posix()).relative_to(root).as_posix() for path in files)

    monkeypatch.setattr(model3d_pipeline_module, "upload_to_storage_opendal", fake_generic_upload)
    monkeypatch.setattr("updater.model3d_pipeline._write_payload_to_target", lambda *_args: None)

    asyncio.run(pipeline._upload_artifact_to_storages(artifact, config, _MODEL))

    assert legacy_uploads == [f"{_MODEL}/textures/ornament.webp"]


def test_same_bundle_update_still_protects_historical_model_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path, target_count=1)
    config.MODEL3D_BOOTSTRAP["inventory"][_MODEL] = {
        "models": True,
        "animationClips": [{"name": "hero_idle", "path": "clips/idle.anim"}],
    }
    root = tmp_path / "extracted"
    root.mkdir()
    candidate, candidate_files = _candidate(root, _MODEL, animation_only=True)
    model_file = root / _MODEL / "fbx" / "model.fbx"
    model_file.parent.mkdir(parents=True, exist_ok=True)
    model_file.write_bytes(b"must not overwrite retained model")
    artifact = _artifact(root, _MODEL, candidate, [*candidate_files, model_file])
    uploader_calls: list[str] = []

    async def fake_generic_upload(files, *_args, **_kwargs):
        uploader_calls.extend(path.as_posix() for path in files)

    monkeypatch.setattr(pipeline, "upload_to_storage_opendal", fake_generic_upload)

    with pytest.raises(Model3DPipelineError, match="collides with a retained model3d key"):
        asyncio.run(pipeline._upload_artifact_to_storages(artifact, config, _MODEL))
    assert uploader_calls == []


def test_historical_artifacts_protect_same_bundle_legacy_before_stage_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path, target_count=1)
    root = tmp_path / "extracted"
    root.mkdir()
    base_candidate, _base_exports = _candidate(root, _MODEL)
    manifest = dict(base_candidate.manifest or {})
    manifest["materials"] = [{"path": "materials/body.mat", "format": UNITY_TYPETREE_FORMAT}]
    files = dict(base_candidate.files)
    files["materials/body.mat"] = b"historical material bytes"
    initial_candidate = BundlePublication(
        _MODEL,
        manifest,
        files,
        include_model=True,
        animation_clips=base_candidate.animation_clips,
    )
    _targets, target_digests = _resolve_targets(config)
    remote: dict[str, dict[str, bytes]] = {digest: {} for digest in target_digests}
    target_writes: list[str] = []

    def record_target_write(target, key: str, payload: bytes) -> None:
        target_writes.append(key)
        remote[target.digest][key] = payload

    monkeypatch.setattr(model3d_pipeline_module, "_write_payload_to_target", record_target_write)
    asyncio.run(publish_model3d_candidate(config, initial_candidate))

    state = Model3DStateStore(config.MODEL3D_STATE_PATH).load()
    saved_artifacts = state["inventory"][_MODEL]["artifacts"]
    saved_keys = {artifact["key"] for artifact in saved_artifacts}
    assert f"{_MODEL}/fbx/model.fbx" in saved_keys
    assert f"{_MODEL}/fbx/skin.png" in saved_keys
    assert f"{_MODEL}/materials/body.mat" in saved_keys
    historical_remote = {digest: dict(objects) for digest, objects in remote.items()}

    animation_candidate, animation_exports = _candidate(root, _MODEL, animation_only=True)
    texture_path = root / _MODEL / "fbx/skin.png"
    material_path = root / _MODEL / "materials/body.mat"
    material_path.parent.mkdir(parents=True, exist_ok=True)
    texture_path.write_bytes(b"attempted texture overwrite")
    material_path.write_bytes(b"attempted material overwrite")
    collision_artifact = _artifact(
        root,
        _MODEL,
        animation_candidate,
        [*animation_exports, texture_path, material_path],
    )
    legacy_uploads: list[str] = []
    preparation_calls: list[bool] = []
    original_create_stage = model3d_publication._create_stage

    async def recording_legacy_upload(files, extracted_root, *_args, **_kwargs):
        for source in files:
            key = Path(source.as_posix()).relative_to(Path(extracted_root.as_posix())).as_posix()
            legacy_uploads.append(key)
            remote[target_digests[0]][key] = Path(source.as_posix()).read_bytes()

    def fail_later_preparation(*_args, **_kwargs):
        preparation_calls.append(True)
        raise OSError("injected later model3d preparation failure")

    monkeypatch.setattr(
        model3d_pipeline_module, "upload_to_storage_opendal", recording_legacy_upload
    )
    monkeypatch.setattr(model3d_publication, "_create_stage", fail_later_preparation)
    target_writes.clear()
    with pytest.raises(Model3DPipelineError, match="collides with a retained model3d key"):
        asyncio.run(pipeline._upload_artifact_to_storages(collision_artifact, config, _MODEL))

    assert legacy_uploads == []
    assert target_writes == []
    assert preparation_calls == []
    assert remote == historical_remote

    # Complete history permits a genuinely new same-bundle WebP key: it is
    # checked against every saved artifact and the animation-only candidate.
    monkeypatch.setattr(model3d_publication, "_create_stage", original_create_stage)
    ordinary = root / _MODEL / "textures/new.webp"
    ordinary.parent.mkdir(parents=True, exist_ok=True)
    ordinary.write_bytes(b"new non-conflicting webp")
    ordinary_artifact = _artifact(root, _MODEL, animation_candidate, [*animation_exports, ordinary])
    legacy_uploads.clear()
    target_writes.clear()
    asyncio.run(pipeline._upload_artifact_to_storages(ordinary_artifact, config, _MODEL))

    assert legacy_uploads == [f"{_MODEL}/textures/new.webp"]
    assert (
        remote[target_digests[0]][f"{_MODEL}/fbx/skin.png"]
        == historical_remote[target_digests[0]][f"{_MODEL}/fbx/skin.png"]
    )
    assert (
        remote[target_digests[0]][f"{_MODEL}/materials/body.mat"]
        == historical_remote[target_digests[0]][f"{_MODEL}/materials/body.mat"]
    )


def test_malformed_historical_artifacts_fail_closed_before_upload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path, target_count=1)
    config.MODEL3D_BOOTSTRAP["inventory"][_MODEL] = {
        "models": True,
        "animationClips": [],
        "artifacts": [
            {
                "role": "data",
                "key": "../outside/secret.bin",
                "size": 1,
                "sha256": "0" * 64,
            }
        ],
    }
    root = tmp_path / "extracted"
    source = root / "ordinary.bin"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"legacy output")
    artifact = _artifact(root, "ordinary", None, [source])
    target_writes: list[str] = []
    legacy_uploads: list[str] = []

    def record_target_write(_target, key: str, _payload: bytes) -> None:
        target_writes.append(key)

    async def record_legacy_upload(*_args, **_kwargs):
        legacy_uploads.append("called")

    monkeypatch.setattr(model3d_pipeline_module, "_write_payload_to_target", record_target_write)
    monkeypatch.setattr(model3d_pipeline_module, "upload_to_storage_opendal", record_legacy_upload)
    with pytest.raises(Model3DPipelineError, match="artifact key is unsafe"):
        asyncio.run(pipeline._upload_artifact_to_storages(artifact, config, "ordinary"))

    assert target_writes == []
    assert legacy_uploads == []
    assert not Path(config.MODEL3D_STATE_PATH).exists()


def test_animation_only_candidate_does_not_filter_unrelated_fbx_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path, target_count=1)
    root = tmp_path / "extracted"
    root.mkdir()
    candidate, candidate_files = _candidate(root, _ANIMATION, animation_only=True)
    manifest = root / _ANIMATION / "fbx" / "manifest.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_bytes(b"unrelated legacy output")
    artifact = _artifact(root, _ANIMATION, candidate, [*candidate_files, manifest])
    legacy_uploads: list[str] = []

    async def fake_generic_upload(files, _extracted_root, *_args, **_kwargs):
        legacy_uploads.extend(Path(path.as_posix()).relative_to(root).as_posix() for path in files)

    monkeypatch.setattr(model3d_pipeline_module, "upload_to_storage_opendal", fake_generic_upload)
    monkeypatch.setattr("updater.model3d_pipeline._write_payload_to_target", lambda *_args: None)

    asyncio.run(pipeline._upload_artifact_to_storages(artifact, config, _ANIMATION))

    assert legacy_uploads == [f"{_ANIMATION}/fbx/manifest.json"]


@pytest.mark.parametrize(
    "relative_key",
    [
        "model3d-manifest/v1",
        "model3d-manifest/v1/index.json/child",
    ],
)
def test_candidate_none_rejects_file_directory_collisions_with_fixed_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, relative_key: str
) -> None:
    config = _config(tmp_path, target_count=1)
    root = tmp_path / "extracted"
    legacy_file = root / relative_key
    legacy_file.parent.mkdir(parents=True)
    legacy_file.write_bytes(b"must not replace or obstruct index")
    artifact = _artifact(root, "ordinary/non-3d", None, [legacy_file])
    uploader_calls: list[str] = []

    async def fake_generic_upload(files, *_args, **_kwargs):
        uploader_calls.extend(path.as_posix() for path in files)

    monkeypatch.setattr(pipeline, "upload_to_storage_opendal", fake_generic_upload)

    with pytest.raises(Model3DPipelineError, match="collides with a retained model3d key"):
        asyncio.run(pipeline._upload_artifact_to_storages(artifact, config, "ordinary"))
    assert uploader_calls == []


@pytest.mark.parametrize("overlap_kind", ["same-root-prefix", "nested-root"])
def test_fs_targets_with_overlapping_namespaces_are_rejected(
    tmp_path: Path, overlap_kind: str
) -> None:
    config = _config(tmp_path, target_count=1)
    first_root = Path(config.ASSET_REMOTE_STORAGE[0]["options"]["root"])
    if overlap_kind == "same-root-prefix":
        nested = first_root / "updater"
        nested.mkdir()
        config.ASSET_REMOTE_STORAGE.append(
            {
                "type": "normal",
                "backend": "opendal",
                "scheme": "fs",
                "prefix": "updater",
                "options": {"root": first_root.as_posix()},
            }
        )
        config.ASSET_REMOTE_STORAGE[0]["prefix"] = ""
        config.ASSET_REMOTE_STORAGE[0]["options"]["root"] = first_root.as_posix()
        config.ASSET_REMOTE_STORAGE[1]["prefix"] = "updater"
    else:
        nested = first_root / "updater"
        nested.mkdir()
        config.ASSET_REMOTE_STORAGE.append(
            {
                "type": "normal",
                "backend": "opendal",
                "scheme": "fs",
                "prefix": "",
                "options": {"root": nested.as_posix()},
            }
        )
        config.ASSET_REMOTE_STORAGE[0]["prefix"] = "updater"

    with pytest.raises(Model3DPipelineError, match="target namespaces must be disjoint"):
        _resolve_targets(config)


def test_case_insensitive_target_aliases_use_physical_ancestor_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "R"
    upper = root / "UPDATER"
    upper.mkdir(parents=True)
    lower = root / "updater"
    if not lower.exists() or not upper.samefile(lower):
        pytest.skip("case-insensitive filesystem required for case-alias coverage")
    extract = lower / "extract"
    extract.mkdir()
    config = _config(tmp_path, target_count=1)
    config.ASSET_REMOTE_STORAGE = [
        {
            "type": "normal",
            "backend": "opendal",
            "scheme": "fs",
            "prefix": "UPDATER",
            "options": {"root": root.as_posix()},
        },
        {
            "type": "normal",
            "backend": "opendal",
            "scheme": "fs",
            "prefix": "extract",
            "options": {"root": lower.as_posix()},
        },
    ]
    monkeypatch.setattr(model3d_pipeline_module, "_paths_overlap", lambda *_args: False)

    with pytest.raises(Model3DPipelineError, match="target namespaces must be disjoint"):
        _resolve_targets(config)


def test_case_insensitive_destination_alias_cannot_enter_state_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path, target_count=1)
    state_directory = Path(config.MODEL3D_STATE_PATH).parent
    alias = state_directory.with_name(state_directory.name.upper())
    if not alias.exists() or not alias.samefile(state_directory):
        pytest.skip("case-insensitive filesystem required for state-directory alias coverage")
    config.ASSET_REMOTE_STORAGE = [
        {
            "type": "normal",
            "backend": "opendal",
            "scheme": "fs",
            "prefix": alias.name,
            "options": {"root": tmp_path.as_posix()},
        }
    ]
    monkeypatch.setattr(model3d_pipeline_module, "_paths_overlap", lambda *_args: False)

    with pytest.raises(Model3DPipelineError, match="overlaps model3d/updater recovery"):
        asyncio.run(recover_model3d_publication(config))
    assert not Path(config.MODEL3D_STATE_PATH).exists()


@pytest.mark.parametrize("protected_root", ["staging", "updater-state"])
def test_fs_destination_cannot_overlap_recovery_or_updater_state(
    tmp_path: Path, protected_root: str
) -> None:
    config = _config(tmp_path, target_count=1)
    target_root = (
        Path(config.MODEL3D_STAGING_ROOT)
        if protected_root == "staging"
        else Path(config.MODEL3D_STATE_PATH).parent
    )
    config.ASSET_REMOTE_STORAGE[0]["options"]["root"] = target_root.as_posix()

    with pytest.raises(Model3DPipelineError, match="overlaps model3d/updater recovery"):
        asyncio.run(recover_model3d_publication(config))

    assert not Path(config.MODEL3D_STATE_PATH).exists()
    assert not (Path(config.MODEL3D_STAGING_ROOT) / "active").exists()


def test_bootstrap_rejects_historical_clip_at_fixed_index_key(tmp_path: Path) -> None:
    config = _config(tmp_path, target_count=1)
    config.MODEL3D_BOOTSTRAP["inventory"] = {
        "model3d-manifest": {
            "models": False,
            "animationClips": [{"name": "index", "path": "v1/index.json"}],
        }
    }

    with pytest.raises(Model3DPipelineError, match="artifact key conflicts with fixed index"):
        asyncio.run(recover_model3d_publication(config))


def test_cancelled_runner_waits_for_model3d_worker_before_releasing_run_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path, target_count=1)
    started = threading.Event()
    release_worker = threading.Event()
    locked_pipeline_calls: list[bool] = []
    run_temp_roots: list[Path] = []
    config.ASSET_LOCAL_EXTRACTED_DIR = None

    class FakeLock:
        held = False
        release_calls = 0

        def __init__(self, _path: Path) -> None:
            pass

        def acquire(self) -> None:
            self.held = True

        def release(self) -> None:
            self.held = False
            self.release_calls += 1

    lock = FakeLock(Path(config.DL_LIST_CACHE_PATH))

    def blocked_recovery(_config: object) -> None:
        started.set()
        if not release_worker.wait(5):
            raise TimeoutError("test recovery worker was not released")

    async def observe_cache_dirs(active_config, *_args, **_kwargs):
        run_temp_roots.append(Path(active_config.ASSET_LOCAL_EXTRACTED_DIR).parent)
        return None

    async def no_network_pipeline(*_args, **_kwargs):
        locked_pipeline_calls.append(True)

    monkeypatch.setattr(runner, "require_config", lambda: config)
    monkeypatch.setattr(runner, "_ensure_run_cache_dirs", observe_cache_dirs)
    monkeypatch.setattr(runner, "prepare_state_directory", lambda *_args: None)
    monkeypatch.setattr(runner, "StateLock", lambda path: lock)
    monkeypatch.setattr(runner, "_run_main_locked", no_network_pipeline)
    monkeypatch.setattr(runner, "needs_shared_workspace", lambda *_args: True)
    monkeypatch.setattr(runner, "needs_live2d_bundle_cache", lambda *_args: False)
    monkeypatch.setattr(model3d_pipeline_module, "_recover_sync", blocked_recovery)

    async def exercise_cancellation() -> None:
        task = asyncio.create_task(runner.main())
        assert await asyncio.wait_for(asyncio.to_thread(started.wait, 2), timeout=3)
        task.cancel()
        await asyncio.sleep(0.02)
        task.cancel()
        await asyncio.sleep(0.02)
        assert not task.done()
        assert lock.held
        assert lock.release_calls == 0
        assert locked_pipeline_calls == []
        assert run_temp_roots and run_temp_roots[0].exists()
        release_worker.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not run_temp_roots[0].exists()

    asyncio.run(exercise_cancellation())
    assert not lock.held
    assert lock.release_calls == 1
    assert config.ASSET_LOCAL_EXTRACTED_DIR is None


def test_zero_download_runner_safely_finishes_gc_only_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path, target_count=1)
    root = tmp_path / "extracted"
    root.mkdir()
    candidate, _exported = _candidate(root, _MODEL)
    monkeypatch.setattr("updater.model3d_pipeline._write_payload_to_target", lambda *_args: None)

    original_remove = model3d_publication._remove_managed_stage_directory

    def interrupt_gc(path: Path, stage_root: Path, **kwargs) -> None:
        if path.name == "gc":
            raise OSError("simulated interruption after stage retirement")
        original_remove(path, stage_root, **kwargs)

    monkeypatch.setattr(model3d_publication, "_remove_managed_stage_directory", interrupt_gc)
    with pytest.raises(OSError, match="interruption"):
        asyncio.run(publish_model3d_candidate(config, candidate))

    gc = Path(config.MODEL3D_STAGING_ROOT) / "gc"
    assert gc.is_dir()
    unexpected = gc / "user-owned.bin"
    unexpected.write_bytes(b"preserve")
    monkeypatch.setattr(model3d_publication, "_remove_managed_stage_directory", original_remove)
    with pytest.raises(Model3DPublicationError, match="unowned entries"):
        asyncio.run(recover_model3d_publication(config))
    assert unexpected.read_bytes() == b"preserve"

    unexpected.unlink()
    locked_pipeline_calls: list[bool] = []

    class FakeLock:
        def __init__(self, _path: Path) -> None:
            pass

        def acquire(self) -> None:
            return None

        def release(self) -> None:
            return None

    async def noop(*_args, **_kwargs):
        return None

    async def no_network_pipeline(*_args, **_kwargs):
        locked_pipeline_calls.append(True)

    async def regional_config(active_config):
        return active_config, None

    monkeypatch.setattr(runner, "require_config", lambda: config)
    monkeypatch.setattr(runner, "_ensure_run_cache_dirs", noop)
    monkeypatch.setattr(runner, "prepare_state_directory", lambda *_args: None)
    monkeypatch.setattr(runner, "StateLock", FakeLock)
    monkeypatch.setattr(runner, "prepare_regional_music_config_for_run", regional_config)
    monkeypatch.setattr(runner, "replay_journal", lambda *_args: False)
    monkeypatch.setattr(runner, "_run_main_locked", no_network_pipeline)

    asyncio.run(runner._run_main())

    assert not gc.exists()
    assert locked_pipeline_calls == [True]


def test_concurrent_candidates_are_serialized_in_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path, target_count=1)
    root = tmp_path / "extracted"
    root.mkdir()
    first, _first_files = _candidate(root, _MODEL)
    second, _second_files = _candidate(root, _ANIMATION, animation_only=True)
    started = threading.Event()
    release_first = threading.Event()
    writes: list[tuple[str, str]] = []

    def blocking_write(target, key: str, _payload: bytes) -> None:
        writes.append((target.digest, key))
        if not started.is_set():
            started.set()
            if not release_first.wait(5):
                raise TimeoutError("test publication worker was not released")

    monkeypatch.setattr("updater.model3d_pipeline._write_payload_to_target", blocking_write)

    async def publish_both() -> None:
        first_task = asyncio.create_task(publish_model3d_candidate(config, first))
        assert await asyncio.wait_for(asyncio.to_thread(started.wait, 2), timeout=3)
        second_task = asyncio.create_task(publish_model3d_candidate(config, second))
        await asyncio.sleep(0.05)
        assert not second_task.done()
        release_first.set()
        first_result, second_result = await asyncio.gather(first_task, second_task)
        assert first_result.status == second_result.status == "completed"

    asyncio.run(publish_both())
    assert len(writes) == len(first.files) + 2 + len(second.files) + 1


def test_publication_lease_spans_legacy_preflight_upload_and_candidate_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path, target_count=1)
    root = tmp_path / "extracted"
    root.mkdir()
    candidate_path = "models/new-candidate"
    candidate, _candidate_outputs = _candidate(root, candidate_path)
    shared_key = f"{candidate_path}/fbx/model.fbx"
    legacy_file = root / shared_key
    legacy_file.parent.mkdir(parents=True, exist_ok=True)
    legacy_file.write_bytes(b"legacy-before-candidate")
    legacy_artifact = _artifact(root, "ordinary/non-3d", None, [legacy_file])
    legacy_started = threading.Event()
    release_legacy = threading.Event()
    remote: dict[str, bytes] = {}
    events: list[str] = []

    async def paused_legacy_upload(files, extracted_root, *_args, **_kwargs):
        legacy_started.set()
        if not await asyncio.to_thread(release_legacy.wait, 5):
            raise TimeoutError("legacy upload test was not released")
        for file_path in files:
            key = Path(file_path.as_posix()).relative_to(root).as_posix()
            remote[key] = Path(file_path.as_posix()).read_bytes()
        events.append("legacy-upload-complete")

    def publish_writer(_target, key: str, payload: bytes) -> None:
        remote[key] = payload
        if key == shared_key:
            events.append("candidate-write")

    monkeypatch.setattr(model3d_pipeline_module, "upload_to_storage_opendal", paused_legacy_upload)
    monkeypatch.setattr("updater.model3d_pipeline._write_payload_to_target", publish_writer)

    script = """
import sys
from updater.model3d_state import Model3DStateStore
from updater.state import StateLockError
try:
    with Model3DStateStore(sys.argv[1]).publication_lease():
        print('ACQUIRED')
except StateLockError:
    print('BUSY')
"""

    async def exercise_race() -> None:
        legacy_task = asyncio.create_task(
            pipeline._upload_artifact_to_storages(legacy_artifact, config, "legacy")
        )
        assert await asyncio.wait_for(asyncio.to_thread(legacy_started.wait, 2), timeout=3)

        external = subprocess.run(
            [sys.executable, "-c", script, config.MODEL3D_STATE_PATH],
            cwd=Path(__file__).resolve().parents[1],
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert external.stdout.strip() == "BUSY"

        candidate_task = asyncio.create_task(publish_model3d_candidate(config, candidate))
        await asyncio.sleep(0.05)
        assert not candidate_task.done()
        assert shared_key not in remote
        assert (
            candidate_path not in Model3DStateStore(config.MODEL3D_STATE_PATH).load()["inventory"]
        )

        release_legacy.set()
        result = await asyncio.gather(legacy_task, candidate_task)
        assert result[1].status == "completed"

    asyncio.run(exercise_race())

    assert remote[shared_key] == candidate.files["fbx/model.fbx"]
    assert events == ["legacy-upload-complete", "candidate-write"]


def _evidence_for(candidate: BundlePublication, bundle_path: str) -> EvidenceCollector:
    evidence = EvidenceCollector(
        SnapshotRecord(
            sha256="a" * 64,
            size=10,
            origin=ORIGIN_EXTRACTION_READ,
            observation=FileObservation(10, 1, 2, 3),
            loader_name="unity-rs.load_unityfs_v8_snapshot",
            loader_version="0.8.0",
            budget={"maximum_total_objects": 1},
            usage={"objects": 1},
            unity_version="fixture-version",
        ),
        [EntryRecord(0, 5, ENTRY_SERIALIZED_FILE, file_index=0)],
    )
    for relative, payload in candidate.files.items():
        evidence.record_output(
            key=f"{bundle_path}/{relative}",
            role=ROLE_DATA,
            payload=payload,
            binding=BINDING_BYTES_ONLY,
            digest_origin=DIGEST_ORIGIN_POST_WRITE_READ,
        )
    return evidence


def test_publish_candidate_with_evidence_receipts_every_target_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    root = tmp_path / "extracted"
    root.mkdir()
    candidate, _exported = _candidate(root, _MODEL)
    _targets, target_digests = _resolve_targets(config)
    writes: list[tuple[str, str, bytes]] = []

    def record_write(target, key: str, payload: bytes) -> None:
        writes.append((target.digest, key, payload))

    monkeypatch.setattr("updater.model3d_pipeline._write_payload_to_target", record_write)
    evidence = _evidence_for(candidate, _MODEL)

    asyncio.run(publish_model3d_candidate(config, candidate, evidence))

    document = evidence.to_document()
    assert [(item["target_digest"], item["key"]) for item in document["writes"]] == [
        (digest, key) for digest, key, _payload in writes
    ]
    assert {item["target_digest"] for item in document["writes"]} == set(target_digests)
    assert {item["outcome"] for item in document["writes"]} == {"returned"}
    assert MODEL_BUNDLE_INDEX_PATH in {item["key"] for item in document["outputs"]}


def test_publish_candidate_with_inconsistent_evidence_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    root = tmp_path / "extracted"
    root.mkdir()
    candidate, _exported = _candidate(root, _MODEL)
    writes: list[str] = []
    monkeypatch.setattr(
        "updater.model3d_pipeline._write_payload_to_target",
        lambda _target, key, _payload: writes.append(key),
    )
    evidence = _evidence_for(candidate, _MODEL)
    other = BundlePublication(
        bundle_path=candidate.bundle_path,
        manifest=candidate.manifest,
        files={**candidate.files, "fbx/model.fbx": b"tampered-model-bytes"},
        include_model=candidate.include_model,
        animation_clips=candidate.animation_clips,
    )

    with pytest.raises(Model3DEvidenceError, match="differ from the recorded evidence"):
        asyncio.run(publish_model3d_candidate(config, other, evidence))

    assert writes == []
