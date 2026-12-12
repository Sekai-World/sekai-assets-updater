from __future__ import annotations

from pathlib import Path

import pytest

from updater.extract.sync_worker import FbxExportFact, Model3DExtractionFacts
from updater.extract.unity_objects import AnimationClipCoverage, UnityObjectFact
from updater.model3d_producer import (
    Model3DProducerError,
    produce_bundle_publication_candidate,
)

BUNDLE = "models/char/hero"


def _coverage(
    container_count: int,
    non_container_count: int | None = 0,
    *,
    complete: bool = False,
    scope: str = "container_entries_only",
) -> AnimationClipCoverage:
    return AnimationClipCoverage(
        scope=scope,
        container_animation_clip_count=container_count,
        non_container_animation_clip_count=non_container_count,
        complete=complete,
        diagnostic="fixture coverage report",
    )


def _write(root: Path, relative: str, data: bytes = b"artifact") -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _clip(
    path: str,
    name: str = "idle",
    identity: tuple[str, int, int] | None = None,
) -> UnityObjectFact:
    if identity is None:
        identity = (BUNDLE, 0, hash(path) & 0x7FFFFFFF)
    return UnityObjectFact(
        path=path,
        unity_type="AnimationClip",
        identity=identity,
        animation_clip_name=name,
    )


def _produce(
    root: Path,
    facts: Model3DExtractionFacts,
    uploaded: list[Path] | list[str],
):
    return produce_bundle_publication_candidate(
        extracted_root=root,
        bundle_name=BUNDLE,
        region="jp",
        facts=facts,
        final_upload_paths=uploaded,
    )


def test_mixed_candidate_uses_fact_type_not_avatar_file_extension(tmp_path: Path) -> None:
    root = tmp_path / "extracted"
    root.mkdir()
    avatar_path = f"{BUNDLE}/fbx/avatar.fbx"
    model_path = f"{BUNDLE}/fbx/model.fbx"
    texture_path = f"{BUNDLE}/fbx/albedo.png"
    nested_texture_path = f"{BUNDLE}/fbx/nested/ignored.png"
    clip_path = f"{BUNDLE}/clips/idle.anim"
    outputs = [
        _write(root, avatar_path, b'{"unityType":"Avatar"}'),
        _write(root, model_path, b"fbx bytes"),
        _write(root, texture_path, b"png bytes"),
        _write(root, nested_texture_path, b"nested png bytes"),
        _write(root, clip_path, b"clip bytes"),
    ]
    facts = Model3DExtractionFacts(
        object_records=(
            UnityObjectFact(avatar_path, "Avatar", (BUNDLE, 0, 1)),
            _clip(clip_path, identity=(BUNDLE, 0, 2)),
        ),
        animation_clip_coverage=_coverage(1),
        fbx_exports=(
            FbxExportFact(
                BUNDLE,
                "written",
                model_path=model_path,
                texture_paths=(texture_path, nested_texture_path),
            ),
        ),
    )

    result = _produce(root, facts, outputs)

    assert result.candidate is not None
    assert result.candidate.include_model is True
    assert result.candidate.manifest is not None
    assert result.candidate.manifest["avatars"] == [
        {"path": "fbx/avatar.fbx", "format": "unity-typetree-json"}
    ]
    assert result.candidate.manifest["textures"] == ["fbx/albedo.png"]
    assert set(result.candidate.files) == {
        "fbx/model.fbx",
        "fbx/albedo.png",
        "fbx/avatar.fbx",
        "clips/idle.anim",
    }
    assert result.candidate.files["fbx/avatar.fbx"] == b'{"unityType":"Avatar"}'


def test_pure_animation_candidate_preserves_duplicate_names_on_distinct_paths(
    tmp_path: Path,
) -> None:
    root = tmp_path / "extracted"
    root.mkdir()
    first = f"{BUNDLE}/clips/first.anim"
    second = f"{BUNDLE}/clips/second.anim"
    outputs = [_write(root, first), _write(root, second)]
    facts = Model3DExtractionFacts(
        object_records=(
            _clip(first, "shared-name", (BUNDLE, 0, 1)),
            _clip(second, "shared-name", (BUNDLE, 0, 2)),
        ),
        animation_clip_coverage=_coverage(2),
        fbx_exports=(
            FbxExportFact(
                BUNDLE,
                "not_attempted",
                diagnostic="no mesh scene; existing FBX content gate",
            ),
        ),
    )

    result = _produce(root, facts, outputs)

    assert result.candidate is not None
    assert result.candidate.manifest is None
    assert result.candidate.include_model is False
    assert result.candidate.files == {
        "clips/first.anim": b"artifact",
        "clips/second.anim": b"artifact",
    }
    assert result.candidate.animation_clips == (
        {"name": "shared-name", "path": "clips/first.anim"},
        {"name": "shared-name", "path": "clips/second.anim"},
    )
    assert not result.animation_clip_coverage_proven
    assert "coverage is not proven" in result.animation_clip_coverage_diagnostic


def test_not_attempted_fbx_without_related_assets_returns_none(tmp_path: Path) -> None:
    root = tmp_path / "extracted"
    root.mkdir()
    facts = Model3DExtractionFacts(
        object_records=(),
        animation_clip_coverage=_coverage(0),
        fbx_exports=(
            FbxExportFact(
                BUNDLE,
                "not_attempted",
                diagnostic="no mesh scene; existing FBX content gate",
            ),
        ),
    )

    result = _produce(root, facts, [])

    assert result.candidate is None


def test_real_no_mesh_facts_keep_clips_but_exclude_optional_model_typetrees(
    tmp_path: Path,
) -> None:
    """Mirror extraction's no-mesh outcome while retaining written Unity objects."""
    root = tmp_path / "extracted"
    root.mkdir()
    clip_path = f"{BUNDLE}/clips/idle.anim"
    object_paths = {
        "GameObject": f"{BUNDLE}/types/body.prefab",
        "Avatar": f"{BUNDLE}/types/avatar.fbx",
        "Material": f"{BUNDLE}/types/material.mat",
    }
    outputs = [_write(root, clip_path, b"real clip bytes")]
    records = [_clip(clip_path, "idle", (BUNDLE, 0, 1))]
    for offset, (unity_type, path) in enumerate(object_paths.items(), start=2):
        outputs.append(_write(root, path, b'{"m_Name":"optional"}'))
        records.append(UnityObjectFact(path, unity_type, (BUNDLE, 0, offset)))
    # This is the actual no-mesh extraction fact: FBX was enabled, but no
    # export was attempted and it reports no model/texture paths.
    facts = Model3DExtractionFacts(
        object_records=tuple(records),
        animation_clip_coverage=_coverage(1),
        fbx_exports=(
            FbxExportFact(
                bundle_name=BUNDLE,
                status="not_attempted",
                model_path=None,
                texture_paths=(),
                diagnostic="no mesh scene; existing FBX content gate",
            ),
        ),
    )

    result = _produce(root, facts, outputs)

    assert result.candidate is not None
    assert result.candidate.manifest is None
    assert result.candidate.include_model is False
    assert result.candidate.files == {"clips/idle.anim": b"real clip bytes"}
    assert result.candidate.animation_clips == ({"name": "idle", "path": "clips/idle.anim"},)

    without_clips = Model3DExtractionFacts(
        object_records=tuple(records[1:]),
        animation_clip_coverage=_coverage(0),
        fbx_exports=facts.fbx_exports,
    )
    assert _produce(root, without_clips, outputs[1:]).candidate is None


@pytest.mark.parametrize(
    ("model_path", "texture_paths"),
    [
        (f"{BUNDLE}/fbx/model.fbx", ()),
        (None, (f"{BUNDLE}/fbx/texture.png",)),
    ],
)
def test_not_attempted_fbx_rejects_fictitious_written_paths(
    tmp_path: Path, model_path: str | None, texture_paths: tuple[str, ...]
) -> None:
    root = tmp_path / "extracted"
    root.mkdir()
    facts = Model3DExtractionFacts(
        object_records=(),
        animation_clip_coverage=_coverage(0),
        fbx_exports=(
            FbxExportFact(
                BUNDLE,
                "not_attempted",
                model_path=model_path,
                texture_paths=texture_paths,
            ),
        ),
    )

    with pytest.raises(Model3DProducerError, match="cannot report written paths"):
        _produce(root, facts, [])


def test_animation_path_duplicate_is_rejected_even_when_identity_differs(tmp_path: Path) -> None:
    root = tmp_path / "extracted"
    root.mkdir()
    path = f"{BUNDLE}/clips/one.anim"
    output = _write(root, path)
    facts = Model3DExtractionFacts(
        object_records=(
            _clip(path, "one", (BUNDLE, 0, 1)),
            _clip(path, "two", (BUNDLE, 0, 2)),
        ),
        animation_clip_coverage=_coverage(2),
        fbx_exports=(),
    )

    with pytest.raises(Model3DProducerError, match="duplicate or conflicting"):
        _produce(root, facts, [output])


def test_wrong_bundle_prefix_and_traversal_paths_are_rejected(tmp_path: Path) -> None:
    root = tmp_path / "extracted"
    root.mkdir()
    outside_name = f"{BUNDLE}/clips/escape.anim"
    outside = _write(root, outside_name)
    for bad_path in ("models/char/hero-extra/clips/escape.anim", f"{BUNDLE}/../escape.anim"):
        facts = Model3DExtractionFacts(
            object_records=(_clip(bad_path, identity=(BUNDLE, 0, 1)),),
            animation_clip_coverage=_coverage(1),
            fbx_exports=(),
        )
        with pytest.raises(Model3DProducerError):
            _produce(root, facts, [outside])


def test_missing_or_unuploaded_clip_bytes_fail_closed(tmp_path: Path) -> None:
    root = tmp_path / "extracted"
    root.mkdir()
    clip_path = f"{BUNDLE}/clips/missing.anim"
    facts = Model3DExtractionFacts(
        object_records=(_clip(clip_path, identity=(BUNDLE, 0, 1)),),
        animation_clip_coverage=_coverage(1),
        fbx_exports=(),
    )

    with pytest.raises(Model3DProducerError, match="not in the final upload list"):
        _produce(root, facts, [])

    _write(root, clip_path)
    with pytest.raises(Model3DProducerError, match="not in the final upload list"):
        _produce(root, facts, [])


def test_symlink_output_and_duplicate_upload_paths_are_rejected(tmp_path: Path) -> None:
    root = tmp_path / "extracted"
    root.mkdir()
    target = _write(tmp_path, "outside.anim")
    link = root / BUNDLE / "clips" / "linked.anim"
    link.parent.mkdir(parents=True)
    link.symlink_to(target)
    facts = Model3DExtractionFacts(
        object_records=(_clip(link.relative_to(root).as_posix(), identity=(BUNDLE, 0, 1)),),
        animation_clip_coverage=_coverage(1),
        fbx_exports=(),
    )
    with pytest.raises(Model3DProducerError, match="regular contained file"):
        _produce(root, facts, [link])

    ordinary = _write(root, f"{BUNDLE}/clips/ordinary.anim")
    facts = Model3DExtractionFacts(
        object_records=(_clip(f"{BUNDLE}/clips/ordinary.anim", identity=(BUNDLE, 0, 1)),),
        animation_clip_coverage=_coverage(1),
        fbx_exports=(),
    )
    with pytest.raises(Model3DProducerError, match="duplicate path"):
        _produce(root, facts, [ordinary, ordinary])


def test_symlink_root_and_absolute_upload_escape_are_rejected(tmp_path: Path) -> None:
    real_root = tmp_path / "real-root"
    real_root.mkdir()
    linked_root = tmp_path / "linked-root"
    linked_root.symlink_to(real_root, target_is_directory=True)
    empty_facts = Model3DExtractionFacts((), _coverage(0), ())

    with pytest.raises(Model3DProducerError, match="real directory"):
        _produce(linked_root, empty_facts, [])

    root = tmp_path / "extracted"
    root.mkdir()
    outside = _write(tmp_path, "outside/clip.anim")
    with pytest.raises(Model3DProducerError, match="escapes extracted_root"):
        _produce(root, empty_facts, [outside])


def test_positive_non_container_coverage_blocks_index_candidate(tmp_path: Path) -> None:
    root = tmp_path / "extracted"
    root.mkdir()
    path = f"{BUNDLE}/clips/known.anim"
    output = _write(root, path)
    facts = Model3DExtractionFacts(
        object_records=(_clip(path, identity=(BUNDLE, 0, 1)),),
        animation_clip_coverage=_coverage(1, non_container_count=1),
        fbx_exports=(),
    )

    with pytest.raises(Model3DProducerError, match="container-only.*cannot represent"):
        _produce(root, facts, [output])


def test_unknown_clip_coverage_is_returned_without_claiming_completeness(tmp_path: Path) -> None:
    root = tmp_path / "extracted"
    root.mkdir()
    path = f"{BUNDLE}/clips/known.anim"
    output = _write(root, path)
    facts = Model3DExtractionFacts(
        object_records=(_clip(path, identity=(BUNDLE, 0, 1)),),
        animation_clip_coverage=_coverage(1, non_container_count=None),
        fbx_exports=(),
    )

    result = _produce(root, facts, [output.relative_to(root).as_posix()])

    assert result.candidate is not None
    assert result.candidate.manifest is None
    assert not result.animation_clip_coverage_proven
    assert "coverage is not proven" in result.animation_clip_coverage_diagnostic
    assert "non_container_animation_clip_count=None" in result.animation_clip_coverage_diagnostic


def test_loaded_serialized_table_non_container_clip_count_matches_exported_facts(
    tmp_path: Path,
) -> None:
    root = tmp_path / "extracted"
    root.mkdir()
    first = f"{BUNDLE}/clips/container.anim"
    second = f"{BUNDLE}/clips/serialized-only.anim"
    outputs = [_write(root, first), _write(root, second)]
    facts = Model3DExtractionFacts(
        object_records=(
            _clip(first, "idle", (BUNDLE, 0, 11)),
            _clip(second, "transition", (BUNDLE, 1, 22)),
        ),
        animation_clip_coverage=_coverage(
            1,
            non_container_count=1,
            scope="loaded_serialized_objects_table",
        ),
        fbx_exports=(
            FbxExportFact(
                BUNDLE,
                "not_attempted",
                diagnostic="no mesh scene; existing FBX content gate",
            ),
        ),
    )

    result = _produce(root, facts, outputs)

    assert result.candidate is not None
    assert result.candidate.manifest is None
    assert result.candidate.animation_clips == (
        {"name": "idle", "path": "clips/container.anim"},
        {"name": "transition", "path": "clips/serialized-only.anim"},
    )
    assert result.candidate.files == {
        "clips/container.anim": b"artifact",
        "clips/serialized-only.anim": b"artifact",
    }
    # Loaded-table facts are useful, but they are not bundle-complete facts.
    assert result.animation_clip_coverage_proven is False
    assert "loaded serialized-object table only" in result.animation_clip_coverage_diagnostic


def test_loaded_serialized_table_mixed_container_and_non_container_clip_facts(
    tmp_path: Path,
) -> None:
    root = tmp_path / "extracted"
    root.mkdir()
    paths = [
        f"{BUNDLE}/clips/container-a.anim",
        f"{BUNDLE}/clips/container-b.anim",
        f"{BUNDLE}/clips/serialized-only.anim",
    ]
    outputs = [_write(root, path) for path in paths]
    facts = Model3DExtractionFacts(
        object_records=tuple(
            _clip(path, f"clip-{index}", (BUNDLE, index, index + 1))
            for index, path in enumerate(paths)
        ),
        animation_clip_coverage=_coverage(
            2,
            non_container_count=1,
            scope="loaded_serialized_objects_table",
        ),
        fbx_exports=(),
    )

    result = _produce(root, facts, outputs)

    assert result.candidate is not None
    assert len(result.candidate.animation_clips) == 3
    assert result.animation_clip_coverage_proven is False


@pytest.mark.parametrize(
    ("container_count", "non_container_count", "record_count"),
    [(1, 1, 1), (0, 2, 1), (1, 0, 2)],
)
def test_loaded_serialized_table_count_mismatch_fails_closed(
    tmp_path: Path, container_count: int, non_container_count: int, record_count: int
) -> None:
    root = tmp_path / "extracted"
    root.mkdir()
    paths = [f"{BUNDLE}/clips/clip-{index}.anim" for index in range(record_count)]
    outputs = [_write(root, path) for path in paths]
    facts = Model3DExtractionFacts(
        object_records=tuple(
            _clip(path, f"clip-{index}", (BUNDLE, index, index + 1))
            for index, path in enumerate(paths)
        ),
        animation_clip_coverage=_coverage(
            container_count,
            non_container_count=non_container_count,
            scope="loaded_serialized_objects_table",
        ),
        fbx_exports=(),
    )

    with pytest.raises(Model3DProducerError, match="verified clip outputs were supplied"):
        _produce(root, facts, outputs)


def test_loaded_serialized_table_rejects_unknown_count_and_wrong_bundle_identity(
    tmp_path: Path,
) -> None:
    root = tmp_path / "extracted"
    root.mkdir()
    path = f"{BUNDLE}/clips/clip.anim"
    output = _write(root, path)
    facts = Model3DExtractionFacts(
        object_records=(_clip(path, identity=(BUNDLE, 0, 1)),),
        animation_clip_coverage=_coverage(
            0,
            non_container_count=None,
            scope="loaded_serialized_objects_table",
        ),
        fbx_exports=(),
    )
    with pytest.raises(Model3DProducerError, match="requires the known count"):
        _produce(root, facts, [output])

    facts = Model3DExtractionFacts(
        object_records=(_clip(path, identity=("other-bundle", 0, 1)),),
        animation_clip_coverage=_coverage(
            0,
            non_container_count=1,
            scope="loaded_serialized_objects_table",
        ),
        fbx_exports=(),
    )
    with pytest.raises(Model3DProducerError, match="wrong-bundle Unity identity"):
        _produce(root, facts, [output])


def test_partial_loaded_scope_cannot_claim_complete_bundle_coverage(tmp_path: Path) -> None:
    root = tmp_path / "extracted"
    root.mkdir()
    path = f"{BUNDLE}/clips/clip.anim"
    output = _write(root, path)
    facts = Model3DExtractionFacts(
        object_records=(_clip(path, identity=(BUNDLE, 0, 1)),),
        animation_clip_coverage=_coverage(
            1,
            non_container_count=0,
            complete=True,
            scope="loaded_serialized_objects_table",
        ),
        fbx_exports=(),
    )

    with pytest.raises(Model3DProducerError, match="cannot assert complete bundle coverage"):
        _produce(root, facts, [output])


def test_clip_without_name_or_stable_identity_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "extracted"
    root.mkdir()
    path = f"{BUNDLE}/clips/nameless.anim"
    output = _write(root, path)
    facts = Model3DExtractionFacts(
        object_records=(
            UnityObjectFact(path, "AnimationClip", (BUNDLE, 0, 1), animation_clip_name=None),
        ),
        animation_clip_coverage=_coverage(1),
        fbx_exports=(),
    )
    with pytest.raises(Model3DProducerError, match="missing a usable AnimationClip name"):
        _produce(root, facts, [output])

    facts = Model3DExtractionFacts(
        object_records=(UnityObjectFact(path, "AnimationClip", ("other-bundle", 0, 1), "named"),),
        animation_clip_coverage=_coverage(1),
        fbx_exports=(),
    )
    with pytest.raises(Model3DProducerError, match="Unity identity"):
        _produce(root, facts, [output])
