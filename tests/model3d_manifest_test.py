"""Focused tests for the pure model bundle manifest/index contract helpers."""

from __future__ import annotations

from copy import deepcopy

import pytest

from updater.model3d_manifest import (
    MODEL_BUNDLE_MODEL_PATH,
    Model3DManifestError,
    build_model_bundle_index,
    build_model_bundle_manifest,
    validate_manifest_path,
    validate_model_bundle_index,
    validate_model_bundle_manifest,
)

OFFICIAL_MANIFEST = {
    "schemaVersion": 1,
    "region": "jp",
    "bundlePath": "live_pv/model/characterv2/body/01/0001/ladies_m",
    "model": {"path": "fbx/model.fbx", "format": "fbx-ascii"},
    "textures": [
        "fbx/tex_bdy_KEI_A_00_C.png",
        "fbx/tex_bdy_KEI_A_00_H.png",
        "fbx/tex_bdy_KEI_A_00_S.png",
    ],
    "avatars": [{"path": "fbx/mdl_bdy_kei_a_00.fbx", "format": "unity-typetree-json"}],
    "materials": [{"path": "fbx/materials/mtl_bdy_00.mat", "format": "unity-typetree-json"}],
    "prefabs": [
        {"path": "body.prefab", "format": "unity-typetree-json"},
        {"path": "guitar_body.prefab", "format": "unity-typetree-json"},
        {"path": "sit_body.prefab", "format": "unity-typetree-json"},
    ],
    "rig": {"boneNames": ["Position", "Hip", "Waist"], "blendShapeNames": []},
    "source": {
        "unityVersion": "2022.3.21f1",
        "dependencies": ["live_pv/model/characterv2/shader"],
    },
}

OFFICIAL_INDEX = {
    "schemaVersion": 1,
    "region": "jp",
    "generatedAt": "2026-11-15T00:00:00Z",
    "models": [{"bundlePath": "live_pv/model/characterv2/body/01/0001/ladies_m"}],
    "animations": [
        {
            "bundlePath": "model3d/motion/common/default",
            "clips": [
                {
                    "name": "blink",
                    "path": "blink.anim",
                    "format": "unity-typetree-json",
                },
                {
                    "name": "breath_loop",
                    "path": "breath_loop.anim",
                    "format": "unity-typetree-json",
                },
            ],
        }
    ],
}


def test_official_manifest_example_validates_and_builds_sorted_output() -> None:
    assert validate_model_bundle_manifest(OFFICIAL_MANIFEST) is OFFICIAL_MANIFEST
    built = build_model_bundle_manifest(
        region="jp",
        bundle_path=OFFICIAL_MANIFEST["bundlePath"],
        textures=reversed(OFFICIAL_MANIFEST["textures"]),
        # This JSON path ends in .fbx but the upstream type is Avatar.
        avatars=["fbx/mdl_bdy_kei_a_00.fbx"],
        materials=["fbx/materials/mtl_bdy_00.mat"],
        prefabs=["sit_body.prefab", "body.prefab", "guitar_body.prefab"],
        rig=OFFICIAL_MANIFEST["rig"],
        source=OFFICIAL_MANIFEST["source"],
    )
    assert built == OFFICIAL_MANIFEST
    assert built["model"]["path"] == MODEL_BUNDLE_MODEL_PATH


def test_official_index_example_validates_and_builds() -> None:
    assert validate_model_bundle_index(OFFICIAL_INDEX) is OFFICIAL_INDEX
    built = build_model_bundle_index(
        region="jp",
        generated_at="2026-11-15T00:00:00Z",
        model_bundle_paths=["live_pv/model/characterv2/body/01/0001/ladies_m"],
        animation_clips=[
            {
                "bundlePath": "model3d/motion/common/default",
                "name": "breath_loop",
                "path": "breath_loop.anim",
            },
            {
                "bundlePath": "model3d/motion/common/default",
                "name": "blink",
                "path": "blink.anim",
            },
        ],
    )
    assert built == OFFICIAL_INDEX


@pytest.mark.parametrize(
    "path",
    [
        "",
        "/absolute/file.png",
        "folder/../file.png",
        "folder/./file.png",
        "folder//file.png",
        "folder/",
        "folder\\file.png",
        "folder/%2e%2e/file.png",
        "folder/file?.png",
        "folder/file#.png",
        "folder/ space/file.png",
        "folder/space /file.png",
        "folder/line\nfeed.png",
        "\ufefffolder/file.png",
        "folder/\ufefffile.png",
    ],
)
def test_unsafe_paths_are_rejected(path: str) -> None:
    with pytest.raises(Model3DManifestError):
        validate_manifest_path(path)


@pytest.mark.parametrize(
    ("path", "valid"),
    [
        ("a" * 1024, True),
        ("a" * 1025, False),
        ("😀" * 512, True),
        ("😀" * 513, False),
        ("a" * 1023 + "😀", False),
        ("\ud800" + "a" * 1023, True),
    ],
)
def test_manifest_path_length_uses_utf16_code_units(path: str, valid: bool) -> None:
    if valid:
        assert validate_manifest_path(path) == path
    else:
        with pytest.raises(Model3DManifestError):
            validate_manifest_path(path)


@pytest.mark.parametrize(
    ("name", "valid"),
    [
        ("a" * 1024, True),
        ("a" * 1025, False),
        ("😀" * 512, True),
        ("😀" * 513, False),
        ("\ud800" + "a" * 1023, True),
    ],
)
def test_animation_name_length_uses_utf16_code_units(name: str, valid: bool) -> None:
    builder_args = {
        "region": "jp",
        "generated_at": "2026-11-15T00:00:00Z",
        "animation_clips": [{"bundlePath": "motion/a", "name": name, "path": "clip.anim"}],
    }
    if valid:
        built = build_model_bundle_index(**builder_args)
        assert built["animations"][0]["clips"][0]["name"] == name
    else:
        with pytest.raises(Model3DManifestError, match="name"):
            build_model_bundle_index(**builder_args)


def test_bundle_manifest_rejects_duplicate_paths_across_roles() -> None:
    manifest = deepcopy(OFFICIAL_MANIFEST)
    manifest["materials"].append(
        {"path": "fbx/mdl_bdy_kei_a_00.fbx", "format": "unity-typetree-json"}
    )
    with pytest.raises(Model3DManifestError, match="listed twice"):
        validate_model_bundle_manifest(manifest)


@pytest.mark.parametrize(
    ("field", "path"),
    [
        ("avatars", "fbx/model.fbx"),
        ("materials", "fbx/manifest.json"),
        ("textures", "fbx/nested/texture.png"),
        ("textures", "sourceimages/texture.png"),
    ],
)
def test_manifest_rejects_reserved_and_misplaced_file_paths(field: str, path: str) -> None:
    manifest = deepcopy(OFFICIAL_MANIFEST)
    if field == "textures":
        manifest[field] = [path]
    else:
        manifest[field] = [{"path": path, "format": "unity-typetree-json"}]
    with pytest.raises(Model3DManifestError):
        validate_model_bundle_manifest(manifest)


def test_model_path_is_fixed_and_region_is_required() -> None:
    manifest = deepcopy(OFFICIAL_MANIFEST)
    manifest["model"]["path"] = "models/elsewhere.fbx"
    with pytest.raises(Model3DManifestError, match="model.path"):
        validate_model_bundle_manifest(manifest)

    manifest = deepcopy(OFFICIAL_MANIFEST)
    manifest["region"] = "global"
    with pytest.raises(Model3DManifestError, match="region"):
        validate_model_bundle_manifest(manifest)


def test_present_optional_fields_cannot_be_null() -> None:
    for field in ("rig", "source"):
        manifest = deepcopy(OFFICIAL_MANIFEST)
        manifest[field] = None
        with pytest.raises(Model3DManifestError, match=field):
            validate_model_bundle_manifest(manifest)

    manifest = deepcopy(OFFICIAL_MANIFEST)
    manifest["source"]["unityVersion"] = None
    with pytest.raises(Model3DManifestError, match="source.unityVersion"):
        validate_model_bundle_manifest(manifest)


def test_index_groups_clips_by_bundle_and_deduplicates_by_bundle_relative_path() -> None:
    index = build_model_bundle_index(
        region="en",
        generated_at="2026-11-15T00:00:00.123Z",
        model_bundle_paths=["shared/model"],
        animation_clips=[
            {"bundlePath": "motion/a", "name": "same", "path": "same.anim"},
            {"bundlePath": "motion/a", "name": "same", "path": "same.anim"},
            {"bundlePath": "motion/a", "name": "same", "path": "other.anim"},
            # Same relative clip path is independent in another bundle.
            {"bundlePath": "motion/b", "name": "different", "path": "same.anim"},
        ],
    )

    assert [entry["bundlePath"] for entry in index["animations"]] == ["motion/a", "motion/b"]
    assert [clip["path"] for clip in index["animations"][0]["clips"]] == [
        "other.anim",
        "same.anim",
    ]
    assert len(index["animations"][1]["clips"]) == 1
    validate_model_bundle_index(index)


def test_index_rejects_conflicting_duplicate_animation_paths() -> None:
    with pytest.raises(Model3DManifestError, match="conflicts"):
        build_model_bundle_index(
            region="jp",
            generated_at="2026-11-15T00:00:00Z",
            animation_clips=[
                {"bundlePath": "motion/a", "name": "one", "path": "clip.anim"},
                {"bundlePath": "motion/a", "name": "two", "path": "clip.anim"},
            ],
        )


def test_index_rejects_duplicate_models_and_bad_timestamp_as_whole() -> None:
    with pytest.raises(Model3DManifestError, match="listed twice"):
        build_model_bundle_index(
            region="jp",
            generated_at="2026-11-15T00:00:00Z",
            model_bundle_paths=["model/a", "model/a"],
        )

    with pytest.raises(Model3DManifestError, match="generatedAt"):
        build_model_bundle_index(region="jp", generated_at="2026-02-31T00:00:00Z")


def test_index_builder_rejects_non_ascii_generated_at_fraction() -> None:
    with pytest.raises(Model3DManifestError, match="generatedAt"):
        build_model_bundle_index(region="jp", generated_at="2026-11-15T00:00:00.\u0661Z")


def test_manifest_builder_rejects_unclassified_conflicts_and_does_not_guess_types() -> None:
    with pytest.raises(Model3DManifestError, match="listed twice"):
        build_model_bundle_manifest(
            region="jp",
            bundle_path="model/a",
            avatars=["fbx/object.fbx"],
            materials=["fbx/object.fbx"],
        )

    manifest = build_model_bundle_manifest(
        region="jp", bundle_path="model/a", avatars=["objects/object.mat"]
    )
    assert manifest["avatars"] == [{"path": "objects/object.mat", "format": "unity-typetree-json"}]
