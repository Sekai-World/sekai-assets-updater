"""Async per-bundle extraction orchestration: pool submit and media fan-out."""

import asyncio
import logging
from dataclasses import replace
from functools import partial
from pathlib import Path as StdPath
from typing import Dict, List

from anyio import Path

from updater.extract.sync_worker import Model3DExtractionFacts, _extract_bundle_files_sync
from updater.extract.unity_objects import EVIDENCE_FACT_TYPES
from updater.media.audio import process_extracted_audio_file
from updater.media.images import (
    get_texture_output_formats,
    get_texture_png_compression,
    get_texture_webp_method,
)
from updater.media.video import get_usm_in_memory_limit, process_video_jobs
from updater.model3d_evidence import EvidenceCollector, Model3DEvidenceError
from updater.modes import is_live2d_bundle
from updater.runtime import runtime as _bundle_runtime
from updater.security import validate_contained_file

logger = logging.getLogger("live2d")

_get_shared_audio_file_semaphore = _bundle_runtime.audio_file_semaphore


def _resolve_extract_pool(config, cost_class: str | None):
    """Select the core or media extract pool for an artifact's cost class."""

    return _bundle_runtime.extract_pool_for(config, cost_class)


def _discard_exported_file(exported_files: list[Path], file_path: Path) -> None:
    try:
        exported_files.remove(file_path)
        return
    except ValueError:
        pass

    file_path_lower = file_path.with_name(file_path.name.lower())
    try:
        exported_files.remove(file_path_lower)
    except ValueError:
        logger.debug("%s not tracked in exported_files, skip removal", file_path)


def _filter_model3d_facts_to_final_files(
    facts: Model3DExtractionFacts,
    exported_files: List[Path],
    extracted_root: StdPath,
) -> Model3DExtractionFacts:
    """Keep only facts backed by files that survived cleanup and remain contained."""

    extracted_root = extracted_root.absolute()
    final_paths: set[str] = set()
    for file_path in exported_files:
        standard_path = StdPath(file_path.as_posix()).absolute()
        relative_path = standard_path.relative_to(extracted_root).as_posix()
        if not standard_path.exists():
            continue
        contained_path = validate_contained_file(extracted_root, relative_path)
        final_paths.add(contained_path.relative_to(extracted_root).as_posix())

    object_records = []
    for fact in facts.object_records:
        if fact.path not in final_paths:
            continue
        validate_contained_file(extracted_root, fact.path)
        object_records.append(fact)
    fbx_exports = []
    for export in facts.fbx_exports:
        if export.status != "written":
            fbx_exports.append(export)
            continue

        model_path = export.model_path if export.model_path in final_paths else None
        texture_paths = tuple(path for path in export.texture_paths if path in final_paths)
        if model_path is None and not texture_paths:
            continue
        if model_path is not None:
            validate_contained_file(extracted_root, model_path)
        for texture_path in texture_paths:
            validate_contained_file(extracted_root, texture_path)
        fbx_exports.append(replace(export, model_path=model_path, texture_paths=texture_paths))

    return replace(
        facts,
        object_records=tuple(object_records),
        fbx_exports=tuple(fbx_exports),
    )


async def _append_audio_outputs(
    exported_files: List[Path],
    audio_jobs: list[tuple[str, list[str]]],
    extracted_save_path: Path,
    config,
) -> None:
    audio_file_semaphore = _get_shared_audio_file_semaphore(config)
    extracted_root = StdPath(extracted_save_path.as_posix())
    for save_dir_path, extracted_audio_files in audio_jobs:
        save_dir = Path(save_dir_path)
        audio_tasks = [
            asyncio.create_task(
                process_extracted_audio_file(
                    extracted_audio_file,
                    save_dir,
                    config,
                    audio_file_semaphore,
                )
            )
            for extracted_audio_file in extracted_audio_files
        ]
        audio_results = await asyncio.gather(*audio_tasks)
        for audio_files in audio_results:
            for audio_file in audio_files:
                exported_files.append(
                    Path(
                        validate_contained_file(
                            extracted_root,
                            StdPath(audio_file.as_posix()).relative_to(extracted_root).as_posix(),
                        ).as_posix()
                    )
                )


async def _append_video_outputs(
    exported_files: List[Path],
    video_jobs: list[str],
    extracted_save_path: Path,
    config,
) -> None:
    extracted_root = StdPath(extracted_save_path.as_posix())
    for video_files, discarded_files in await process_video_jobs(video_jobs, config):
        for video_file in video_files:
            exported_files.append(
                Path(
                    validate_contained_file(
                        extracted_root,
                        StdPath(video_file.as_posix()).relative_to(extracted_root).as_posix(),
                    ).as_posix()
                )
            )
        for discarded_file in discarded_files:
            _discard_exported_file(exported_files, discarded_file)


async def _cleanup_extracted_files(
    exported_files: List[Path],
    extracted_save_path: Path,
) -> None:
    extracted_root = StdPath(extracted_save_path.as_posix())
    for file in exported_files[:]:
        validate_contained_file(
            extracted_root,
            StdPath(file.as_posix()).relative_to(extracted_root).as_posix(),
        )
        if file.suffix in [".bytes", ".acb", ".usm"]:
            await file.unlink()
            logger.debug("Removed %s in cleanup stage", file)
            exported_files.remove(file)


def _finalize_model3d_evidence(facts: Model3DExtractionFacts) -> Model3DExtractionFacts:
    """Turn the worker's capture into a collector with one row per surviving evidence object.

    Rows follow the already-filtered facts, so a file that was overwritten, cleaned up or
    filtered away never leaves a row describing bytes that are no longer there. Every surviving
    evidence-eligible fact must have a matching capture, or the evidence is refused.
    """

    capture = facts.capture
    if capture is None:
        return facts
    collector = EvidenceCollector(capture.snapshot, capture.entries)
    for fact in facts.object_records:
        if fact.unity_type not in EVIDENCE_FACT_TYPES:
            continue
        observed = capture.objects.get(fact.path)
        if (
            observed is None
            or observed.unity_type != fact.unity_type
            or (observed.file_index, observed.path_id) != tuple(fact.identity[1:])
        ):
            raise Model3DEvidenceError(f"no matching object capture for the fact at {fact.path!r}")
        collector.record_object(
            path=fact.path,
            file_index=observed.file_index,
            path_id=observed.path_id,
            class_id=observed.class_id,
            unity_type=observed.unity_type,
            native_json=observed.native_json,
            payload=observed.payload,
            transform_id=observed.transform_id,
            transform_version=observed.transform_version,
        )
    finalized: Model3DExtractionFacts = replace(facts, capture=None, evidence=collector)
    return finalized


async def extract_asset_bundle(
    bundle_save_path: Path,
    bundle: Dict[str, str],
    extracted_save_path: Path,
    unity_version: str | None = None,
    config=None,
    bundle_cache_root: Path | None = None,
    cost_class: str | None = None,
    *,
    collect_model3d_facts: bool = False,
    collect_model3d_evidence: bool = False,
) -> List[Path] | tuple[List[Path], Model3DExtractionFacts]:
    """Extract the asset bundle to the specified directory.

    ``cost_class`` is the adaptive scheduler's advisory tag: media-classified
    bundles run on the media extract pool, all other values (including None)
    keep the legacy shared pool.

    By default this returns the legacy file list. With ``collect_model3d_facts``
    enabled it returns ``(file_list, facts)``; fact paths are validated relative
    to ``extracted_save_path`` at the worker boundary and filtered against files
    that survive post-processing cleanup.

    ``collect_model3d_evidence`` additionally parses an owned, digest-bound snapshot of the
    bundle and returns the facts with an evidence collector; it requires
    ``collect_model3d_facts`` and raises ``Model3DEvidenceError`` instead of degrading.
    """
    if collect_model3d_evidence and not collect_model3d_facts:
        raise Model3DEvidenceError("model3d evidence requires model3d fact collection")
    live2d_bundle = is_live2d_bundle(bundle)
    if getattr(config, "UPDATER_MODE", "assets") in {"live2d", "live2d-associated"} and bundle.get(
        "bundleName", ""
    ).startswith("live2d/motion/"):
        return []
    loop = asyncio.get_running_loop()
    worker_bundle = dict(bundle)
    worker_bundle["_enable_model3d_fbx_export"] = bool(  # type: ignore[index]
        getattr(config, "ENABLE_MODEL3D_FBX_EXPORT", False)
    )
    worker_pool = _resolve_extract_pool(config, cost_class)
    texture_formats = get_texture_output_formats(config)
    webp_method = get_texture_webp_method(config)
    png_compression = get_texture_png_compression(config)
    usm_in_memory_limit = get_usm_in_memory_limit(config)
    bundle_cache_path = bundle_cache_root.as_posix() if bundle_cache_root is not None else None
    if collect_model3d_facts:
        worker_result = await loop.run_in_executor(
            worker_pool,
            partial(
                _extract_bundle_files_sync,
                bundle_save_path.as_posix(),
                worker_bundle,
                extracted_save_path.as_posix(),
                unity_version,
                texture_formats,
                bundle_cache_path,
                live2d_bundle=live2d_bundle,
                webp_method=webp_method,
                png_compression=png_compression,
                usm_in_memory_limit=usm_in_memory_limit,
                collect_model3d_facts=True,
                collect_model3d_evidence=collect_model3d_evidence,
            ),
        )
        exported_paths, audio_jobs, video_jobs, extraction_facts = worker_result
        extracted_root = StdPath(extracted_save_path.as_posix())
        for fact in extraction_facts.object_records:
            validate_contained_file(extracted_root, fact.path)
        for fbx_fact in extraction_facts.fbx_exports:
            if fbx_fact.model_path is not None:
                validate_contained_file(extracted_root, fbx_fact.model_path)
            for texture_path in fbx_fact.texture_paths:
                validate_contained_file(extracted_root, texture_path)
    else:
        worker_result = await loop.run_in_executor(
            worker_pool,
            partial(
                _extract_bundle_files_sync,
                bundle_save_path.as_posix(),
                worker_bundle,
                extracted_save_path.as_posix(),
                unity_version,
                texture_formats,
                bundle_cache_path,
                live2d_bundle=live2d_bundle,
                webp_method=webp_method,
                png_compression=png_compression,
                usm_in_memory_limit=usm_in_memory_limit,
            ),
        )
        exported_paths, audio_jobs, video_jobs = worker_result
        extraction_facts = None

    exported_files: List[Path] = [Path(path) for path in exported_paths]

    await _append_audio_outputs(exported_files, audio_jobs, extracted_save_path, config)
    await _append_video_outputs(exported_files, video_jobs, extracted_save_path, config)
    await _cleanup_extracted_files(exported_files, extracted_save_path)

    if extraction_facts is not None:
        extraction_facts = _filter_model3d_facts_to_final_files(
            extraction_facts,
            exported_files,
            StdPath(extracted_save_path.as_posix()),
        )
        extraction_facts = _finalize_model3d_evidence(extraction_facts)
        return exported_files, extraction_facts
    return exported_files
