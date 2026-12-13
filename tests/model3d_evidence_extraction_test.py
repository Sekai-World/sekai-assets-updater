"""The extraction seam and the whole chain: snapshot, capture, producer, publication, writer.

The unity-rs snapshot binding does not exist yet, so a fake loader stands in for it. Everything
else runs for real: the pinned read, the UnityFS header check, the worker, the serialization
sites, the fact filter, the producer reread, the staged publication and the verifying writer.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import pickle
import struct
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from anyio import Path as AnyPath

import updater.model3d_publication as publication
from updater.extract import bundle as bundle_module
from updater.extract import model3d_snapshot, sync_worker, unity_objects
from updater.model3d_evidence import (
    BINDING_PAYLOAD_IDENTICAL,
    ENTRY_RESOURCE,
    ENTRY_SERIALIZED_FILE,
    Digest,
    EntryRecord,
    Model3DEvidenceError,
    validate_evidence_document,
)
from updater.model3d_pipeline import Model3DPipelineError, require_proven_animation_coverage
from updater.model3d_producer import produce_bundle_publication_candidate
from updater.model3d_publication import publish_model3d_transaction
from updater.model3d_state import Model3DStateStore
from updater.unity_rs_adapter import FbxPayload, LoadedBundleSnapshot, ModelFilePayload

BASE = "assets/sekai/assetbundle/resources/ondemand"
BUNDLE = "models/char/hero"
UNITY_VERSION = "2022.3.21f1"
TARGET = "a" * 64
NATIVE = {
    7: '{"m_Name":"idle"}',
    8: '{"m_Name":"avatar"}',
    9: '{"m_Name":"hidden"}',
}


class _Object:
    def __init__(self, class_id: int, path_id: int, type_name: str, tree: dict) -> None:
        self.class_id = class_id
        self.path_id = path_id
        self.file_index = 0
        self.type = SimpleNamespace(name=type_name)
        self._tree = tree

    def read_typetree(self) -> dict:
        return dict(self._tree)

    def read_typetree_with_digest(self) -> tuple[dict, Digest]:
        return dict(self._tree), Digest.of(NATIVE[self.path_id].encode())


class _UnityFile:
    def __init__(self, container: dict[str, _Object], objects: list[_Object]) -> None:
        self.container = container
        self.objects = objects


def _unity_file() -> _UnityFile:
    clip = _Object(74, 7, "AnimationClip", {"m_Name": "idle"})
    avatar = _Object(90, 8, "90", {"m_Name": "avatar"})
    hidden = _Object(74, 9, "AnimationClip", {"m_Name": "hidden"})
    return _UnityFile(
        {
            f"{BASE}/{BUNDLE}/animation/idle.anim": clip,
            f"{BASE}/{BUNDLE}/fbx/avatar.json": avatar,
        },
        [clip, avatar, hidden],
    )


def _unityfs(total: int = 256, declared: int | None = None) -> bytes:
    header = (
        b"UnityFS\0"
        + struct.pack(">I", 8)
        + b"5.x.x\0"
        + UNITY_VERSION.encode()
        + b"\0"
        + struct.pack(">QIII", declared if declared is not None else total, 16, 16, 0x43)
    )
    return header + b"\x01" * (total - len(header))


class _Loader:
    def __init__(self, unity_file: _UnityFile, **overrides: Any) -> None:
        self.unity_file = unity_file
        self.overrides = overrides
        self.calls: list[tuple[int, str]] = []

    def __call__(
        self, data: bytes, expected_sha256: str, unity_version: str | None, *, label: str
    ) -> LoadedBundleSnapshot:
        self.calls.append((len(data), expected_sha256))
        if "error" in self.overrides:
            raise self.overrides["error"]
        return LoadedBundleSnapshot(
            environment=self.unity_file,  # type: ignore[arg-type]
            sha256=self.overrides.get("sha256", expected_sha256),
            size=self.overrides.get("size", len(data)),
            entries=(
                EntryRecord(0, 99, ENTRY_RESOURCE, resource_index=0),
                EntryRecord(1, 100, ENTRY_SERIALIZED_FILE, file_index=0),
            ),
            loader_name="fake-snapshot-loader",
            loader_version="0",
            budget=self.overrides.get("budget", {"maximum_total_objects": 10}),
            usage={"objects": 3},
        )


class _World:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **loader_overrides: Any):
        self.tmp_path = tmp_path
        self.monkeypatch = monkeypatch
        self.bundle_path = tmp_path / "cache" / "hero.bundle"
        self.bundle_path.parent.mkdir(parents=True)
        self.bundle_bytes = _unityfs()
        self.bundle_path.write_bytes(self.bundle_bytes)
        self.root = tmp_path / "out"
        self.root.mkdir()
        self.unity_file = _unity_file()
        self.loader = _Loader(self.unity_file, **loader_overrides)
        monkeypatch.setattr(model3d_snapshot, "load_bundle_snapshot", self.loader)
        monkeypatch.setattr(bundle_module, "_resolve_extract_pool", lambda *_args: None)
        monkeypatch.setattr(sync_worker, "_has_mesh_scene", lambda _file: True)
        monkeypatch.setattr(
            sync_worker,
            "_read_fbx_with_textures",
            lambda _file, texture_format="png": FbxPayload(
                b"fbx bytes", (ModelFilePayload("albedo.png", b"png bytes"),), ()
            ),
        )
        self.config = SimpleNamespace(UPDATER_MODE="assets", ENABLE_MODEL3D_FBX_EXPORT=True)

    def extract(self, **flags: Any) -> tuple[list[Path], sync_worker.Model3DExtractionFacts]:
        result = asyncio.run(
            bundle_module.extract_asset_bundle(
                AnyPath(self.bundle_path),
                {"bundleName": BUNDLE},
                AnyPath(self.root),
                unity_version=UNITY_VERSION,
                config=self.config,
                collect_model3d_facts=True,
                **flags,
            )
        )
        return cast("tuple[list[Path], sync_worker.Model3DExtractionFacts]", result)

    def produce(self, exported: list, facts: sync_worker.Model3DExtractionFacts):
        return produce_bundle_publication_candidate(
            extracted_root=self.root,
            bundle_name=BUNDLE,
            region="jp",
            facts=facts,
            final_upload_paths=exported,
        )

    def publish(self, candidate, evidence) -> dict[str, bytes]:
        store_dir = self.tmp_path / "state"
        store_dir.mkdir(exist_ok=True)
        store = Model3DStateStore(store_dir / "model3d-state.json")
        store.bootstrap(
            region="jp",
            baseline={"historical/model": {"models": True, "animationClips": []}},
            source={"kind": "test-trusted-snapshot", "reference": "fixture-1"},
            trusted=True,
            target_digests=[TARGET],
        )
        stage = self.tmp_path / "stage"
        stage.mkdir(mode=0o700)
        stage.chmod(0o700)
        publication._fsync_directory(stage.parent)
        uploaded: dict[str, bytes] = {}
        publish_model3d_transaction(
            store,
            stage,
            "publication-1",
            [candidate],
            generated_at="2026-11-15T00:00:00Z",
            target_digests=(TARGET,),
            upload=lambda _target, key, payload: uploaded.__setitem__(key, payload),
            authorized=True,
            evidence=evidence,
        )
        return uploaded


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# --- the whole chain -----------------------------------------------------------------------------


def test_the_whole_chain_binds_snapshot_objects_files_and_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _World(tmp_path, monkeypatch)

    exported, facts = world.extract(collect_model3d_evidence=True)

    assert facts.capture is None
    assert facts.evidence is not None
    result = world.produce(exported, facts)
    assert result.candidate is not None
    uploaded = world.publish(result.candidate, facts.evidence)

    document = facts.evidence.to_document()
    validate_evidence_document(document)
    snapshot = document["snapshot"]
    assert snapshot["sha256"] == _sha(world.bundle_bytes)
    assert snapshot["size"] == len(world.bundle_bytes)
    assert snapshot["observed"]["st_size"] == len(world.bundle_bytes)
    assert snapshot["loader"]["name"] == "fake-snapshot-loader"
    assert [entry["kind"] for entry in document["entries"]] == ["resource", "serialized_file"]

    rows = {row["path"]: row for row in document["objects"]}
    clip_path = f"{BUNDLE}/animation/idle.anim"
    avatar_path = f"{BUNDLE}/fbx/avatar.json"
    hidden_path = f"{BUNDLE}/model3d-clips/0-9.anim"
    assert set(rows) == {clip_path, avatar_path, hidden_path}
    # The ordinal comes from the loader's table (a resource comes first), not from file_index.
    assert {row["entry_ordinal"] for row in rows.values()} == {1}
    assert {row["file_index"] for row in rows.values()} == {0}
    assert rows[clip_path]["native_json"] == {
        "sha256": _sha(NATIVE[7].encode()),
        "size": len(NATIVE[7].encode()),
    }
    outputs = {output["key"]: output for output in document["outputs"]}
    for path, row in rows.items():
        on_disk = (world.root / path).read_bytes()
        assert row["payload"] == {"sha256": _sha(on_disk), "size": len(on_disk)}
        if path in outputs:
            assert outputs[path]["binding"] == BINDING_PAYLOAD_IDENTICAL
            assert outputs[path]["sources"] == [row["row"]]
            assert uploaded[path] == on_disk
    assert hidden_path in outputs
    for key, output in outputs.items():
        assert _sha(uploaded[key]) == output["sha256"]
    assert {write["key"] for write in document["writes"]} == set(uploaded)
    assert document["coverage"] == {"proven": False}
    with pytest.raises(Model3DPipelineError, match="unproven"):
        require_proven_animation_coverage(result)


def test_evidence_still_describes_the_bytes_that_were_read_after_the_bundle_is_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _World(tmp_path, monkeypatch)
    _exported, facts = world.extract(collect_model3d_evidence=True)
    original = world.bundle_path.read_bytes()
    world.bundle_path.write_bytes(_unityfs(300))

    assert facts.evidence is not None
    assert facts.evidence.to_document()["snapshot"]["sha256"] == _sha(original)


def test_a_file_changed_between_extraction_and_the_producer_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _World(tmp_path, monkeypatch)
    exported, facts = world.extract(collect_model3d_evidence=True)
    clip = world.root / BUNDLE / "animation" / "idle.anim"
    data = clip.read_bytes()
    clip.write_bytes(data[:-2] + b"X\n")

    with pytest.raises(Model3DEvidenceError, match="recorded digest"):
        world.produce(exported, facts)


# --- what the worker returns -----------------------------------------------------------------------


def test_worker_returns_a_picklable_capture_and_no_collector(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _World(tmp_path, monkeypatch)

    *_jobs, facts = sync_worker._extract_bundle_files_sync(
        world.bundle_path.as_posix(),
        {"bundleName": BUNDLE, "_enable_model3d_fbx_export": False},
        world.root.as_posix(),
        UNITY_VERSION,
        ("png",),
        collect_model3d_facts=True,
        collect_model3d_evidence=True,
    )

    assert facts.evidence is None
    assert facts.capture is not None
    assert set(facts.capture.objects) == {
        f"{BUNDLE}/animation/idle.anim",
        f"{BUNDLE}/fbx/avatar.json",
        f"{BUNDLE}/model3d-clips/0-9.anim",
    }
    assert pickle.loads(pickle.dumps(facts)) == facts
    assert world.loader.calls == [(len(world.bundle_bytes), _sha(world.bundle_bytes))]


def test_each_payload_digest_is_taken_of_the_very_object_that_was_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second serialization is deterministic, so only object identity can tell it apart."""

    world = _World(tmp_path, monkeypatch)
    written: list[bytes] = []
    digested: list[bytes] = []
    real_write = unity_objects.atomic_write_bytes

    def write(path, payload):
        written.append(payload)
        return real_write(path, payload)

    def digest(data: bytes) -> Digest:
        digested.append(data)
        return Digest.of(data)

    monkeypatch.setattr(unity_objects, "atomic_write_bytes", write)
    monkeypatch.setattr(unity_objects, "Digest", SimpleNamespace(of=digest))
    facts = _capture_facts(world)

    assert facts.capture is not None
    # One container clip, one avatar and one non-container clip.
    assert len(digested) == len(facts.capture.objects) == 3
    for data in digested:
        assert any(data is payload for payload in written)


def test_a_later_writer_to_the_same_path_replaces_the_earlier_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _World(tmp_path, monkeypatch)
    first = _Object(1, 20, "GameObject", {"m_Name": "first"})
    second = _Object(1, 21, "GameObject", {"m_Name": "second"})
    monkeypatch.setitem(NATIVE, 20, '{"m_Name":"first"}')
    monkeypatch.setitem(NATIVE, 21, '{"m_Name":"second"}')
    world.unity_file.container = {
        f"{BASE}/{BUNDLE}/scene/a.asset": first,
        f"{BASE}/{BUNDLE}/scene/b.asset": second,
    }
    world.unity_file.objects = [first, second]
    # Both entries map to one output path.
    monkeypatch.setattr(
        "updater.extract.unity_objects.build_unityfs_save_path",
        lambda _path, root: root / BUNDLE / "scene" / "same.asset",
    )

    exported, facts = world.extract(collect_model3d_evidence=True)

    assert facts.evidence is not None
    rows = facts.evidence.to_document()["objects"]
    assert [(row["path"], row["path_id"]) for row in rows] == [(f"{BUNDLE}/scene/same.asset", 21)]
    assert [fact.identity[2] for fact in facts.object_records] == [21]
    assert exported


def _files(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def test_evidence_changes_nothing_but_the_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    off = _World(tmp_path / "off", monkeypatch)

    def fail(*_args: Any) -> Any:
        raise AssertionError("the digest variant must not run when evidence is off")

    for obj in off.unity_file.objects:
        obj.read_typetree_with_digest = fail  # type: ignore[method-assign]
    monkeypatch.setattr(sync_worker, "_load_unity_bundle", lambda *_args: off.unity_file)
    exported_off, facts_off = off.extract()
    on = _World(tmp_path / "on", monkeypatch)
    exported_on, facts_on = on.extract(collect_model3d_evidence=True)

    assert off.loader.calls == []
    assert len(on.loader.calls) == 1
    assert _files(off.root) == _files(on.root)
    assert [Path(path).relative_to(off.root) for path in exported_off] == [
        Path(path).relative_to(on.root) for path in exported_on
    ]
    assert facts_off.object_records == facts_on.object_records
    assert facts_off.animation_clip_coverage == facts_on.animation_clip_coverage
    assert facts_off.fbx_exports == facts_on.fbx_exports
    # Pin the legacy serialization itself.
    assert (off.root / BUNDLE / "animation" / "idle.anim").read_bytes() == (
        b'{\n  "m_Name": "idle"\n}'
    )


def test_a_non_evidence_object_overwriting_a_path_drops_the_earlier_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _World(tmp_path, monkeypatch)
    monkeypatch.setitem(NATIVE, 31, '{"m_Name":"material"}')
    material = _Object(21, 31, "Material", {"m_Name": "material"})
    texture = _Object(28, 32, "Texture2D", {})
    world.unity_file.container = {
        f"{BASE}/{BUNDLE}/scene/x.png": material,
        f"{BASE}/{BUNDLE}/scene/x.odd": texture,
    }
    world.unity_file.objects = [material, texture]
    monkeypatch.setattr(unity_objects, "render_image_asset", lambda _obj: object())

    def write_png(_image, save_path, _formats, **_kwargs):
        png_path = save_path.with_suffix(".png")
        png_path.write_bytes(b"png")
        return [png_path]

    monkeypatch.setattr(unity_objects, "save_image_formats", write_png)

    facts = _capture_facts(world)

    assert facts.capture is not None
    assert f"{BUNDLE}/scene/x.png" not in facts.capture.objects
    assert [fact.unity_type for fact in facts.object_records] == ["Texture2D"]


def test_a_failed_non_container_clip_write_leaves_no_capture_fact_or_file(tmp_path: Path) -> None:
    def clip(path_id: int, native_json: Digest | None) -> unity_objects._PreparedAnimationClip:
        relative = f"{BUNDLE}/model3d-clips/1-{path_id}.anim"
        return unity_objects._PreparedAnimationClip(
            identity=(1, path_id),
            animation_clip_name=f"clip{path_id}",
            payload=b'{"m_Name": "clip"}\n',
            relative_path=relative,
            output_path=tmp_path / relative,
            native_json=native_json,
        )

    facts = unity_objects.UnityObjectExtractionFacts(captures={})
    exported: list[Path] = []

    # The second clip has no native digest, so the write fails after the first was captured.
    prepared = [clip(7, Digest.of(b"{}")), clip(8, None)]
    with pytest.raises(ValueError, match="no native JSON digest"):
        unity_objects._write_non_container_animation_clips(
            prepared, tmp_path, BUNDLE, exported, facts
        )

    assert facts.captures == {}
    assert facts.records == []
    assert exported == []
    assert not list(tmp_path.rglob("*.anim"))


# --- refusals --------------------------------------------------------------------------------------


def test_evidence_off_never_touches_the_snapshot_loader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _World(tmp_path, monkeypatch)
    monkeypatch.setattr(sync_worker, "_load_unity_bundle", lambda *_args: world.unity_file)

    _exported, facts = world.extract()

    assert world.loader.calls == []
    assert facts.capture is None
    assert facts.evidence is None


def test_evidence_requires_fact_collection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(tmp_path, monkeypatch)
    extraction = bundle_module.extract_asset_bundle(
        AnyPath(world.bundle_path),
        {"bundleName": BUNDLE},
        AnyPath(world.root),
        unity_version=UNITY_VERSION,
        config=world.config,
        collect_model3d_evidence=True,
    )

    with pytest.raises(Model3DEvidenceError, match="fact collection"):
        asyncio.run(extraction)

    assert world.loader.calls == []


def test_the_worker_refuses_evidence_without_fact_collection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _World(tmp_path, monkeypatch)
    bundle_path = world.bundle_path.as_posix()
    root = world.root.as_posix()

    with pytest.raises(Model3DEvidenceError, match="fact collection"):
        sync_worker._extract_bundle_files_sync(
            bundle_path,
            {"bundleName": BUNDLE},
            root,
            UNITY_VERSION,
            ("png",),
            collect_model3d_evidence=True,  # type: ignore[arg-type]  # the refusal is at runtime
        )

    assert world.loader.calls == []


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"error": RuntimeError("budget exceeded")}, id="loader-refusal"),
        pytest.param({"sha256": "b" * 64}, id="loader-digest-differs"),
        pytest.param({"size": 1}, id="loader-size-differs"),
        pytest.param({"budget": {}}, id="loader-budget-unreadable"),
    ],
)
def test_a_refusing_loader_fails_the_bundle_without_a_path_loader_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, overrides: dict[str, Any]
) -> None:
    world = _World(tmp_path, monkeypatch, **overrides)
    monkeypatch.setattr(
        sync_worker,
        "_load_unity_bundle",
        lambda *_args: pytest.fail("the path loader must not be used as a fallback"),
    )

    with pytest.raises(Model3DEvidenceError):
        world.extract(collect_model3d_evidence=True)

    assert list(world.root.iterdir()) == []


def test_bytes_that_disagree_with_their_own_unityfs_header_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _World(tmp_path, monkeypatch)
    world.bundle_path.write_bytes(_unityfs(256, declared=255))

    with pytest.raises(Model3DEvidenceError, match="UnityFS"):
        world.extract(collect_model3d_evidence=True)

    assert world.loader.calls == []


def test_a_symlinked_bundle_path_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _World(tmp_path, monkeypatch)
    real = world.bundle_path.with_name("real.bundle")
    os.replace(world.bundle_path, real)
    world.bundle_path.symlink_to(real)

    with pytest.raises(Model3DEvidenceError):
        world.extract(collect_model3d_evidence=True)

    assert world.loader.calls == []


# --- finalization ----------------------------------------------------------------------------------


def _capture_facts(world: _World) -> sync_worker.Model3DExtractionFacts:
    *_jobs, facts = sync_worker._extract_bundle_files_sync(
        world.bundle_path.as_posix(),
        {"bundleName": BUNDLE, "_enable_model3d_fbx_export": False},
        world.root.as_posix(),
        UNITY_VERSION,
        ("png",),
        collect_model3d_facts=True,
        collect_model3d_evidence=True,
    )
    return facts


def test_finalization_records_only_surviving_facts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _World(tmp_path, monkeypatch)
    facts = _capture_facts(world)
    survivors = tuple(fact for fact in facts.object_records if fact.unity_type != "Avatar")

    finalized = bundle_module._finalize_model3d_evidence(replace(facts, object_records=survivors))

    assert finalized.evidence is not None
    assert finalized.capture is None
    assert {row["unity_type"] for row in finalized.evidence.to_document()["objects"]} == {
        "AnimationClip"
    }


@pytest.mark.parametrize(
    "damage",
    [
        pytest.param("missing", id="no-capture-for-a-fact"),
        pytest.param("identity", id="capture-for-another-object"),
        pytest.param("type", id="capture-of-another-type"),
    ],
)
def test_finalization_refuses_a_fact_without_a_matching_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    world = _World(tmp_path, monkeypatch)
    facts = _capture_facts(world)
    assert facts.capture is not None
    path = f"{BUNDLE}/fbx/avatar.json"
    objects = dict(facts.capture.objects)
    if damage == "missing":
        del objects[path]
    elif damage == "identity":
        objects[path] = replace(objects[path], path_id=999)
    else:
        objects[path] = replace(objects[path], unity_type="Material")
    broken = replace(facts, capture=replace(facts.capture, objects=objects))

    with pytest.raises(Model3DEvidenceError, match="no matching object capture"):
        bundle_module._finalize_model3d_evidence(broken)


def test_finalization_without_a_capture_is_the_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _World(tmp_path, monkeypatch)
    facts = replace(_capture_facts(world), capture=None)
    assert bundle_module._finalize_model3d_evidence(facts) is facts


def test_evidence_documents_are_json_serializable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _World(tmp_path, monkeypatch)
    _exported, facts = world.extract(collect_model3d_evidence=True)
    assert facts.evidence is not None
    json.dumps(facts.evidence.to_document())
