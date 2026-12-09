from __future__ import annotations

import asyncio
import json
import pickle
from pathlib import Path
from types import SimpleNamespace

import pytest

from updater.extract import bundle as bundle_module
from updater.extract import sync_worker, unity_objects
from updater.unity_rs_adapter import FbxPayload, ModelFilePayload

_CONTAINER_BASE = "assets/sekai/assetbundle/resources/ondemand"


class _Object:
    def __init__(
        self,
        *,
        class_id: int,
        path_id: int,
        tree: dict,
        type_name: str | None = None,
        file_index: int = 0,
        name: str | None = None,
    ) -> None:
        self.class_id = class_id
        self.path_id = path_id
        self.file_index = file_index
        self.type = SimpleNamespace(name=type_name or str(class_id))
        self.name = name
        self._tree = tree

    def read_typetree(self) -> dict:
        return self._tree


class _UnityFile:
    def __init__(self, container: dict[str, _Object], objects: list[_Object] | None = None):
        self.container = container
        self.objects = objects if objects is not None else list(container.values())


def _container_path(name: str) -> str:
    return f"{_CONTAINER_BASE}/{name}"


def _extract_facts(unity_file: _UnityFile, tmp_path: Path, bundle_name: str = "bundle"):
    facts = unity_objects.UnityObjectExtractionFacts()
    exported, _acb, _movie = unity_objects.extract_unity_objects(
        unity_file,
        tmp_path,
        ("png",),
        live2d_bundle=False,
        extraction_facts=facts,
        bundle_name=bundle_name,
    )
    return exported, facts


def test_written_object_facts_use_unity_types_and_clip_typetree_name(tmp_path: Path) -> None:
    avatar = _Object(class_id=90, path_id=11, tree={"m_Name": "Avatar object"})
    material = _Object(class_id=21, path_id=12, tree={"m_Name": "Material"})
    game_object = _Object(class_id=1, path_id=13, tree={"m_Name": "GameObject"})
    clip = _Object(
        class_id=74,
        path_id=14,
        tree={"m_Name": "Actual clip name"},
        type_name="AnimationClip",
        name="stale native name",
    )
    unity_file = _UnityFile(
        {
            _container_path("characters/hero.fbx"): avatar,
            _container_path("materials/hero.mat"): material,
            _container_path("scene/hero.asset"): game_object,
            _container_path("animation/renamed.anim"): clip,
        }
    )

    exported, facts = _extract_facts(unity_file, tmp_path, "live_pv/models/hero")

    records = {record.unity_type: record for record in facts.records}
    assert set(records) == {"Avatar", "Material", "GameObject", "AnimationClip"}
    assert records["Avatar"].path == "characters/hero.fbx"
    assert records["Avatar"].identity == ("live_pv/models/hero", 0, 11)
    assert records["AnimationClip"].animation_clip_name == "Actual clip name"
    assert records["AnimationClip"].path == "animation/renamed.anim"
    assert len(exported) == 4
    assert all((tmp_path / record.path).is_file() for record in facts.records)
    assert facts.animation_clip_coverage is not None
    assert facts.animation_clip_coverage.complete is False


def test_successfully_written_texture_facts_use_contract_collection_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    texture = _Object(class_id=28, path_id=15, tree={}, type_name="Texture2D")
    unity_file = _UnityFile({_container_path("texture.odd"): texture})
    monkeypatch.setattr(unity_objects, "render_image_asset", lambda _obj: object())

    def write_png(_image, save_path, _formats, **_kwargs):
        png_path = save_path.with_suffix(".png")
        png_path.write_bytes(b"png")
        return [png_path]

    monkeypatch.setattr(unity_objects, "save_image_formats", write_png)

    _exported, facts = _extract_facts(unity_file, tmp_path)

    assert len(facts.records) == 1
    assert facts.records[0].unity_type == "Texture2D"
    assert facts.records[0].identity == ("bundle", 0, 15)
    assert facts.records[0].path == "texture.png"
    assert facts.animation_clip_coverage is not None
    grouped_facts = sync_worker.Model3DExtractionFacts(
        object_records=tuple(facts.records),
        animation_clip_coverage=facts.animation_clip_coverage,
        fbx_exports=(),
    )
    assert grouped_facts.textures == ()
    assert grouped_facts.unity_texture_records == tuple(facts.records)
    assert (
        grouped_facts.avatars
        == grouped_facts.materials
        == grouped_facts.prefabs
        == grouped_facts.animation_clips
        == ()
    )


def test_manifest_textures_include_only_direct_pngs_from_successful_fbx_exports() -> None:
    facts = sync_worker.Model3DExtractionFacts(
        object_records=(
            unity_objects.UnityObjectFact(
                path="ordinary.png",
                unity_type="Texture2D",
                identity=("bundle", 0, 90),
            ),
        ),
        animation_clip_coverage=unity_objects.AnimationClipCoverage(
            scope="container_entries_only",
            container_animation_clip_count=0,
            non_container_animation_clip_count=0,
            complete=False,
            diagnostic="container-only report",
        ),
        fbx_exports=(
            sync_worker.FbxExportFact(
                bundle_name="bundle",
                status="written",
                model_path="bundle/fbx/model.fbx",
                texture_paths=(
                    "bundle/fbx/albedo.png",
                    "bundle/fbx/nested/ignored.png",
                    "bundle/fbx/roughness.jpg",
                ),
            ),
            sync_worker.FbxExportFact(
                bundle_name="skipped",
                status="skipped",
                texture_paths=("skipped/fbx/not-written.png",),
            ),
        ),
    )

    assert facts.textures == ("bundle/fbx/albedo.png",)


def test_same_clip_name_at_different_paths_keeps_distinct_object_identities(
    tmp_path: Path,
) -> None:
    left = _Object(class_id=74, path_id=20, tree={"m_Name": "shared"}, type_name="AnimationClip")
    right = _Object(class_id=74, path_id=21, tree={"m_Name": "shared"}, type_name="AnimationClip")
    unity_file = _UnityFile(
        {
            _container_path("left/shared.anim"): left,
            _container_path("right/shared.anim"): right,
        }
    )

    _exported, facts = _extract_facts(unity_file, tmp_path)

    assert {record.path for record in facts.records} == {
        "left/shared.anim",
        "right/shared.anim",
    }
    assert {record.identity for record in facts.records} == {
        ("bundle", 0, 20),
        ("bundle", 0, 21),
    }
    assert {record.animation_clip_name for record in facts.records} == {"shared"}


def test_successful_output_path_conflict_replaces_stale_type_fact(tmp_path: Path) -> None:
    previous = _Object(class_id=21, path_id=60, tree={"m_Name": "previous material"})
    replacement = _Object(class_id=1, path_id=61, tree={"m_Name": "replacement object"})
    unity_file = _UnityFile(
        {
            _container_path("shared.asset"): previous,
            "assets/sekai/builtinassets/assetbundle/resources/shared.asset": replacement,
        }
    )

    exported, facts = _extract_facts(unity_file, tmp_path)

    assert len(exported) == 2
    assert len(set(exported)) == 1
    assert len(facts.records) == 1
    assert facts.records[0].path == "shared.asset"
    assert facts.records[0].unity_type == "GameObject"
    assert facts.records[0].identity == ("bundle", 0, 61)
    assert json.loads((tmp_path / "shared.asset").read_text()) == {"m_Name": "replacement object"}


@pytest.mark.parametrize(
    ("class_id", "type_name"),
    [(90, "Avatar"), (21, "Material"), (1, "GameObject"), (74, "AnimationClip")],
)
def test_collect_mode_fails_closed_when_supported_object_identity_is_unavailable(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    class_id: int,
    type_name: str,
) -> None:
    obj = _Object(
        class_id=class_id,
        path_id=70,
        tree={"m_Name": "clip"},
        type_name=type_name,
    )
    del obj.file_index
    del obj.path_id
    unity_file = _UnityFile({_container_path("identity.asset"): obj})
    legacy_root = tmp_path / "legacy"
    legacy_root.mkdir()
    # Legacy extraction remains unchanged when fact collection is off.
    unity_objects.extract_unity_objects(unity_file, legacy_root, ("png",), live2d_bundle=False)

    collect_root = tmp_path / "collect"
    collect_root.mkdir()
    facts = unity_objects.UnityObjectExtractionFacts()
    with pytest.raises(ValueError, match="stable Unity identity unavailable"):
        unity_objects.extract_unity_objects(
            unity_file,
            collect_root,
            ("png",),
            live2d_bundle=False,
            extraction_facts=facts,
            bundle_name="bundle",
        )

    assert "stable Unity identity is unavailable" in caplog.text
    assert facts.records == []


def test_collect_mode_rejects_empty_bundle_identity(tmp_path: Path) -> None:
    obj = _Object(class_id=90, path_id=71, tree={"m_Name": "avatar"})
    unity_file = _UnityFile({_container_path("avatar.asset"): obj})
    facts = unity_objects.UnityObjectExtractionFacts()

    with pytest.raises(ValueError, match="stable Unity identity unavailable"):
        unity_objects.extract_unity_objects(
            unity_file,
            tmp_path,
            ("png",),
            live2d_bundle=False,
            extraction_facts=facts,
            bundle_name="",
        )


def test_failed_object_write_and_skipped_mesh_emit_no_object_fact(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    avatar = _Object(class_id=90, path_id=30, tree={"m_Name": "avatar"})
    failed_file = _UnityFile({_container_path("failed.asset"): avatar})
    failed_facts = unity_objects.UnityObjectExtractionFacts()
    failure_root = tmp_path / "failure"
    failure_root.mkdir()

    def fail_write(_path, _data):
        raise OSError("disk full")

    monkeypatch.setattr(unity_objects, "atomic_write_bytes", fail_write)
    with pytest.raises(OSError, match="disk full"):
        unity_objects.extract_unity_objects(
            failed_file,
            failure_root,
            ("png",),
            live2d_bundle=False,
            extraction_facts=failed_facts,
            bundle_name="bundle",
        )
    assert failed_facts.records == []

    mesh = _Object(class_id=43, path_id=31, tree={"m_Name": "unsupported"}, type_name="Mesh")
    skipped_file = _UnityFile({_container_path("skipped.mesh"): mesh})
    monkeypatch.undo()
    skip_root = tmp_path / "skip"
    skip_root.mkdir()
    _exported, skipped_facts = _extract_facts(skipped_file, skip_root)
    assert skipped_facts.records == []


def test_worker_exports_non_container_animation_and_reports_scoped_coverage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    container_clip = _Object(
        class_id=74, path_id=40, tree={"m_Name": "listed"}, type_name="AnimationClip"
    )
    hidden_clip = _Object(
        class_id=74, path_id=41, tree={"m_Name": "not-listed"}, type_name="AnimationClip"
    )
    unity_file = _UnityFile(
        {_container_path("anim/listed.anim"): container_clip}, [container_clip, hidden_clip]
    )
    monkeypatch.setattr(sync_worker, "_load_unity_bundle", lambda *_args: unity_file)

    result = sync_worker._extract_bundle_files_sync(
        "input.bundle",
        {"bundleName": "animations", "_enable_model3d_fbx_export": False},
        tmp_path.as_posix(),
        "2022.3",
        ("png",),
        collect_model3d_facts=True,
    )

    exported, audio_jobs, video_jobs, facts = result
    assert audio_jobs == [] and video_jobs == []
    assert len(exported) == 2
    assert {record.animation_clip_name for record in facts.object_records} == {
        "listed",
        "not-listed",
    }
    assert facts.animation_clip_coverage.scope == "loaded_serialized_objects_table"
    assert facts.animation_clip_coverage.container_animation_clip_count == 1
    assert facts.animation_clip_coverage.non_container_animation_clip_count == 1
    assert facts.animation_clip_coverage.complete is False
    assert "not a complete AnimationClip inventory" in facts.animation_clip_coverage.diagnostic
    assert "successfully loaded serialized object table" in facts.animation_clip_coverage.diagnostic
    assert facts.fbx_exports[0].status == "disabled"
    pickle.dumps(facts)


def test_non_container_clips_use_identity_paths_and_real_typetree_names(tmp_path: Path) -> None:
    first = _Object(
        class_id=74,
        path_id=-40,
        file_index=2,
        tree={"m_Name": "shared clip", "m_EditorCurves": []},
        type_name="AnimationClip",
    )
    second = _Object(
        class_id=74,
        path_id=41,
        file_index=3,
        tree={"m_Name": "shared clip"},
        type_name="AnimationClip",
    )
    unity_file = _UnityFile({}, [first, second])

    exported, facts = _extract_facts(unity_file, tmp_path, "models/hero")

    expected = {
        "models/hero/model3d-clips/2--40.anim",
        "models/hero/model3d-clips/3-41.anim",
    }
    assert {path.relative_to(tmp_path).as_posix() for path in exported} == expected
    assert {record.path for record in facts.records} == expected
    assert {record.identity for record in facts.records} == {
        ("models/hero", 2, -40),
        ("models/hero", 3, 41),
    }
    assert {record.animation_clip_name for record in facts.records} == {"shared clip"}
    assert all(
        json.loads((tmp_path / path).read_text())["m_Name"] == "shared clip" for path in expected
    )
    assert facts.animation_clip_coverage is not None
    assert facts.animation_clip_coverage.complete is False
    assert "successfully loaded serialized object table" in facts.animation_clip_coverage.diagnostic


def test_non_container_clip_output_collision_preserves_existing_bytes(tmp_path: Path) -> None:
    clip = _Object(class_id=74, path_id=50, tree={"m_Name": "clip"})
    target = tmp_path / "bundle/model3d-clips/0-50.anim"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"existing output")
    facts = unity_objects.UnityObjectExtractionFacts()

    with pytest.raises(FileExistsError, match="already exists"):
        unity_objects.extract_unity_objects(
            _UnityFile({}, [clip]),
            tmp_path,
            ("png",),
            live2d_bundle=False,
            extraction_facts=facts,
            bundle_name="bundle",
        )

    assert target.read_bytes() == b"existing output"
    assert facts.records == []


def test_non_container_clip_identity_is_required_before_writing(tmp_path: Path) -> None:
    clip = _Object(class_id=74, path_id=51, tree={"m_Name": "clip"})
    del clip.file_index

    with pytest.raises(ValueError, match="stable Unity identity unavailable"):
        _extract_facts(_UnityFile({}, [clip]), tmp_path)

    assert not (tmp_path / "bundle").exists()


def test_non_container_clip_requires_typetree_m_name(tmp_path: Path) -> None:
    clip = _Object(class_id=74, path_id=52, tree={"clipName": "filename is not a name"})

    with pytest.raises(ValueError, match="valid string m_Name"):
        _extract_facts(_UnityFile({}, [clip]), tmp_path)

    assert not (tmp_path / "bundle").exists()


def test_non_container_clip_typetree_size_is_checked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clip = _Object(class_id=74, path_id=58, tree={"m_Name": "clip"})
    monkeypatch.setattr(unity_objects, "_MAX_MODEL3D_CLIP_JSON_BYTES", 1)

    with pytest.raises(ValueError, match="output limit"):
        _extract_facts(_UnityFile({}, [clip]), tmp_path)

    assert not (tmp_path / "bundle").exists()


def test_non_container_clip_decode_failure_is_not_swallowed(tmp_path: Path) -> None:
    clip = _Object(class_id=74, path_id=53, tree={"m_Name": "clip"})

    def fail_decode() -> dict:
        raise RuntimeError("typetree decode failed")

    clip.read_typetree = fail_decode
    with pytest.raises(ValueError, match="failed to decode AnimationClip"):
        _extract_facts(_UnityFile({}, [clip]), tmp_path)

    assert not (tmp_path / "bundle").exists()


def test_non_container_clip_write_failure_rolls_back_staged_and_published_outputs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clips = [
        _Object(class_id=74, path_id=54 + index, tree={"m_Name": f"clip-{index}"})
        for index in range(2)
    ]
    facts = unity_objects.UnityObjectExtractionFacts()
    original_write = unity_objects.atomic_write_bytes
    writes = 0

    def fail_second_stage(path: Path, data: bytes) -> Path:
        nonlocal writes
        writes += 1
        original_write(path, data)
        if writes == 2:
            raise OSError("disk full")
        return path

    monkeypatch.setattr(unity_objects, "atomic_write_bytes", fail_second_stage)
    with pytest.raises(OSError, match="disk full"):
        unity_objects.extract_unity_objects(
            _UnityFile({}, clips),
            tmp_path,
            ("png",),
            live2d_bundle=False,
            extraction_facts=facts,
            bundle_name="bundle",
        )

    assert facts.records == []
    assert not (tmp_path / "bundle").exists()
    assert list(tmp_path.rglob("*.stage")) == []


def test_non_container_clip_publish_failure_rolls_back_prior_clip_outputs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clips = [
        _Object(class_id=74, path_id=59 + index, tree={"m_Name": f"clip-{index}"})
        for index in range(2)
    ]
    original_link = unity_objects.os.link
    links = 0

    def fail_second_link(source, target, *args, **kwargs) -> None:
        nonlocal links
        links += 1
        if links == 2:
            raise OSError("publish failed")
        original_link(source, target, *args, **kwargs)

    monkeypatch.setattr(unity_objects.os, "link", fail_second_link)
    with pytest.raises(OSError, match="publish failed"):
        _extract_facts(_UnityFile({}, clips), tmp_path)

    assert not (tmp_path / "bundle").exists()
    assert list(tmp_path.rglob("*.stage")) == []


def test_concurrent_clip_output_creation_is_not_overwritten(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clip = _Object(class_id=74, path_id=61, tree={"m_Name": "clip"})
    target = tmp_path / "bundle/model3d-clips/0-61.anim"
    target.parent.mkdir(parents=True)
    original_link = unity_objects.os.link

    def another_worker_wins(source, destination, *args, **kwargs) -> None:
        Path(destination).write_bytes(b"concurrent output")
        original_link(source, destination, *args, **kwargs)

    monkeypatch.setattr(unity_objects.os, "link", another_worker_wins)
    with pytest.raises(FileExistsError):
        _extract_facts(_UnityFile({}, [clip]), tmp_path)

    assert target.read_bytes() == b"concurrent output"
    assert list(tmp_path.rglob("*.stage")) == []


def test_default_extraction_does_not_scan_or_export_object_table_clips(
    tmp_path: Path,
) -> None:
    clip = _Object(class_id=74, path_id=55, tree={"m_Name": "hidden"})
    calls = 0

    def unexpected_decode() -> dict:
        nonlocal calls
        calls += 1
        raise AssertionError("legacy extraction must not decode non-container clips")

    clip.read_typetree = unexpected_decode
    unity_objects.extract_unity_objects(
        _UnityFile({}, [clip]), tmp_path, ("png",), live2d_bundle=False
    )

    assert calls == 0
    assert not (tmp_path / "bundle").exists()


def test_duplicate_container_clip_reference_fails_before_writing(tmp_path: Path) -> None:
    clip = _Object(class_id=74, path_id=56, tree={"m_Name": "clip"})
    unity_file = _UnityFile(
        {
            _container_path("animation/first.anim"): clip,
            _container_path("animation/second.anim"): clip,
        },
        [clip],
    )

    with pytest.raises(ValueError, match="multiple container references"):
        _extract_facts(unity_file, tmp_path)

    assert not list(tmp_path.rglob("*.anim"))


def test_duplicate_loaded_clip_identity_fails_before_writing(tmp_path: Path) -> None:
    first = _Object(class_id=74, path_id=57, tree={"m_Name": "first"})
    second = _Object(class_id=74, path_id=57, tree={"m_Name": "second"})

    with pytest.raises(ValueError, match="repeats AnimationClip identity"):
        _extract_facts(_UnityFile({}, [first, second]), tmp_path)

    assert not (tmp_path / "bundle").exists()


def test_animation_coverage_matches_different_wrappers_by_unity_identity(
    tmp_path: Path,
) -> None:
    container_clip = _Object(
        class_id=74, path_id=42, tree={"m_Name": "container"}, type_name="AnimationClip"
    )
    table_wrapper = _Object(
        class_id=74, path_id=42, tree={"m_Name": "table wrapper"}, type_name="AnimationClip"
    )
    unity_file = _UnityFile({_container_path("anim/shared.anim"): container_clip}, [table_wrapper])

    _exported, facts = _extract_facts(unity_file, tmp_path)

    assert facts.animation_clip_coverage is not None
    assert facts.animation_clip_coverage.container_animation_clip_count == 1
    assert facts.animation_clip_coverage.non_container_animation_clip_count == 0


def test_animation_coverage_keeps_non_container_count_unknown_without_object_table(
    tmp_path: Path,
) -> None:
    clip = _Object(class_id=74, path_id=43, tree={"m_Name": "listed"}, type_name="AnimationClip")
    unity_file = _UnityFile({_container_path("anim/listed.anim"): clip})
    del unity_file.objects

    _exported, facts = _extract_facts(unity_file, tmp_path)

    assert facts.animation_clip_coverage is not None
    assert facts.animation_clip_coverage.non_container_animation_clip_count is None
    assert "object table is unavailable" in facts.animation_clip_coverage.diagnostic


def test_mixed_worker_result_separates_object_and_written_fbx_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    material = _Object(class_id=21, path_id=50, tree={"m_Name": "body"})
    unity_file = _UnityFile({_container_path("materials/body.mat"): material})
    monkeypatch.setattr(sync_worker, "_load_unity_bundle", lambda *_args: unity_file)
    monkeypatch.setattr(sync_worker, "_has_mesh_scene", lambda *_args: True)
    monkeypatch.setattr(
        sync_worker,
        "_read_fbx_with_textures",
        lambda *_args, **_kwargs: FbxPayload(
            b"fbx",
            (ModelFilePayload("albedo.png", b"png"),),
            ("missing.png",),
        ),
    )

    result = sync_worker._extract_bundle_files_sync(
        "input.bundle",
        {"bundleName": "models/body", "_enable_model3d_fbx_export": True},
        tmp_path.as_posix(),
        "2022.3",
        ("png",),
        collect_model3d_facts=True,
    )

    exported, _audio_jobs, _video_jobs, facts = result
    assert facts.object_records[0].unity_type == "Material"
    assert facts.object_records[0].path == "materials/body.mat"
    assert facts.fbx_exports == (
        sync_worker.FbxExportFact(
            bundle_name="models/body",
            status="written",
            model_path="models/body/fbx/model.fbx",
            texture_paths=("models/body/fbx/albedo.png",),
            skipped_texture_names=("missing.png",),
        ),
    )
    assert facts.textures == ("models/body/fbx/albedo.png",)
    assert (tmp_path / "models/body/fbx/model.fbx").as_posix() in exported
    assert (tmp_path / "models/body/fbx/albedo.png").as_posix() in exported


def test_successful_fbx_overwrite_removes_conflicting_object_fact(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    material = _Object(class_id=21, path_id=55, tree={"m_Name": "stale material"})
    unity_file = _UnityFile({_container_path("models/body/fbx/model.fbx"): material})
    monkeypatch.setattr(sync_worker, "_load_unity_bundle", lambda *_args: unity_file)
    monkeypatch.setattr(sync_worker, "_has_mesh_scene", lambda *_args: True)
    monkeypatch.setattr(
        sync_worker,
        "_read_fbx_with_textures",
        lambda *_args, **_kwargs: FbxPayload(b"fbx", (), ()),
    )

    result = sync_worker._extract_bundle_files_sync(
        "input.bundle",
        {"bundleName": "models/body", "_enable_model3d_fbx_export": True},
        tmp_path.as_posix(),
        "2022.3",
        ("png",),
        collect_model3d_facts=True,
    )

    _exported, _audio_jobs, _video_jobs, facts = result
    assert facts.object_records == ()
    assert facts.fbx_exports[0].model_path == "models/body/fbx/model.fbx"
    assert (tmp_path / "models/body/fbx/model.fbx").read_bytes() == b"fbx"


def test_unsupported_fbx_attempt_is_reported_as_skipped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    unity_file = _UnityFile({})
    monkeypatch.setattr(sync_worker, "_load_unity_bundle", lambda *_args: unity_file)
    monkeypatch.setattr(sync_worker, "_has_mesh_scene", lambda *_args: True)
    monkeypatch.setattr(
        sync_worker,
        "_read_fbx_with_textures",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(NotImplementedError("unsupported rig")),
    )

    result = sync_worker._extract_bundle_files_sync(
        "input.bundle",
        {"bundleName": "models/skipped", "_enable_model3d_fbx_export": True},
        tmp_path.as_posix(),
        "2022.3",
        ("png",),
        collect_model3d_facts=True,
    )

    _exported, _audio_jobs, _video_jobs, facts = result
    assert facts.fbx_exports[0].status == "skipped"
    assert facts.fbx_exports[0].model_path is None
    assert facts.fbx_exports[0].texture_paths == ()
    assert facts.fbx_exports[0].diagnostic == "unsupported rig"


def test_failed_fbx_write_rolls_back_without_a_success_fact(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    payload = FbxPayload(
        b"fbx",
        (ModelFilePayload("first.png", b"first"), ModelFilePayload("second.png", b"second")),
        (),
    )
    monkeypatch.setattr(sync_worker, "_read_fbx_with_textures", lambda *_args, **_kwargs: payload)
    original_write = sync_worker.atomic_write_bytes

    def fail_second_texture(path, data):
        original_write(path, data)
        if path.name == "second.png":
            raise OSError("disk full")

    monkeypatch.setattr(sync_worker, "atomic_write_bytes", fail_second_texture)
    exported: list[Path] = []
    facts: list[sync_worker.FbxExportFact] = []

    with pytest.raises(OSError, match="disk full"):
        sync_worker._export_model_fbx(
            SimpleNamespace(), tmp_path, "bundle", exported, fbx_facts=facts
        )

    assert exported == []
    assert facts == []
    assert not (tmp_path / "bundle" / "fbx").exists()


def test_async_bundle_can_return_pickle_safe_facts_to_main_process(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    output = tmp_path / "model.json"
    output.write_text("{}")
    facts = sync_worker.Model3DExtractionFacts(
        object_records=(
            unity_objects.UnityObjectFact(
                path="model.json",
                unity_type="GameObject",
                identity=("bundle", 0, 90),
            ),
        ),
        animation_clip_coverage=unity_objects.AnimationClipCoverage(
            scope="container_entries_only",
            container_animation_clip_count=0,
            non_container_animation_clip_count=0,
            complete=False,
            diagnostic="container-only report",
        ),
        fbx_exports=(),
    )
    monkeypatch.setattr(bundle_module, "_resolve_extract_pool", lambda *_args: None)
    monkeypatch.setattr(
        bundle_module,
        "_extract_bundle_files_sync",
        lambda *_args, **_kwargs: ([output.as_posix()], [], [], facts),
    )

    async def no_outputs(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr(bundle_module, "_append_audio_outputs", no_outputs)
    monkeypatch.setattr(bundle_module, "_append_video_outputs", no_outputs)
    monkeypatch.setattr(bundle_module, "_cleanup_extracted_files", no_outputs)
    result = asyncio.run(
        bundle_module.extract_asset_bundle(
            bundle_module.Path("input.bundle"),
            {"bundleName": "bundle"},
            bundle_module.Path(tmp_path.as_posix()),
            config=SimpleNamespace(UPDATER_MODE="assets", ENABLE_MODEL3D_FBX_EXPORT=False),
            collect_model3d_facts=True,
        )
    )

    assert isinstance(result, tuple)
    exported_files, returned_facts = result
    assert [path.as_posix() for path in exported_files] == [output.as_posix()]
    assert returned_facts == facts


def test_bundle_filters_cleaned_and_missing_fact_paths_but_keeps_successful_fbx(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    relative_files = (
        "discard.bytes",
        "kept.json",
        "ghost.json",
        "bundle/fbx/model.fbx",
        "bundle/fbx/albedo.png",
        "bundle/fbx/gone.png",
        "bundle/fbx/not-listed.png",
    )
    for relative in relative_files:
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"data")

    facts = sync_worker.Model3DExtractionFacts(
        object_records=(
            unity_objects.UnityObjectFact("discard.bytes", "Avatar", ("bundle", 0, 1)),
            unity_objects.UnityObjectFact("kept.json", "Material", ("bundle", 0, 2)),
            unity_objects.UnityObjectFact("ghost.json", "GameObject", ("bundle", 0, 3)),
            unity_objects.UnityObjectFact("bundle/fbx/gone.png", "Texture2D", ("bundle", 0, 4)),
        ),
        animation_clip_coverage=unity_objects.AnimationClipCoverage(
            scope="container_entries_only",
            container_animation_clip_count=0,
            non_container_animation_clip_count=0,
            complete=False,
            diagnostic="container-only report",
        ),
        fbx_exports=(
            sync_worker.FbxExportFact(
                bundle_name="bundle",
                status="written",
                model_path="bundle/fbx/model.fbx",
                texture_paths=(
                    "bundle/fbx/albedo.png",
                    "bundle/fbx/gone.png",
                    "bundle/fbx/not-listed.png",
                ),
            ),
        ),
    )
    exported = [
        (tmp_path / relative).as_posix()
        for relative in (
            "discard.bytes",
            "kept.json",
            "bundle/fbx/model.fbx",
            "bundle/fbx/albedo.png",
            "bundle/fbx/gone.png",
        )
    ]
    monkeypatch.setattr(bundle_module, "_resolve_extract_pool", lambda *_args: None)
    monkeypatch.setattr(
        bundle_module,
        "_extract_bundle_files_sync",
        lambda *_args, **_kwargs: (exported, [], [], facts),
    )

    async def no_outputs(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr(bundle_module, "_append_audio_outputs", no_outputs)
    monkeypatch.setattr(bundle_module, "_append_video_outputs", no_outputs)
    cleanup = bundle_module._cleanup_extracted_files

    async def cleanup_then_remove_one_png(exported_files, root) -> None:
        await cleanup(exported_files, root)
        await (root / "bundle/fbx/gone.png").unlink()

    monkeypatch.setattr(bundle_module, "_cleanup_extracted_files", cleanup_then_remove_one_png)
    result = asyncio.run(
        bundle_module.extract_asset_bundle(
            bundle_module.Path("input.bundle"),
            {"bundleName": "bundle"},
            bundle_module.Path(tmp_path.as_posix()),
            config=SimpleNamespace(UPDATER_MODE="assets", ENABLE_MODEL3D_FBX_EXPORT=False),
            collect_model3d_facts=True,
        )
    )

    assert isinstance(result, tuple)
    _exported_files, returned_facts = result
    assert not (tmp_path / "discard.bytes").exists()
    assert [fact.path for fact in returned_facts.object_records] == ["kept.json"]
    assert returned_facts.fbx_exports == (
        sync_worker.FbxExportFact(
            bundle_name="bundle",
            status="written",
            model_path="bundle/fbx/model.fbx",
            texture_paths=("bundle/fbx/albedo.png",),
        ),
    )
    assert returned_facts.textures == ("bundle/fbx/albedo.png",)
