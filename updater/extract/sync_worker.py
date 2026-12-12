"""The synchronous per-bundle extraction worker run inside the process pool."""

import logging
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path as StdPath
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, Dict, Literal, overload

if TYPE_CHECKING:
    from updater.extract.glb.collection import GlbCollectionExtraction
    from updater.extract.glb.export import GlbExport

from updater.extract.acb_cache import (
    extract_acb_from_cached_bundles as _extract_acb_from_cached_bundles_sync,
)
from updater.extract.model3d_snapshot import BundleSnapshot, acquire_bundle_snapshot
from updater.extract.paths import (
    discard_exported_file as _discard_exported_file_sync,
)
from updater.extract.paths import (
    replace_suffix_secure as _replace_suffix_secure,
)
from updater.extract.paths import (
    resolve_existing_path as _resolve_existing_path_sync,
)
from updater.extract.paths import (
    resolve_existing_usm_path as _resolve_existing_usm_path_sync,
)
from updater.extract.paths import (
    resolve_generated_child_path as _resolve_generated_child_path,
)
from updater.extract.paths import (
    resolve_local_audio_outputs as _resolve_local_audio_outputs_sync,
)
from updater.extract.paths import (
    resolve_shared_audio_outputs as _resolve_shared_audio_outputs_sync,
)
from updater.extract.paths import (
    stream_files as _stream_files,
)
from updater.extract.unity_objects import (
    AnimationClipCoverage,
    UnityObjectExtractionFacts,
    UnityObjectFact,
    extract_unity_objects,
)
from updater.media.acb import decode_acb_bytes, extract_acb
from updater.media.video import (
    DEFAULT_USM_IN_MEMORY_MAX_BYTES,
    demux_usm_sources_in_memory,
)
from updater.model3d_evidence import EvidenceCollector, ExtractionCapture, Model3DEvidenceError
from updater.security import (
    SecurityError,
    atomic_write_bytes,
    atomic_write_stream,
    resolve_secure_path,
    secure_existing_output,
    validate_contained_file,
    validate_output_target,
)
from updater.unity_rs_adapter import UnsupportedUnityObjectError
from updater.unity_rs_adapter import has_mesh_scene as _has_mesh_scene
from updater.unity_rs_adapter import load_bundle as _load_unity_bundle
from updater.unity_rs_adapter import read_fbx_with_textures as _read_fbx_with_textures

logger = logging.getLogger("live2d")
_BYTES_SUFFIX = ".bytes"


@dataclass(frozen=True, slots=True)
class FbxExportFact:
    """Outcome and files written by one optional FBX export attempt."""

    bundle_name: str
    status: str
    model_path: str | None = None
    texture_paths: tuple[str, ...] = ()
    skipped_texture_names: tuple[str, ...] = ()
    diagnostic: str | None = None


@dataclass(frozen=True, slots=True)
class Model3DExtractionFacts:
    """Pickle-safe extraction facts returned separately from legacy file jobs."""

    object_records: tuple[UnityObjectFact, ...]
    animation_clip_coverage: AnimationClipCoverage
    fbx_exports: tuple[FbxExportFact, ...]
    # Opt-in evidence. The worker returns ``capture``; once the final files are known it is
    # replaced by a ``collector`` holding one row per surviving evidence-eligible object.
    capture: ExtractionCapture | None = None
    evidence: EvidenceCollector | None = None

    @property
    def textures(self) -> tuple[str, ...]:
        """Direct PNG textures from successful FBX exports only."""

        paths = (
            path
            for export in self.fbx_exports
            if export.status == "written"
            for path in export.texture_paths
            if PurePosixPath(path).parent.name == "fbx"
            and PurePosixPath(path).suffix.lower() == ".png"
        )
        return tuple(dict.fromkeys(paths))

    @property
    def unity_texture_records(self) -> tuple[UnityObjectFact, ...]:
        """Ordinary Unity texture outputs, separate from the #100 FBX textures."""

        return tuple(
            record
            for record in self.object_records
            if record.unity_type in {"Texture2D", "Texture2DArray", "Sprite"}
        )

    @property
    def avatars(self) -> tuple[UnityObjectFact, ...]:
        return tuple(record for record in self.object_records if record.unity_type == "Avatar")

    @property
    def materials(self) -> tuple[UnityObjectFact, ...]:
        return tuple(record for record in self.object_records if record.unity_type == "Material")

    @property
    def prefabs(self) -> tuple[UnityObjectFact, ...]:
        return tuple(record for record in self.object_records if record.unity_type == "GameObject")

    @property
    def animation_clips(self) -> tuple[UnityObjectFact, ...]:
        return tuple(
            record for record in self.object_records if record.unity_type == "AnimationClip"
        )


_LegacyBundleWorkerResult = tuple[list[str], list[tuple[str, list[str]]], list[str]]
_Model3DBundleWorkerResult = tuple[
    list[str], list[tuple[str, list[str]]], list[str], Model3DExtractionFacts
]


def _is_known_fbx_read_error(exc: Exception) -> bool:
    """Limit swallowed reader errors to diagnostics known to be FBX parsing failures."""
    if not isinstance(exc, OSError):
        return True
    message = str(exc).lower()
    return "failed to fill whole buffer" in message or "fbx" in message


def _validate_fbx_bundle_name(bundle_name: str) -> None:
    if (
        not isinstance(bundle_name, str)
        or not bundle_name
        or "\\" in bundle_name
        or "\x00" in bundle_name
    ):
        raise ValueError("invalid bundleName for FBX export")
    components = bundle_name.split("/")
    if any(component in ("", ".", "..") for component in components):
        raise ValueError("invalid bundleName for FBX export")


def _write_fbx_payload(
    fbx_dir: StdPath, payload, fbx_written: list[tuple[StdPath, bytes | None]]
) -> None:
    fbx_path = fbx_dir / "model.fbx"
    fbx_written.append((fbx_path, fbx_path.read_bytes() if fbx_path.exists() else None))
    atomic_write_bytes(fbx_path, payload.fbx)
    for texture in payload.textures:
        texture_path = fbx_dir / texture.file_name
        fbx_written.append(
            (texture_path, texture_path.read_bytes() if texture_path.exists() else None)
        )
        atomic_write_bytes(texture_path, texture.data)


def _rollback_fbx_outputs(fbx_written: list[tuple[StdPath, bytes | None]]) -> None:
    for path, previous_data in reversed(fbx_written):
        try:
            if previous_data is None:
                path.unlink(missing_ok=True)
            else:
                atomic_write_bytes(path, previous_data)
        except OSError:
            logger.warning("Failed to roll back FBX output %s", path, exc_info=True)


def _export_model_fbx(
    unity_file,
    output_root: StdPath,
    bundle_name: str,
    exported_files: list[StdPath],
    fbx_facts: list[FbxExportFact] | None = None,
) -> None:
    _validate_fbx_bundle_name(bundle_name)
    # resolve_secure_path permits legitimate nested POSIX paths while
    # rejecting absolute/traversal paths; validate_output_target additionally
    # rejects a pre-existing symlink at the bundle directory itself.
    bundle_dir = validate_output_target(output_root, resolve_secure_path(output_root, bundle_name))
    try:
        payload = _read_fbx_with_textures(unity_file, texture_format="png")
    except SecurityError:
        raise
    except (NotImplementedError, UnsupportedUnityObjectError, ValueError, OSError) as exc:
        if not _is_known_fbx_read_error(exc):
            raise
        logger.warning("FBX export unsupported for %s, skipping FBX: %s", bundle_name, exc)
        if fbx_facts is not None:
            fbx_facts.append(
                FbxExportFact(
                    bundle_name=bundle_name,
                    status="skipped",
                    diagnostic=str(exc),
                )
            )
        return
    fbx_dir = bundle_dir / "fbx"
    fbx_dir.mkdir(parents=True, exist_ok=True)
    fbx_written: list[tuple[StdPath, bytes | None]] = []
    try:
        _write_fbx_payload(fbx_dir, payload, fbx_written)
    except Exception:
        _rollback_fbx_outputs(fbx_written)
        # Do not remove a bundle directory that may contain ordinary exports.
        try:
            fbx_dir.rmdir()
        except OSError:
            pass
        raise
    exported_files.extend([path for path, _previous_data in fbx_written])
    for skipped in payload.skipped:
        logger.warning("Skipped FBX texture %s in %s", skipped, bundle_name)
    if fbx_facts is not None:
        written_paths = [path.relative_to(output_root).as_posix() for path, _ in fbx_written]
        fbx_facts.append(
            FbxExportFact(
                bundle_name=bundle_name,
                status="written",
                model_path=written_paths[0],
                texture_paths=tuple(written_paths[1:]),
                skipped_texture_names=tuple(payload.skipped),
            )
        )


def _copy_shared_audio_outputs(
    output_root: StdPath,
    save_dir: StdPath,
    cue_name: str,
    exported_files: list[StdPath],
) -> bool:
    shared_audio_paths = _resolve_shared_audio_outputs_sync(output_root, save_dir, cue_name)
    if not shared_audio_paths:
        return False
    for shared_audio_path in shared_audio_paths:
        copied_audio_path = _resolve_generated_child_path(save_dir, shared_audio_path.name)
        shutil.copy2(shared_audio_path, copied_audio_path)
        exported_files.append(copied_audio_path)
    logger.debug(
        "Copied shared audio outputs for %s from %s to %s",
        cue_name,
        shared_audio_paths[0].parent,
        save_dir,
    )
    return True


def _log_missing_acb_source(
    output_root: StdPath,
    save_dir: StdPath,
    acb_textasset_filename: str,
    cue_name: str,
    exported_files: list[StdPath],
) -> None:
    if _copy_shared_audio_outputs(output_root, save_dir, cue_name, exported_files):
        return
    local_audio_paths = _resolve_local_audio_outputs_sync(save_dir, cue_name)
    if local_audio_paths:
        logger.debug(
            "ACB textasset %s not found, but audio for %s already extracted locally, skipping ACB processing",
            acb_textasset_filename,
            cue_name,
        )
        return
    logger.warning(
        "ACB textasset %s not found in %s and no shared/local audio available for %s; "
        "the ACB data likely resides in a separate bundle. "
        "Skipping this acbFile entry - the audio will be extracted when that bundle is processed",
        acb_textasset_filename,
        save_dir,
        cue_name,
    )


def _resolve_unsplit_acb(
    bundle_path: StdPath,
    save_dir: StdPath,
    acb_textasset_filename: str,
    cue_name: str,
    acb_output_path: StdPath,
    output_root: StdPath,
    unity_version: str | None,
    bundle_cache_root: str | None,
    exported_files: list[StdPath],
) -> StdPath | None:
    expected_path = _resolve_generated_child_path(
        save_dir,
        acb_textasset_filename.removesuffix(_BYTES_SUFFIX).removesuffix(".acb"),
        ".acb",
    )
    try:
        acb_textasset_path = _resolve_existing_path_sync(expected_path, save_dir, ".acb")
    except FileNotFoundError:
        if _extract_acb_from_cached_bundles_sync(
            bundle_path,
            acb_textasset_filename,
            acb_output_path,
            unity_version,
            StdPath(bundle_cache_root) if bundle_cache_root else None,
        ):
            return acb_output_path
        _log_missing_acb_source(
            output_root,
            save_dir,
            acb_textasset_filename,
            cue_name,
            exported_files,
        )
        return None

    if acb_textasset_path != acb_output_path:
        acb_textasset_path.rename(acb_output_path)
        _discard_exported_file_sync(exported_files, acb_textasset_path)
        exported_files.append(acb_output_path)
        logger.debug(
            "Renamed %s to %s to match cue sheet name",
            acb_textasset_path,
            acb_output_path,
        )
    return acb_output_path


def _merge_split_acb(
    save_dir: StdPath,
    acb_file: dict,
    acb_output_path: StdPath,
    exported_files: list[StdPath],
) -> bool:
    pattern = re.compile(r"{(\d)\:D(\d)}")
    acb_textasset_filenames = [
        pattern.sub(r"{\1:0\2d}", acb_file["assetBundleFileName"]).format(i).lower()
        for i in range(1, acb_file["spilitFileNum"] + 1)
    ]
    try:
        acb_textasset_paths = [
            _resolve_existing_path_sync(
                _resolve_generated_child_path(
                    save_dir, acb_textasset_filename.removesuffix(_BYTES_SUFFIX)
                ),
                save_dir,
            )
            for acb_textasset_filename in acb_textasset_filenames
        ]
    except FileNotFoundError:
        logger.error("%s not found in %s", acb_textasset_filenames, save_dir)
        return False

    atomic_write_stream(acb_output_path, _stream_files(acb_textasset_paths))
    for acb_textasset_path in acb_textasset_paths:
        _discard_exported_file_sync(exported_files, acb_textasset_path)
        acb_textasset_path.unlink()
    logger.debug("Merged %s to %s.acb", acb_textasset_filenames, acb_file["cueSheetName"])
    return True


def _decode_acb_output(
    acb_output_path: StdPath,
    save_dir: StdPath,
    cue_name: str | None,
    exported_files: list[StdPath],
    audio_jobs: list[tuple[str, list[str]]],
) -> None:
    promoted_audio: list[str] = []
    try:
        decoded_tracks = decode_acb_bytes(acb_output_path.read_bytes(), cue_name)
    except Exception:
        logger.warning(
            "In-memory ACB decode failed for %s, falling back to file decoder",
            acb_output_path,
            exc_info=True,
        )
        decoded_tracks = None

    if decoded_tracks is not None:
        for track_filename, track_data in decoded_tracks:
            final_audio = _resolve_generated_child_path(save_dir, track_filename)
            validate_output_target(save_dir, final_audio)
            atomic_write_bytes(final_audio, track_data)
            promoted_audio.append(final_audio.as_posix())
    else:
        acb_stage_dir = StdPath(tempfile.mkdtemp(prefix=".acb-", dir=save_dir))
        try:
            with acb_output_path.open("rb") as acb_stream:
                extracted_audio_files = extract_acb(
                    acb_stream,
                    acb_stage_dir.as_posix(),
                    acb_output_path.as_posix(),
                    cue_name,
                )
            for extracted_audio_file in extracted_audio_files:
                produced = secure_existing_output(acb_stage_dir, extracted_audio_file)
                final_audio = _resolve_generated_child_path(save_dir, produced.name)
                validate_output_target(save_dir, final_audio)
                os.replace(produced, final_audio)
                promoted_audio.append(final_audio.as_posix())
        finally:
            shutil.rmtree(acb_stage_dir, ignore_errors=True)

    acb_output_path.unlink()
    logger.debug("Removed %s", acb_output_path)
    _discard_exported_file_sync(exported_files, acb_output_path)
    audio_jobs.append((save_dir.as_posix(), promoted_audio))


def _process_acb_file(
    bundle_path: StdPath,
    save_dir: StdPath,
    acb_file: dict,
    output_root: StdPath,
    unity_version: str | None,
    bundle_cache_root: str | None,
    exported_files: list[StdPath],
    audio_jobs: list[tuple[str, list[str]]],
) -> None:
    cue_name: str = acb_file["cueSheetName"]
    acb_output_path = _replace_suffix_secure(save_dir, cue_name, ".acb")
    if acb_file["formatType"] == 0 or acb_file["spilitFileNum"] == 0:
        acb_textasset_filename: str = acb_file["assetBundleFileName"]
        logger.debug("Try to find %s in %s", acb_textasset_filename, save_dir)
        if (
            _resolve_unsplit_acb(
                bundle_path,
                save_dir,
                acb_textasset_filename,
                cue_name,
                acb_output_path,
                output_root,
                unity_version,
                bundle_cache_root,
                exported_files,
            )
            is None
        ):
            return
        if not acb_output_path.exists():
            _log_missing_acb_source(
                output_root,
                save_dir,
                acb_textasset_filename,
                cue_name,
                exported_files,
            )
            return
    elif not _merge_split_acb(save_dir, acb_file, acb_output_path, exported_files):
        return

    if acb_output_path.exists():
        acb_asset_name = (
            acb_file["assetBundleFileName"].removesuffix(_BYTES_SUFFIX).removesuffix(".acb")
        )
        decode_name = cue_name if cue_name != acb_asset_name else None
        _decode_acb_output(acb_output_path, save_dir, decode_name, exported_files, audio_jobs)
    else:
        logger.warning("%s not found in %s", acb_output_path, save_dir)


def _process_acb_groups(
    bundle_path: StdPath,
    acb_groups: list[tuple[StdPath, list[dict]]],
    output_root: StdPath,
    unity_version: str | None,
    bundle_cache_root: str | None,
    exported_files: list[StdPath],
    audio_jobs: list[tuple[str, list[str]]],
) -> None:
    for save_dir, acb_files in acb_groups:
        for acb_file in acb_files:
            _process_acb_file(
                bundle_path,
                save_dir,
                acb_file,
                output_root,
                unity_version,
                bundle_cache_root,
                exported_files,
                audio_jobs,
            )


def _resolve_usm_split_paths(save_dir: StdPath, usm_split_filenames: list[str]) -> list[StdPath]:
    resolved_paths = []
    for usm_split_filename in usm_split_filenames:
        usm_split_path = _resolve_generated_child_path(
            save_dir, usm_split_filename.removesuffix(_BYTES_SUFFIX)
        )
        if not usm_split_path.exists():
            lower_path = usm_split_path.with_name(usm_split_path.name.lower())
            if not lower_path.exists():
                raise FileNotFoundError(f"{usm_split_path} not found in {save_dir}")
            usm_split_path = validate_contained_file(
                save_dir,
                lower_path.relative_to(save_dir).as_posix(),
            )
            logger.debug("Found %s instead of %s", usm_split_path, usm_split_filename)
        else:
            usm_split_path = validate_contained_file(
                save_dir,
                usm_split_path.relative_to(save_dir).as_posix(),
            )
        resolved_paths.append(usm_split_path)
    return resolved_paths


def _process_movie_group(
    save_dir: StdPath,
    movie_bundles: list[dict],
    usm_in_memory_limit: int,
    exported_files: list[StdPath],
    video_jobs: list[str],
) -> None:
    if len(movie_bundles) == 1:
        movie_bundle = movie_bundles[0]
        usm_output_name = movie_bundle["usmFileName"].removesuffix(_BYTES_SUFFIX)
        usm_output_path = _replace_suffix_secure(save_dir, usm_output_name, ".usm")
        usm_output_path = _resolve_existing_usm_path_sync(usm_output_path, save_dir)
        m2v_path = demux_usm_sources_in_memory(
            [usm_output_path], usm_output_path, save_dir, usm_in_memory_limit
        )
        if m2v_path is not None:
            _discard_exported_file_sync(exported_files, usm_output_path)
            usm_output_path.unlink(missing_ok=True)
            video_jobs.append(m2v_path.as_posix())
            return
    elif len(movie_bundles) > 1:
        pattern = re.compile(r"-\d{3}.usm.bytes")
        usm_output_name = pattern.sub(".usm", movie_bundles[0]["usmFileName"])
        usm_output_path = _replace_suffix_secure(save_dir, usm_output_name, ".usm")
        usm_split_filenames = [item["usmFileName"] for item in movie_bundles]
        resolved_usm_split_paths = _resolve_usm_split_paths(save_dir, usm_split_filenames)
        m2v_path = demux_usm_sources_in_memory(
            resolved_usm_split_paths,
            usm_output_path,
            save_dir,
            usm_in_memory_limit,
        )
        if m2v_path is not None:
            for usm_split_path in resolved_usm_split_paths:
                _discard_exported_file_sync(exported_files, usm_split_path)
                usm_split_path.unlink()
            logger.debug("Demuxed %s in memory to %s", usm_split_filenames, m2v_path.name)
            video_jobs.append(m2v_path.as_posix())
            return
        atomic_write_stream(usm_output_path, _stream_files(resolved_usm_split_paths))
        for usm_split_path in resolved_usm_split_paths:
            _discard_exported_file_sync(exported_files, usm_split_path)
            usm_split_path.unlink()
        logger.debug("Merged %s to %s", usm_split_filenames, usm_output_name)
        exported_files.append(usm_output_path)
    else:
        logger.warning("Empty movieBundleDatas in %s", save_dir)
        return

    if usm_output_path.exists():
        video_jobs.append(usm_output_path.as_posix())


def _process_movie_groups(
    movie_groups: list[tuple[StdPath, list[dict]]],
    usm_in_memory_limit: int,
    exported_files: list[StdPath],
    video_jobs: list[str],
) -> None:
    for save_dir, movie_bundles in movie_groups:
        _process_movie_group(
            save_dir,
            movie_bundles,
            usm_in_memory_limit,
            exported_files,
            video_jobs,
        )


@overload
def _extract_bundle_files_sync(
    bundle_save_path: str,
    bundle: Dict[str, Any],
    extracted_save_path: str,
    unity_version: str | None,
    texture_output_formats: tuple[str, ...],
    bundle_cache_root: str | None = None,
    *,
    live2d_bundle: bool = False,
    webp_method: int | None = None,
    png_compression: str | int | None = None,
    usm_in_memory_limit: int | None = None,
    collect_model3d_facts: Literal[True],
    collect_model3d_evidence: bool = False,
) -> _Model3DBundleWorkerResult: ...


@overload
def _extract_bundle_files_sync(
    bundle_save_path: str,
    bundle: Dict[str, Any],
    extracted_save_path: str,
    unity_version: str | None,
    texture_output_formats: tuple[str, ...],
    bundle_cache_root: str | None = None,
    *,
    live2d_bundle: bool = False,
    webp_method: int | None = None,
    png_compression: str | int | None = None,
    usm_in_memory_limit: int | None = None,
    collect_model3d_facts: Literal[False] = False,
    collect_model3d_evidence: Literal[False] = False,
) -> _LegacyBundleWorkerResult: ...


@overload
def _extract_bundle_files_sync(
    bundle_save_path: str,
    bundle: Dict[str, Any],
    extracted_save_path: str,
    unity_version: str | None,
    texture_output_formats: tuple[str, ...],
    bundle_cache_root: str | None = None,
    *,
    live2d_bundle: bool = False,
    webp_method: int | None = None,
    png_compression: str | int | None = None,
    usm_in_memory_limit: int | None = None,
    collect_model3d_facts: bool,
    collect_model3d_evidence: bool = False,
) -> _LegacyBundleWorkerResult | _Model3DBundleWorkerResult: ...


def _extract_bundle_files_sync(
    bundle_save_path: str,
    bundle: Dict[str, Any],
    extracted_save_path: str,
    unity_version: str | None,
    texture_output_formats: tuple[str, ...],
    bundle_cache_root: str | None = None,
    *,
    live2d_bundle: bool = False,
    webp_method: int | None = None,
    png_compression: str | int | None = None,
    usm_in_memory_limit: int | None = None,
    collect_model3d_facts: bool = False,
    collect_model3d_evidence: bool = False,
) -> _LegacyBundleWorkerResult | _Model3DBundleWorkerResult:
    """Extract one bundle in a worker.

    ``collect_model3d_evidence`` is the opt-in evidence path: it is honoured only together with
    ``collect_model3d_facts``, parses an owned digest-bound snapshot instead of re-opening the
    path, and raises ``Model3DEvidenceError`` on any refusal. It never falls back to the path
    loader. With it off, behaviour is exactly the legacy one.
    """

    from updater.media.images import DEFAULT_PNG_COMPRESSION, DEFAULT_WEBP_METHOD

    in_memory_limit: int = (
        DEFAULT_USM_IN_MEMORY_MAX_BYTES if usm_in_memory_limit is None else usm_in_memory_limit
    )
    bundle_path = StdPath(bundle_save_path)
    output_root = StdPath(extracted_save_path)
    snapshot: BundleSnapshot | None = None
    if collect_model3d_evidence:
        if not collect_model3d_facts:
            raise Model3DEvidenceError("model3d evidence requires model3d fact collection")
        snapshot = acquire_bundle_snapshot(bundle_path, unity_version)
        unity_file = snapshot.environment
    else:
        unity_file = _load_unity_bundle(bundle_path, unity_version)

    logger.debug("Loaded bundle %s from %s", bundle.get("bundleName"), bundle_save_path)

    raw_bundle_name = bundle.get("bundleName", "")
    bundle_name = raw_bundle_name if isinstance(raw_bundle_name, str) else ""
    object_facts = UnityObjectExtractionFacts() if collect_model3d_facts else None
    if object_facts is not None and snapshot is not None:
        object_facts.captures = {}
    extract_kwargs = {
        "live2d_bundle": live2d_bundle,
        "webp_method": DEFAULT_WEBP_METHOD if webp_method is None else webp_method,
        "png_compression": DEFAULT_PNG_COMPRESSION if png_compression is None else png_compression,
    }
    if object_facts is None:
        exported_files, post_process_acb_files, post_process_movie_bundles = extract_unity_objects(
            unity_file,
            output_root,
            texture_output_formats,
            **extract_kwargs,
        )
    else:
        exported_files, post_process_acb_files, post_process_movie_bundles = extract_unity_objects(
            unity_file,
            output_root,
            texture_output_formats,
            **extract_kwargs,
            extraction_facts=object_facts,
            bundle_name=bundle_name,
        )

    fbx_facts: list[FbxExportFact] = []
    if bundle.get("_enable_model3d_fbx_export", False):
        if _has_mesh_scene(unity_file):
            if collect_model3d_facts:
                fact_count_before = len(fbx_facts)
                _export_model_fbx(
                    unity_file,
                    output_root,
                    bundle["bundleName"],
                    exported_files,
                    fbx_facts=fbx_facts,
                )
                if (
                    object_facts is not None
                    and len(fbx_facts) > fact_count_before
                    and fbx_facts[-1].status == "written"
                ):
                    overwritten_paths = {
                        path
                        for path in (
                            fbx_facts[-1].model_path,
                            *fbx_facts[-1].texture_paths,
                        )
                        if path is not None
                    }
                    object_facts.records[:] = [
                        fact for fact in object_facts.records if fact.path not in overwritten_paths
                    ]
            else:
                _export_model_fbx(unity_file, output_root, bundle["bundleName"], exported_files)
        elif collect_model3d_facts:
            fbx_facts.append(
                FbxExportFact(
                    bundle_name=bundle_name,
                    status="not_attempted",
                    diagnostic="no mesh scene; existing FBX content gate",
                )
            )
    elif collect_model3d_facts:
        fbx_facts.append(
            FbxExportFact(
                bundle_name=bundle_name,
                status="disabled",
                diagnostic="FBX export feature flag is disabled",
            )
        )
    audio_jobs: list[tuple[str, list[str]]] = []
    video_jobs: list[str] = []

    logger.debug(
        "Extracted %d files from %s, list: %s",
        len(exported_files),
        bundle_save_path,
        exported_files,
    )

    _process_acb_groups(
        bundle_path,
        post_process_acb_files,
        output_root,
        unity_version,
        bundle_cache_root,
        exported_files,
        audio_jobs,
    )
    _process_movie_groups(
        post_process_movie_bundles,
        in_memory_limit,
        exported_files,
        video_jobs,
    )

    validated_exported_files = []
    seen_paths: set[StdPath] = set()
    for path in exported_files:
        validated = validate_contained_file(output_root, path.relative_to(output_root).as_posix())
        if validated not in seen_paths:
            seen_paths.add(validated)
            validated_exported_files.append(validated)
    result = (
        [path.as_posix() for path in validated_exported_files],
        audio_jobs,
        video_jobs,
    )
    if not collect_model3d_facts:
        return result

    assert object_facts is not None
    for fact in object_facts.records:
        validate_contained_file(output_root, fact.path)
    for fbx_fact in fbx_facts:
        if fbx_fact.model_path is not None:
            validate_contained_file(output_root, fbx_fact.model_path)
        for texture_path in fbx_fact.texture_paths:
            validate_contained_file(output_root, texture_path)
    coverage = object_facts.animation_clip_coverage
    assert coverage is not None
    facts = Model3DExtractionFacts(
        object_records=tuple(object_facts.records),
        animation_clip_coverage=coverage,
        fbx_exports=tuple(fbx_facts),
        capture=snapshot.capture(object_facts.captures or {}) if snapshot is not None else None,
    )
    return (*result, facts)


def extract_collection_sync(
    plan,
    bundle_payloads: list[tuple[str, bytes]],
    unity_version: str,
    manifest_path: str,
) -> "GlbCollectionExtraction":
    """Load and validate one logical package as a Unity collection (#37).

    The plan's bundles load as one cross-reference-capable collection, L2
    reachability runs from the plan's roots, and the package manifest records
    input checksums, versions, and L0/L2 summaries.  A package with required
    (error) findings is not publishable: nothing is written and the refusal
    carries the source/target identities.  Per-object export joins this path
    in Phase 4; the one-Bundle :func:`_extract_bundle_files_sync` stays the
    path for standard and Live2D extraction.
    """

    from updater.extract.glb.collection import (
        GlbCollectionExtraction,
        PackageNotPublishable,
        build_package_manifest,
        load_package_collection,
        persist_package_manifest,
        validate_collection_reachability,
    )

    environment, table = load_package_collection(plan, bundle_payloads, unity_version)
    report = validate_collection_reachability(environment, table, plan.roots)
    if not report.publishable:
        raise PackageNotPublishable(report)
    manifest = build_package_manifest(
        plan, bundle_payloads, unity_version, report, environment, table
    )
    manifest_path_obj = StdPath(manifest_path)
    manifest_path_obj.parent.mkdir(parents=True, exist_ok=True)
    persist_package_manifest(manifest_path_obj, manifest)
    return GlbCollectionExtraction(manifest=manifest, report=report)


def export_root_glb_sync(
    plan,
    bundle_payloads: list[tuple[str, bytes]],
    unity_version: str,
    package_manifest_path: str,
    root_identity: tuple[int, int],
    glb_path: str,
    export_manifest_path: str,
    *,
    include_fbx_diagnostic: bool = False,
    fbx_path: str | None = None,
) -> "GlbExport":
    """Export one root's subtree as an atomically published GLB (#38).

    The package loads and validates exactly like
    :func:`extract_collection_sync`; a non-publishable package is refused
    before anything is written.  Otherwise the root-scoped GLB is built in
    memory, structurally validated, and only then published atomically
    together with its export manifest (and optional FBX diagnostic).
    """

    from updater.extract.glb.collection import (
        GlbCollectionExtraction,
        PackageNotPublishable,
        build_package_manifest,
        load_package_collection,
        persist_package_manifest,
        validate_collection_reachability,
    )
    from updater.extract.glb.export import export_root_glb, persist_export_manifest
    from updater.security import atomic_write_bytes

    environment, table = load_package_collection(plan, bundle_payloads, unity_version)
    report = validate_collection_reachability(environment, table, plan.roots)
    if not report.publishable:
        raise PackageNotPublishable(report)
    package_manifest = build_package_manifest(
        plan, bundle_payloads, unity_version, report, environment, table
    )
    extraction = GlbCollectionExtraction(manifest=package_manifest, report=report)
    export = export_root_glb(
        environment,
        table,
        extraction,
        root_identity,
        include_fbx_diagnostic=include_fbx_diagnostic,
    )

    glb_target = StdPath(glb_path)
    glb_target.parent.mkdir(parents=True, exist_ok=True)
    export_manifest_target = StdPath(export_manifest_path)
    export_manifest_target.parent.mkdir(parents=True, exist_ok=True)
    package_manifest_target = StdPath(package_manifest_path)
    package_manifest_target.parent.mkdir(parents=True, exist_ok=True)

    persist_package_manifest(package_manifest_target, package_manifest)
    atomic_write_bytes(glb_target, export.glb_bytes)
    persist_export_manifest(export_manifest_target, export.manifest)
    if include_fbx_diagnostic and export.fbx_diagnostic is not None and fbx_path:
        fbx_target = StdPath(fbx_path)
        fbx_target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(fbx_target, export.fbx_diagnostic)
    return export
