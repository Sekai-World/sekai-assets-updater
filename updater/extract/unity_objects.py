"""Unity object traversal and extraction."""

import logging
import os
import stat
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import orjson as json

from updater.extract.paths import build_unityfs_save_path, resolve_generated_child_path
from updater.extract.playable import extract_playable
from updater.live2d.moc3 import extract_params_ids_from_moc3
from updater.live2d.motion3 import correct_param_ids, restore_unity_object_to_motion3
from updater.media.images import (
    DEFAULT_PNG_COMPRESSION,
    DEFAULT_WEBP_METHOD,
    render_image_asset,
    save_image_formats,
)
from updater.security import (
    atomic_write_bytes,
    resolve_secure_path,
    validate_output_target,
)
from updater.unity_rs_adapter import InvalidImageDimensions, read_font_bytes, read_text_bytes

logger = logging.getLogger("live2d")
_MAX_MODEL3D_CLIP_JSON_BYTES = 512 * 1024 * 1024
_MAX_MODEL3D_CLIP_TRANSACTION_BYTES = 2 * 1024 * 1024 * 1024
_UNSET_TYPETREE = object()

_MODEL3D_FACT_TYPES = {
    "Avatar": "Avatar",
    "GameObject": "GameObject",
    "Material": "Material",
    "AnimationClip": "AnimationClip",
    "Texture2D": "Texture2D",
    "Texture2DArray": "Texture2DArray",
    "Sprite": "Sprite",
}
_MODEL3D_FACT_CLASS_IDS = {
    1: "GameObject",
    21: "Material",
    28: "Texture2D",
    74: "AnimationClip",
    90: "Avatar",
    187: "Texture2DArray",
    213: "Sprite",
}


@dataclass(frozen=True, slots=True)
class UnityObjectFact:
    """Facts about a supported Unity object whose output was written."""

    path: str
    unity_type: str
    identity: tuple[str, int, int]
    animation_clip_name: str | None = None


@dataclass(frozen=True, slots=True)
class AnimationClipCoverage:
    """Report the known limit of the legacy container-only object traversal."""

    scope: str
    container_animation_clip_count: int
    non_container_animation_clip_count: int | None
    complete: bool
    diagnostic: str


@dataclass(slots=True)
class UnityObjectExtractionFacts:
    """Optional collection populated only after an object's output is written."""

    records: list[UnityObjectFact] = field(default_factory=list)
    animation_clip_coverage: AnimationClipCoverage | None = None


def _model3d_fact_type(unityfs_obj) -> str | None:
    class_id = getattr(unityfs_obj, "class_id", None)
    if isinstance(class_id, int) and class_id in _MODEL3D_FACT_CLASS_IDS:
        return _MODEL3D_FACT_CLASS_IDS[class_id]

    type_name = getattr(getattr(unityfs_obj, "type", None), "name", None)
    if isinstance(type_name, str) and type_name in _MODEL3D_FACT_TYPES:
        return _MODEL3D_FACT_TYPES[type_name]
    return None


def _stable_object_identity(unityfs_obj, bundle_name: str) -> tuple[str, int, int] | None:
    file_index = getattr(unityfs_obj, "file_index", None)
    path_id = getattr(unityfs_obj, "path_id", None)
    if (
        not isinstance(bundle_name, str)
        or not bundle_name
        or not isinstance(file_index, int)
        or not isinstance(path_id, int)
    ):
        return None
    return bundle_name, file_index, path_id


def _unity_object_table_identity(unityfs_obj) -> tuple[int, int] | None:
    """Return identity scoped to one loaded Unity object table."""

    file_index = getattr(unityfs_obj, "file_index", None)
    path_id = getattr(unityfs_obj, "path_id", None)
    if type(file_index) is not int or type(path_id) is not int:
        return None
    return file_index, path_id


@dataclass(frozen=True, slots=True)
class _PreparedAnimationClip:
    """Validated non-container clip bytes ready for no-clobber publication."""

    identity: tuple[int, int]
    animation_clip_name: str
    payload: bytes
    relative_path: str
    output_path: Path


def _read_animation_clip_tree(unityfs_obj, identity: tuple[int, int]) -> tuple[dict, str, bytes]:
    try:
        tree = unityfs_obj.read_typetree()
    except Exception as exc:
        logger.exception("Failed to decode AnimationClip (%s,%s)", *identity)
        raise ValueError(f"failed to decode AnimationClip {identity}") from exc
    if not isinstance(tree, dict):
        raise ValueError(f"AnimationClip {identity} typetree is not an object")
    name = tree.get("m_Name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"AnimationClip {identity} has no valid string m_Name")
    try:
        payload = json.dumps(tree, option=json.OPT_INDENT_2)
    except Exception as exc:
        logger.exception("Failed to serialize AnimationClip (%s,%s)", *identity)
        raise ValueError(f"failed to serialize AnimationClip {identity} typetree") from exc
    if not isinstance(payload, bytes):
        raise TypeError(f"serialized AnimationClip {identity} typetree is not bytes")
    if len(payload) > _MAX_MODEL3D_CLIP_JSON_BYTES:
        raise ValueError(
            f"AnimationClip {identity} typetree exceeds the "
            f"{_MAX_MODEL3D_CLIP_JSON_BYTES}-byte output limit"
        )
    return tree, name, payload


def _model3d_clip_output_path(
    output_root: Path, bundle_name: str, identity: tuple[int, int]
) -> tuple[str, Path]:
    file_index, path_id = identity
    relative_path = f"{bundle_name}/model3d-clips/{file_index}-{path_id}.anim"
    if any(len(os.fsencode(part)) > 255 for part in Path(relative_path).parts):
        raise ValueError(f"AnimationClip output path component is too long: {relative_path}")
    target = resolve_secure_path(output_root, relative_path)
    return relative_path, target


def _prepare_animation_clip_exports(
    unity_file,
    output_root: Path,
    bundle_name: str,
    *,
    live2d_bundle: bool,
    already_exported: list[Path],
) -> tuple[
    AnimationClipCoverage,
    dict[int, dict[str, Any]],
    list[_PreparedAnimationClip],
    set[tuple[int, int]],
]:
    """Validate loaded clips and preflight every new target before extraction writes."""

    container_items = list(unity_file.container.items())
    container_clips = [
        (unityfs_path, obj)
        for unityfs_path, obj in container_items
        if _model3d_fact_type(obj) == "AnimationClip"
    ]
    container_identities: dict[tuple[int, int], tuple[str, Any]] = {}
    for unityfs_path, obj in container_clips:
        identity = _unity_object_table_identity(obj)
        if identity is None:
            logger.error(
                "Cannot record AnimationClip at %s: stable Unity identity is unavailable",
                unityfs_path,
            )
            raise ValueError(
                f"container AnimationClip at {unityfs_path}: stable Unity identity unavailable"
            )
        if identity in container_identities:
            first_path, _first_obj = container_identities[identity]
            raise ValueError(
                f"AnimationClip {identity} has multiple container references: "
                f"{first_path} and {unityfs_path}"
            )
        container_identities[identity] = (unityfs_path, obj)

    container_targets: set[Path] = set()
    for unityfs_path, _obj in container_items:
        try:
            save_path = build_unityfs_save_path(unityfs_path, output_root)
        except Exception:
            logger.exception("Failed to preflight container output path %s", unityfs_path)
            raise
        save_path = save_path.with_name(save_path.name.strip())
        if (
            live2d_bundle
            and len(save_path.parts) >= 2
            and save_path.parts[0] == "live2d"
            and save_path.parts[1] == "motion"
        ):
            continue
        container_targets.add(save_path)

    typetrees: dict[int, dict[str, Any]] = {}
    for identity, (_unityfs_path, obj) in container_identities.items():
        tree, _name, _payload = _read_animation_clip_tree(obj, identity)
        typetrees[id(obj)] = tree

    try:
        object_table = list(unity_file.objects)
    except Exception as exc:
        diagnostic = (
            "AnimationClip inventory is limited to container entries because the loaded "
            f"serialized object table is unavailable ({type(exc).__name__}); "
            "this is not a complete AnimationClip inventory."
        )
        logger.warning(diagnostic)
        return (
            AnimationClipCoverage(
                scope="serialized_object_table_unavailable",
                container_animation_clip_count=len(container_clips),
                non_container_animation_clip_count=None,
                complete=False,
                diagnostic=diagnostic,
            ),
            typetrees,
            [],
            set(container_identities),
        )

    table_identities: set[tuple[int, int]] = set()
    non_container_objects: list[tuple[Any, tuple[int, int]]] = []
    for obj in object_table:
        class_id = getattr(obj, "class_id", None)
        if type(class_id) is not int or class_id != 74:
            continue
        identity = _unity_object_table_identity(obj)
        if identity is None:
            logger.error("Cannot export loaded AnimationClip: stable Unity identity is unavailable")
            raise ValueError("loaded AnimationClip: stable Unity identity unavailable")
        if identity in table_identities:
            raise ValueError(
                f"loaded serialized object table repeats AnimationClip identity {identity}"
            )
        table_identities.add(identity)
        if identity not in container_identities:
            non_container_objects.append((obj, identity))

    prepared: list[_PreparedAnimationClip] = []
    total_bytes = 0
    planned_targets: set[Path] = set()
    for obj, identity in non_container_objects:
        tree, name, payload = _read_animation_clip_tree(obj, identity)
        typetrees[id(obj)] = tree
        total_bytes += len(payload)
        if total_bytes > _MAX_MODEL3D_CLIP_TRANSACTION_BYTES:
            raise ValueError(
                "loaded non-container AnimationClip typetrees exceed the "
                f"{_MAX_MODEL3D_CLIP_TRANSACTION_BYTES}-byte transaction limit"
            )
        relative_path, target = _model3d_clip_output_path(output_root, bundle_name, identity)
        validate_output_target(output_root, target)
        if target in container_targets:
            raise FileExistsError(
                f"AnimationClip output conflicts with a container output path: {relative_path}"
            )
        if target in planned_targets:
            raise FileExistsError(f"duplicate AnimationClip output path: {relative_path}")
        if any(Path(path).absolute() == target for path in already_exported):
            raise FileExistsError(f"AnimationClip output is already exported: {relative_path}")
        if os.path.lexists(target):
            raise FileExistsError(f"AnimationClip output already exists: {relative_path}")
        planned_targets.add(target)
        prepared.append(
            _PreparedAnimationClip(
                identity=identity,
                animation_clip_name=name,
                payload=payload,
                relative_path=relative_path,
                output_path=target,
            )
        )

    diagnostic = (
        "Loaded serialized object table contains "
        f"{len(prepared)} non-container AnimationClip(s) for opt-in extraction; "
        "the inventory is scoped to this table and is not bundle completeness."
    )
    logger.info(diagnostic)
    return (
        AnimationClipCoverage(
            scope="loaded_serialized_objects_table",
            container_animation_clip_count=len(container_clips),
            non_container_animation_clip_count=len(prepared),
            complete=False,
            diagnostic=diagnostic,
        ),
        typetrees,
        prepared,
        set(container_identities),
    )


def _remove_created_clip_outputs(
    published: list[tuple[Path, int, int]],
    staged_paths: list[Path],
    created_directories: list[Path],
) -> list[OSError]:
    cleanup_errors: list[OSError] = []
    for target, device, inode in reversed(published):
        try:
            current = os.lstat(target)
            if (current.st_dev, current.st_ino) == (device, inode):
                target.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            cleanup_errors.append(exc)
            logger.exception("Failed to roll back AnimationClip output %s", target)
    for staged_path in reversed(staged_paths):
        try:
            staged_path.unlink(missing_ok=True)
        except OSError as exc:
            cleanup_errors.append(exc)
            logger.exception("Failed to remove staged AnimationClip output %s", staged_path)
    for directory in reversed(created_directories):
        try:
            directory.rmdir()
        except FileNotFoundError:
            pass
        except OSError as exc:
            cleanup_errors.append(exc)
            logger.exception("Failed to remove AnimationClip output directory %s", directory)
    return cleanup_errors


def _write_non_container_animation_clips(
    prepared: list[_PreparedAnimationClip],
    output_root: Path,
    bundle_name: str,
    exported_files: list[Path],
    extraction_facts: UnityObjectExtractionFacts,
) -> None:
    if not prepared:
        return

    root = output_root.absolute()
    created_directories: list[Path] = []
    staged_paths: list[Path] = []
    staged: list[tuple[_PreparedAnimationClip, Path, int, int]] = []
    published: list[tuple[Path, int, int]] = []
    exported_count_before = len(exported_files)
    fact_count_before = len(extraction_facts.records)
    try:
        for clip in prepared:
            relative_parent = clip.output_path.parent.relative_to(root)
            current = root
            for component in relative_parent.parts:
                current = current / component
                try:
                    current.mkdir()
                except FileExistsError:
                    pass
                else:
                    created_directories.append(current)
            validate_output_target(root, clip.output_path)
            if os.path.lexists(clip.output_path):
                raise FileExistsError(f"AnimationClip output already exists: {clip.relative_path}")

        for clip in prepared:
            descriptor, staged_name = tempfile.mkstemp(
                prefix=f".{clip.output_path.name}.",
                suffix=".stage",
                dir=clip.output_path.parent,
            )
            staged_path = Path(staged_name)
            staged_paths.append(staged_path)
            os.close(descriptor)
            atomic_write_bytes(staged_path, clip.payload)
            staged_info = os.lstat(staged_path)
            if not stat.S_ISREG(staged_info.st_mode):
                raise ValueError(
                    f"staged AnimationClip output is not a regular file: {staged_path}"
                )
            if staged_info.st_size != len(clip.payload):
                raise OSError(f"short write while staging AnimationClip {clip.identity}")
            staged.append((clip, staged_path, staged_info.st_dev, staged_info.st_ino))

        for clip, staged_path, device, inode in staged:
            validate_output_target(root, clip.output_path)
            os.link(staged_path, clip.output_path)
            published.append((clip.output_path, device, inode))
            output_info = os.lstat(clip.output_path)
            if (output_info.st_dev, output_info.st_ino) != (device, inode):
                raise OSError(
                    f"AnimationClip output changed during publication: {clip.output_path}"
                )
            if output_info.st_size != len(clip.payload):
                raise OSError(f"AnimationClip output size mismatch: {clip.output_path}")

        for staged_path in staged_paths:
            staged_path.unlink()

        for clip in prepared:
            exported_files.append(clip.output_path)
            extraction_facts.records.append(
                UnityObjectFact(
                    path=clip.relative_path,
                    unity_type="AnimationClip",
                    identity=(bundle_name, *clip.identity),
                    animation_clip_name=clip.animation_clip_name,
                )
            )
    except Exception as exc:
        del exported_files[exported_count_before:]
        del extraction_facts.records[fact_count_before:]
        cleanup_errors = _remove_created_clip_outputs(published, staged_paths, created_directories)
        if cleanup_errors:
            raise RuntimeError(
                "AnimationClip extraction failed and rollback was incomplete: "
                + "; ".join(str(error) for error in cleanup_errors)
            ) from exc
        logger.exception("Failed to publish non-container AnimationClip outputs")
        raise


def _extract_mono_behaviour(
    unity_file,
    unityfs_path: str,
    unityfs_obj,
    save_path: Path,
    live2d_bundle: bool,
    additional_motion_jobs: list[tuple[Any, Path]],
    post_process_acb_files: list[tuple[Path, list[dict]]],
    post_process_movie_bundles: list[tuple[Path, list[dict]]],
    exported_files: list[Path],
) -> None:
    tree = None
    if unityfs_path.endswith(".playable"):
        try:
            tree = extract_playable(unity_file, unityfs_path)
        except (AttributeError, NotImplementedError, OSError, TypeError, ValueError) as exc:
            logger.warning("Failed to extract playable %s, skipping: %s", unityfs_path, exc)
            return
    else:
        try:
            if unityfs_obj.serialized_type.node:
                tree = unityfs_obj.read_typetree()
        except AttributeError:
            tree = unityfs_obj.read_typetree()
    logger.debug("Saving MonoBehaviour %s to %s", unityfs_path, save_path)

    atomic_write_bytes(save_path, json.dumps(tree, option=json.OPT_INDENT_2))
    exported_files.append(save_path)
    save_dir = save_path.parent
    if live2d_bundle and isinstance(tree, dict) and tree.get("AdditionalMotionData"):
        additional_motion_jobs.append((unityfs_obj.read(), save_dir))

    tree_mapping = cast(dict[str, Any], tree)
    if "acbFiles" in tree_mapping:
        post_process_acb_files.append((save_dir, tree_mapping["acbFiles"]))
        logger.debug("Found acbFiles in %s: %s", unityfs_path, tree_mapping["acbFiles"])
    elif "movieBundleDatas" in tree_mapping:
        post_process_movie_bundles.append((save_dir, tree_mapping["movieBundleDatas"]))
        logger.debug(
            "Found movieBundleDatas in %s: %s",
            unityfs_path,
            tree_mapping["movieBundleDatas"],
        )


def _extract_text_asset(
    unityfs_obj,
    save_path: Path,
    live2d_bundle: bool,
    param_id_map: dict[str, str],
    exported_files: list[Path],
) -> None:
    if save_path.suffix == ".bytes":
        save_path = save_path.with_suffix("")
    data_bytes = read_text_bytes(unityfs_obj)
    font_extension = _detect_font_extension(data_bytes)
    if font_extension is not None:
        save_path = save_path.with_suffix(font_extension)
    atomic_write_bytes(save_path, data_bytes)
    if live2d_bundle and save_path.suffix == ".moc3":
        param_id_map.update(extract_params_ids_from_moc3(data_bytes))
    exported_files.append(save_path)


def _extract_font_object(unityfs_obj, save_path: Path, exported_files: list[Path]) -> None:
    data_bytes = read_font_bytes(unityfs_obj)
    if not data_bytes:
        logger.warning("Empty Font %s, skipping", save_path)
        return
    font_extension = _detect_font_extension(data_bytes)
    if font_extension is not None:
        save_path = save_path.with_suffix(font_extension)
    atomic_write_bytes(save_path, data_bytes)
    exported_files.append(save_path)


def _extract_image_object(
    unityfs_obj,
    save_path: Path,
    texture_output_formats: tuple[str, ...],
    webp_method: int,
    png_compression: str | int,
    exported_files: list[Path],
) -> None:
    exported_files.extend(
        save_image_formats(
            render_image_asset(unityfs_obj),
            save_path,
            texture_output_formats,
            webp_method=webp_method,
            png_compression=png_compression,
        )
    )


def _detect_font_extension(data: bytes) -> str | None:
    """Return a canonical extension for recognized font binary signatures."""
    signatures = {
        b"\x00\x01\x00\x00": ".ttf",
        b"OTTO": ".otf",
        b"true": ".ttf",
        b"typ1": ".ttf",
        b"ttcf": ".ttc",
        b"wOFF": ".woff",
        b"wOF2": ".woff2",
    }
    for signature, extension in signatures.items():
        if data.startswith(signature):
            return extension
    return None


def _extract_texture_array(
    unityfs_obj,
    save_path: Path,
    texture_output_formats: tuple[str, ...],
    webp_method: int,
    png_compression: str | int,
    exported_files: list[Path],
) -> None:
    for index, image in enumerate(unityfs_obj.read().images):
        texture_path = save_path.with_name(f"{save_path.stem}_{index}")
        exported_files.extend(
            save_image_formats(
                image,
                texture_path,
                texture_output_formats,
                webp_method=webp_method,
                png_compression=png_compression,
            )
        )


def _extract_audio_clip(unityfs_obj, save_path: Path, exported_files: list[Path]) -> None:
    save_dir = save_path.parent
    for filename, sample_data in unityfs_obj.read().samples.items():
        sample_path = resolve_generated_child_path(save_dir, filename)
        logger.debug("Saving audio clip %s to %s", filename, sample_path)
        atomic_write_bytes(sample_path, sample_data)
        exported_files.append(sample_path)


def _extract_unknown_object(
    unityfs_obj,
    unityfs_path: str,
    save_path: Path,
    exported_files: list[Path],
    typetree: Any = _UNSET_TYPETREE,
) -> Any:
    logger.warning(
        "Unknown type %s of %s, extracting typetree",
        unityfs_obj.type.name,
        unityfs_path,
    )
    tree = unityfs_obj.read_typetree() if typetree is _UNSET_TYPETREE else typetree
    try:
        json.dumps(tree)
    except (ValueError, TypeError):
        logger.warning("Failed to serialize %s, skipping", tree)
    atomic_write_bytes(save_path, json.dumps(tree, option=json.OPT_INDENT_2))
    exported_files.append(save_path)
    return tree


def _extract_one_object(
    unity_file,
    unityfs_path: str,
    unityfs_obj,
    save_path: Path,
    texture_output_formats: tuple[str, ...],
    live2d_bundle: bool,
    webp_method: int,
    png_compression: str | int,
    additional_motion_jobs: list[tuple[Any, Path]],
    param_id_map: dict[str, str],
    post_process_acb_files: list[tuple[Path, list[dict]]],
    post_process_movie_bundles: list[tuple[Path, list[dict]]],
    exported_files: list[Path],
    animation_clip_trees: dict[int, dict[str, Any]] | None = None,
) -> str | None:
    object_type = unityfs_obj.type.name
    if object_type == "MonoBehaviour":
        _extract_mono_behaviour(
            unity_file,
            unityfs_path,
            unityfs_obj,
            save_path,
            live2d_bundle,
            additional_motion_jobs,
            post_process_acb_files,
            post_process_movie_bundles,
            exported_files,
        )
    elif object_type == "TextAsset":
        _extract_text_asset(unityfs_obj, save_path, live2d_bundle, param_id_map, exported_files)
    elif object_type == "Font":
        _extract_font_object(unityfs_obj, save_path, exported_files)
    elif object_type in {"Texture2D", "Sprite"}:
        try:
            _extract_image_object(
                unityfs_obj,
                save_path,
                texture_output_formats,
                webp_method,
                png_compression,
                exported_files,
            )
        except InvalidImageDimensions as exc:
            logger.warning("Unsupported image %s, skipping: %s", unityfs_path, exc)
    elif object_type == "Texture2DArray":
        _extract_texture_array(
            unityfs_obj,
            save_path,
            texture_output_formats,
            webp_method,
            png_compression,
            exported_files,
        )
    elif object_type == "AudioClip":
        _extract_audio_clip(unityfs_obj, save_path, exported_files)
    elif object_type in {"Mesh", "Cubemap"}:
        logger.warning("%s data is not supported yet, skipping %s", object_type, unityfs_path)
    else:
        tree = _extract_unknown_object(
            unityfs_obj,
            unityfs_path,
            save_path,
            exported_files,
            (animation_clip_trees or {}).get(id(unityfs_obj), _UNSET_TYPETREE),
        )
        if _model3d_fact_type(unityfs_obj) == "AnimationClip":
            clip_name = tree.get("m_Name") if isinstance(tree, dict) else None
            return clip_name if isinstance(clip_name, str) else None
    return None


def _write_motion_jobs(
    additional_motion_jobs: list[tuple[Any, Path]],
    param_id_map: dict[str, str],
    exported_files: list[Path],
) -> None:
    for mono_behaviour, save_dir in additional_motion_jobs:
        motions = [
            restore_unity_object_to_motion3(motion)
            for motion in mono_behaviour.AdditionalMotionData
        ]
        motions = [motion for motion in motions if motion is not None]
        correct_param_ids(motions, param_id_map)
        motion_dir = save_dir / "motions"
        motion_dir.mkdir(parents=True, exist_ok=True)
        build_motion_path = motion_dir / "BuildMotionData.json"
        atomic_write_bytes(
            build_motion_path,
            json.dumps({"motions": [name for name, _ in motions]}, option=json.OPT_INDENT_2),
        )
        exported_files.append(build_motion_path)
        for name, motion in motions:
            motion_path = resolve_generated_child_path(motion_dir, name, ".motion3.json")
            atomic_write_bytes(motion_path, json.dumps(motion, option=json.OPT_INDENT_2))
            exported_files.append(motion_path)


def extract_unity_objects(
    unity_file,
    output_root: Path,
    texture_output_formats: tuple[str, ...],
    *,
    live2d_bundle: bool,
    webp_method: int = DEFAULT_WEBP_METHOD,
    png_compression: str | int = DEFAULT_PNG_COMPRESSION,
    extraction_facts: UnityObjectExtractionFacts | None = None,
    bundle_name: str = "",
) -> tuple[list[Path], list[tuple[Path, list[dict]]], list[tuple[Path, list[dict]]]]:
    exported_files: list[Path] = []
    post_process_acb_files: list[tuple[Path, list[dict]]] = []
    post_process_movie_bundles: list[tuple[Path, list[dict]]] = []
    additional_motion_jobs: list[tuple[Any, Path]] = []
    param_id_map: dict[str, str] = {}
    animation_clip_trees: dict[int, dict[str, Any]] | None = None
    prepared_non_container_clips: list[_PreparedAnimationClip] = []
    container_clip_identities: set[tuple[int, int]] = set()

    if extraction_facts is not None:
        try:
            (
                extraction_facts.animation_clip_coverage,
                animation_clip_trees,
                prepared_non_container_clips,
                container_clip_identities,
            ) = _prepare_animation_clip_exports(
                unity_file,
                output_root,
                bundle_name,
                live2d_bundle=live2d_bundle,
                already_exported=exported_files,
            )
        except Exception:
            logger.exception("Failed to preflight opt-in AnimationClip extraction")
            raise

    for unityfs_path, unityfs_obj in unity_file.container.items():
        try:
            save_path = build_unityfs_save_path(unityfs_path, output_root)
        except Exception:
            logger.exception("Failed to get relative path for %s", unityfs_path)
            raise

        save_path = save_path.with_name(save_path.name.strip())
        if (
            live2d_bundle
            and len(save_path.parts) >= 2
            and save_path.parts[0] == "live2d"
            and save_path.parts[1] == "motion"
        ):
            logger.debug("Skipping live2d motion asset %s for post-processing", unityfs_path)
            continue
        save_dir = save_path.parent
        save_dir.mkdir(parents=True, exist_ok=True)

        try:
            exported_count_before = len(exported_files)
            animation_clip_name = _extract_one_object(
                unity_file,
                unityfs_path,
                unityfs_obj,
                save_path,
                texture_output_formats,
                live2d_bundle,
                webp_method,
                png_compression,
                additional_motion_jobs,
                param_id_map,
                post_process_acb_files,
                post_process_movie_bundles,
                exported_files,
                animation_clip_trees,
            )
            fact_type = _model3d_fact_type(unityfs_obj) if extraction_facts is not None else None
            identity = (
                _stable_object_identity(unityfs_obj, bundle_name)
                if extraction_facts is not None and fact_type is not None
                else None
            )
            if (
                fact_type == "AnimationClip"
                and len(exported_files) > exported_count_before
                and animation_clip_name is None
            ):
                logger.warning("Wrote AnimationClip %s without a string m_Name", unityfs_path)
            if extraction_facts is not None:
                written_paths = [
                    exported_path.relative_to(output_root).as_posix()
                    for exported_path in exported_files[exported_count_before:]
                ]
                for relative_path in written_paths:
                    # A later container entry may successfully overwrite an
                    # earlier entry's output path. Keep only the fact that
                    # describes the file contents that now exist on disk.
                    extraction_facts.records[:] = [
                        record
                        for record in extraction_facts.records
                        if record.path != relative_path
                    ]
                if fact_type is not None and written_paths and identity is None:
                    logger.error(
                        "Cannot record %s at %s: stable Unity identity is unavailable",
                        fact_type,
                        unityfs_path,
                    )
                    raise ValueError(
                        f"cannot record {fact_type} at {unityfs_path}: "
                        "stable Unity identity unavailable"
                    )
                if fact_type is not None and identity is not None:
                    for relative_path in written_paths:
                        extraction_facts.records.append(
                            UnityObjectFact(
                                path=relative_path,
                                unity_type=fact_type,
                                identity=identity,
                                animation_clip_name=(
                                    animation_clip_name if fact_type == "AnimationClip" else None
                                ),
                            )
                        )
        except (ValueError, TypeError, AttributeError, OSError) as exc:
            logger.exception("Failed to extract %s: %s", unityfs_path, exc)
            raise

    if extraction_facts is not None:
        container_fact_identities = {
            (record.identity[1], record.identity[2])
            for record in extraction_facts.records
            if record.unity_type == "AnimationClip"
            and len(record.identity) == 3
            and record.identity[0] == bundle_name
        }
        missing_container_facts = container_clip_identities - container_fact_identities
        if missing_container_facts:
            missing = sorted(missing_container_facts)
            logger.error("Container AnimationClip facts were not recorded for %s", missing)
            raise ValueError(f"container AnimationClip facts missing for identities {missing}")

        non_container_clips = [
            clip
            for clip in prepared_non_container_clips
            if clip.identity not in container_fact_identities
        ]
        _write_non_container_animation_clips(
            non_container_clips,
            output_root,
            bundle_name,
            exported_files,
            extraction_facts,
        )
        coverage = extraction_facts.animation_clip_coverage
        if coverage is not None and coverage.non_container_animation_clip_count is not None:
            diagnostic = (
                "Successfully exported "
                f"{len(non_container_clips)} non-container AnimationClip(s) visible in the "
                "successfully loaded serialized object table; this is not a complete "
                "AnimationClip inventory or bundle-completeness claim."
            )
            extraction_facts.animation_clip_coverage = AnimationClipCoverage(
                scope="loaded_serialized_objects_table",
                container_animation_clip_count=coverage.container_animation_clip_count,
                non_container_animation_clip_count=len(non_container_clips),
                complete=False,
                diagnostic=diagnostic,
            )
            logger.info(diagnostic)

    if live2d_bundle:
        _write_motion_jobs(additional_motion_jobs, param_id_map, exported_files)

    return exported_files, post_process_acb_files, post_process_movie_bundles
