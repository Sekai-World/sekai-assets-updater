"""Bridge verified extraction outputs into model3d publication candidates.

The extraction facts are classifications, not paths to blindly publish: every
selected artifact must also be present in the caller's final upload list and
readable as a regular file below the supplied extraction root. Unity object
categories come only from ``UnityObjectFact.unity_type``; filenames are never
used to infer them.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import NoReturn, TypeAlias, cast

from updater.extract.sync_worker import (
    FbxExportFact,
    Model3DExtractionFacts,
)
from updater.extract.unity_objects import AnimationClipCoverage, UnityObjectFact
from updater.model3d_evidence import (
    BINDING_BYTES_ONLY,
    BINDING_PAYLOAD_IDENTICAL,
    DIGEST_ORIGIN_POST_WRITE_READ,
    ROLE_DATA,
    EvidenceCollector,
    Model3DEvidenceError,
    read_pinned_file,
)
from updater.model3d_manifest import (
    MANIFEST_REGIONS,
    Model3DManifestError,
    build_model_bundle_manifest,
    validate_manifest_path,
)
from updater.model3d_publication import BundlePublication
from updater.security import validate_contained_file

PathInput: TypeAlias = str | os.PathLike[str]

_MODEL_OBJECT_TYPES = {
    "Avatar": "avatars",
    "Material": "materials",
    "GameObject": "prefabs",
}
_IGNORED_OBJECT_TYPES = {"Texture2D", "Texture2DArray", "Sprite"}
_SUPPORTED_OBJECT_TYPES = _IGNORED_OBJECT_TYPES | set(_MODEL_OBJECT_TYPES) | {"AnimationClip"}


class Model3DProducerError(ValueError):
    """Raised when extraction facts cannot safely describe publication bytes."""


@dataclass(frozen=True, slots=True)
class Model3DProducerResult:
    """Candidate plus an explicit statement about AnimationClip inventory coverage.

    ``animation_clip_coverage_proven`` is intentionally independent of whether
    a candidate was produced. A caller may publish a candidate with unresolved
    coverage only after applying its own policy to the diagnostic.
    """

    candidate: BundlePublication | None
    animation_clip_coverage_proven: bool
    animation_clip_coverage_diagnostic: str


def _fail(message: str) -> NoReturn:
    raise Model3DProducerError(message)


def _path_text(value: object, field: str) -> str:
    try:
        raw = os.fspath(value)  # type: ignore[arg-type]
    except TypeError as exc:
        raise Model3DProducerError(f"{field} must be a path-like string") from exc
    if not isinstance(raw, str) or not raw or "\x00" in raw or "\\" in raw:
        _fail(f"{field} must be a non-empty POSIX path")
    return raw


def _safe_root_relative_path(value: object, field: str) -> str:
    raw = _path_text(value, field)
    if raw.startswith("/") or any(part in {"", ".", ".."} for part in raw.split("/")):
        _fail(f"{field} must be a safe path relative to extracted_root: {raw!r}")
    return raw


def _prepare_root(value: PathInput) -> Path:
    raw = _path_text(value, "extracted_root")
    if not raw.startswith("/") or any(part in {"", ".", ".."} for part in raw.split("/")[1:]):
        _fail("extracted_root must be an absolute, normalized path")
    root = Path(raw)
    try:
        info = os.lstat(root)
    except OSError as exc:
        raise Model3DProducerError(f"cannot inspect extracted_root: {exc}") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        _fail("extracted_root must be a real directory, not a symlink")
    # This also checks every existing ancestor of root for symlinks.
    try:
        validate_contained_file(root, "__model3d_root_probe__")
    except FileNotFoundError:
        # The probe is expected not to exist. The helper still validates root
        # and its ancestors before attempting to open it.
        pass
    except (ValueError, NotADirectoryError) as exc:
        raise Model3DProducerError(f"unsafe extracted_root: {exc}") from exc
    return root


def _normalize_final_upload_paths(root: Path, paths: Iterable[PathInput]) -> dict[str, Path]:
    if isinstance(paths, (str, bytes, bytearray)):
        _fail("final_upload_paths must be an iterable of paths")
    try:
        entries = list(paths)
    except (TypeError, ValueError) as exc:
        raise Model3DProducerError("final_upload_paths could not be read") from exc

    normalized: dict[str, Path] = {}
    for index, entry in enumerate(entries):
        raw = _path_text(entry, f"final_upload_paths[{index}]")
        if raw.startswith("/"):
            if any(part in {"", ".", ".."} for part in raw.split("/")[1:]):
                _fail(f"final_upload_paths[{index}] contains an invalid path component")
            absolute = Path(raw)
            try:
                relative = absolute.relative_to(root).as_posix()
            except ValueError:
                _fail(f"final_upload_paths[{index}] escapes extracted_root")
            relative = _safe_root_relative_path(relative, f"final_upload_paths[{index}]")
        else:
            relative = _safe_root_relative_path(raw, f"final_upload_paths[{index}]")

        if relative in normalized:
            _fail(f"final_upload_paths contains duplicate path {relative!r}")
        try:
            checked = validate_contained_file(root, relative)
        except (OSError, ValueError) as exc:
            raise Model3DProducerError(
                f"final upload path {relative!r} is not a regular contained file: {exc}"
            ) from exc
        normalized[relative] = checked
    return normalized


def _fact_relative_path(
    root: Path,
    bundle_name: str,
    value: object,
    field: str,
    final_paths: dict[str, Path],
) -> tuple[str, str]:
    root_relative = _safe_root_relative_path(value, field)
    prefix = f"{bundle_name}/"
    if not root_relative.startswith(prefix):
        _fail(f"{field} must be below the exact bundleName prefix {prefix!r}")
    bundle_relative = root_relative[len(prefix) :]
    try:
        validate_manifest_path(bundle_relative)
    except Model3DManifestError as exc:
        raise Model3DProducerError(f"unsafe bundle-relative path in {field}: {exc}") from exc
    if root_relative not in final_paths:
        _fail(f"{field} is not in the final upload list: {root_relative!r}")
    # Revalidate here rather than trusting only the upload-list entry. This
    # keeps the fact path itself bound to the extraction root at read time.
    try:
        checked = validate_contained_file(root, root_relative)
        if checked != final_paths[root_relative]:
            _fail(f"{field} resolves differently from its final upload entry")
    except (OSError, ValueError) as exc:
        raise Model3DProducerError(f"cannot validate {field} {root_relative!r}: {exc}") from exc
    return root_relative, bundle_relative


def _read_fact_bytes(root: Path, root_relative: str) -> bytes:
    try:
        payload = validate_contained_file(root, root_relative).read_bytes()
    except (OSError, ValueError) as exc:
        raise Model3DProducerError(
            f"cannot read extracted artifact {root_relative!r}: {exc}"
        ) from exc
    if not isinstance(payload, bytes):  # pragma: no cover - Path.read_bytes contract
        _fail(f"extracted artifact {root_relative!r} did not yield bytes")
    return payload


def _read_evidenced_bytes(
    root: Path,
    root_relative: str,
    evidence: EvidenceCollector | None,
    *,
    object_backed: bool,
) -> bytes:
    """Read one fact's file; with evidence, through one pinned open and a digest check.

    An object-backed file must equal the payload digest recorded when it was written. Any other
    file (the FBX and its textures) has no earlier digest and is recorded as read here.
    """

    if evidence is None:
        return _read_fact_bytes(root, root_relative)
    expected_sha256: str | None = None
    expected_size: int | None = None
    if object_backed:
        expected = evidence.object_payload(root_relative)
        if expected is None:
            raise Model3DEvidenceError(f"no object evidence was recorded for {root_relative!r}")
        expected_sha256, expected_size = expected.sha256, expected.size
    return read_pinned_file(
        root, root_relative, expected_sha256=expected_sha256, expected_size=expected_size
    ).data


def _record_evidence_outputs(
    evidence: EvidenceCollector,
    bundle_path: str,
    files: dict[str, bytes],
    object_backed: set[str],
) -> None:
    """Record every file the candidate carries, as the exact bytes that were read and checked.

    A publication key is ``<bundle>/<relative path>``, which is also the extraction-root path of
    the file, so an object-backed output names its own path as its source row.
    """

    for relative_path in sorted(files):
        key = f"{bundle_path}/{relative_path}"
        if relative_path in object_backed:
            evidence.record_output(
                key=key,
                role=ROLE_DATA,
                payload=files[relative_path],
                binding=BINDING_PAYLOAD_IDENTICAL,
                source_path=key,
            )
        else:
            evidence.record_output(
                key=key,
                role=ROLE_DATA,
                payload=files[relative_path],
                binding=BINDING_BYTES_ONLY,
                digest_origin=DIGEST_ORIGIN_POST_WRITE_READ,
            )


def _checked_identity(value: object, bundle_name: str, field: str) -> tuple[str, int, int]:
    if (
        not isinstance(value, tuple)
        or len(value) != 3
        or value[0] != bundle_name
        or type(value[1]) is not int
        or type(value[2]) is not int
    ):
        _fail(f"{field} has a missing, malformed, or wrong-bundle Unity identity")
    return cast(tuple[str, int, int], value)


def _checked_clip_name(value: object, field: str) -> str:
    if not isinstance(value, str):
        _fail(f"{field} is missing a usable AnimationClip name")
    code_units = sum(2 if ord(character) > 0xFFFF else 1 for character in value)
    if code_units == 0 or code_units > 1024:
        _fail(f"{field} has an invalid AnimationClip name length")
    return value


def _checked_coverage(
    coverage: AnimationClipCoverage, clip_facts: list[UnityObjectFact]
) -> tuple[bool, str]:
    container_count = coverage.container_animation_clip_count
    non_container_count = coverage.non_container_animation_clip_count
    if (
        not isinstance(coverage.scope, str)
        or not coverage.scope
        or type(container_count) is not int
        or container_count < 0
        or type(coverage.complete) is not bool
        or (
            non_container_count is not None
            and (type(non_container_count) is not int or non_container_count < 0)
        )
        or not isinstance(coverage.diagnostic, str)
    ):
        _fail("AnimationClip coverage facts are malformed")
    if coverage.complete:
        _fail("partial AnimationClip coverage scopes cannot assert complete bundle coverage")

    if coverage.scope == "loaded_serialized_objects_table":
        if non_container_count is None:
            _fail(
                "loaded serialized-object coverage requires the known count of successfully "
                "exported non-container AnimationClips"
            )
        expected_count = container_count + non_container_count
        if len(clip_facts) != expected_count:
            _fail(
                "cannot represent the loaded serialized-object AnimationClip index: "
                f"coverage reports {container_count} container and {non_container_count} "
                f"successfully exported non-container clips ({expected_count} total), "
                f"but {len(clip_facts)} verified clip outputs were supplied"
            )
        return (
            False,
            "AnimationClip coverage is not proven complete for the bundle; "
            "the index represents the loaded serialized-object table only. "
            f"container={container_count}, exported_non_container={non_container_count}. "
            f"{coverage.diagnostic}",
        )

    if coverage.scope == "container_entries_only":
        if non_container_count is not None and non_container_count > 0:
            _fail(
                "container-only AnimationClip facts cannot represent observed "
                f"non-container clips ({non_container_count})"
            )
        if len(clip_facts) != container_count:
            _fail(
                "cannot represent the container-only AnimationClip index: "
                f"coverage reports {container_count} container clips but "
                f"{len(clip_facts)} verified clip outputs were supplied"
            )
        return (
            False,
            "AnimationClip coverage is not proven complete for the bundle; "
            f"scope={coverage.scope!r}, "
            f"non_container_animation_clip_count={non_container_count!r}. "
            f"{coverage.diagnostic}",
        )

    _fail(f"unsupported AnimationClip coverage scope {coverage.scope!r}")


def produce_bundle_publication_candidate(
    *,
    extracted_root: PathInput,
    bundle_name: str,
    region: str,
    facts: Model3DExtractionFacts,
    final_upload_paths: Iterable[PathInput],
) -> Model3DProducerResult:
    """Build a caller-reviewable ``BundlePublication`` from final local outputs.

    Fact and upload-list paths may be supplied relative to ``extracted_root``;
    absolute upload-list paths are also accepted because extraction currently
    returns absolute ``Path`` objects. All facts converted into the contract
    must sit below ``bundle_name/``. Contract paths are stripped to be relative
    to that bundle.
    """

    if not isinstance(bundle_name, str):
        _fail("bundle_name must be a string")
    try:
        bundle_path = validate_manifest_path(bundle_name)
    except Model3DManifestError as exc:
        raise Model3DProducerError(f"unsafe bundle_name: {exc}") from exc
    if not isinstance(region, str) or region not in MANIFEST_REGIONS:
        _fail(f"region must be one of {MANIFEST_REGIONS!r}")
    if not isinstance(facts, Model3DExtractionFacts):
        _fail("facts must be Model3DExtractionFacts")

    root = _prepare_root(extracted_root)
    final_paths = _normalize_final_upload_paths(root, final_upload_paths)
    evidence = facts.evidence
    if evidence is None and facts.capture is not None:
        raise Model3DEvidenceError("evidence capture was not finalized into a collector")

    coverage = facts.animation_clip_coverage
    if not isinstance(coverage, AnimationClipCoverage):
        _fail("facts must include AnimationClipCoverage")

    clip_fact_records: list[UnityObjectFact] = []
    optional_model_fact_records: list[UnityObjectFact] = []
    try:
        raw_records = tuple(facts.object_records)
    except (TypeError, ValueError) as exc:
        raise Model3DProducerError("object_records must be an iterable") from exc
    for index, record in enumerate(raw_records):
        if not isinstance(record, UnityObjectFact):
            _fail(f"object_records[{index}] is not a UnityObjectFact")
        if (
            not isinstance(record.unity_type, str)
            or record.unity_type not in _SUPPORTED_OBJECT_TYPES
        ):
            _fail(f"object_records[{index}] has unsupported Unity type {record.unity_type!r}")
        if record.unity_type == "AnimationClip":
            clip_fact_records.append(record)
        elif record.unity_type in _MODEL_OBJECT_TYPES:
            optional_model_fact_records.append(record)

    clip_records: list[tuple[str, str, bytes]] = []
    selected_root_paths: set[str] = set()
    selected_identities: set[tuple[str, int, int]] = set()

    for index, record in enumerate(clip_fact_records):
        field = f"object_records[{index}]"
        identity = _checked_identity(record.identity, bundle_path, f"{field}.identity")
        if identity in selected_identities:
            _fail(f"duplicate Unity object identity in {field}: {identity!r}")
        selected_identities.add(identity)
        root_relative, bundle_relative = _fact_relative_path(
            root, bundle_path, record.path, f"{field}.path", final_paths
        )
        if root_relative in selected_root_paths:
            _fail(f"duplicate or conflicting model3d fact path {root_relative!r}")
        selected_root_paths.add(root_relative)
        payload = _read_evidenced_bytes(root, root_relative, evidence, object_backed=True)

        if record.unity_type == "AnimationClip":
            name = _checked_clip_name(record.animation_clip_name, field)
            clip_records.append((bundle_relative, name, payload))

    coverage_proven, coverage_diagnostic = _checked_coverage(coverage, clip_fact_records)

    try:
        raw_fbx_exports = tuple(facts.fbx_exports)
    except (TypeError, ValueError) as exc:
        raise Model3DProducerError("fbx_exports must be an iterable") from exc
    if len(raw_fbx_exports) > 1:
        _fail("facts contain duplicate FBX export outcomes")

    model_payload: bytes | None = None
    texture_files: dict[str, bytes] = {}
    if raw_fbx_exports:
        export = raw_fbx_exports[0]
        if not isinstance(export, FbxExportFact):
            _fail("fbx_exports entries must be FbxExportFact values")
        if not isinstance(export.status, str):
            _fail("FBX export status must be a string")
        if isinstance(export.texture_paths, (str, bytes)) or not isinstance(
            export.texture_paths, Iterable
        ):
            _fail("FBX texture_paths must be an iterable of paths")
        if export.bundle_name != bundle_path:
            _fail("FBX export bundle_name does not match bundle_name")
        if export.status == "written":
            if export.model_path is None:
                _fail("written FBX export is missing its model_path")
            model_root_path, model_relative = _fact_relative_path(
                root, bundle_path, export.model_path, "fbx_exports[0].model_path", final_paths
            )
            if model_relative != "fbx/model.fbx":
                _fail("written FBX model must use the fixed bundle-relative path fbx/model.fbx")
            if model_root_path in selected_root_paths:
                _fail("FBX model path conflicts with a Unity object fact")
            selected_root_paths.add(model_root_path)
            model_payload = _read_evidenced_bytes(
                root, model_root_path, evidence, object_backed=False
            )

            seen_texture_paths: set[str] = set()
            for index, texture_path in enumerate(export.texture_paths):
                texture_root_path, texture_relative = _fact_relative_path(
                    root,
                    bundle_path,
                    texture_path,
                    f"fbx_exports[0].texture_paths[{index}]",
                    final_paths,
                )
                if texture_root_path in seen_texture_paths:
                    _fail(f"duplicate FBX texture path {texture_root_path!r}")
                seen_texture_paths.add(texture_root_path)
                if texture_root_path in selected_root_paths:
                    _fail(f"FBX texture conflicts with another artifact: {texture_root_path!r}")
                selected_root_paths.add(texture_root_path)
                relative = PurePosixPath(texture_relative)
                if relative.parent != PurePosixPath("fbx") or relative.suffix.lower() != ".png":
                    continue
                texture_files[texture_relative] = _read_evidenced_bytes(
                    root, texture_root_path, evidence, object_backed=False
                )
        elif export.status in {"skipped", "disabled", "not_attempted"}:
            if export.model_path is not None or export.texture_paths:
                _fail(f"{export.status} FBX export cannot report written paths")
        else:
            _fail(f"unknown FBX export status {export.status!r}")

    model_records: dict[str, list[tuple[str, bytes]]] = {
        field: [] for field in _MODEL_OBJECT_TYPES.values()
    }
    if model_payload is not None:
        for index, record in enumerate(optional_model_fact_records):
            field = f"object_records[model:{index}]"
            identity = _checked_identity(record.identity, bundle_path, f"{field}.identity")
            if identity in selected_identities:
                _fail(f"duplicate Unity object identity in {field}: {identity!r}")
            selected_identities.add(identity)
            root_relative, bundle_relative = _fact_relative_path(
                root, bundle_path, record.path, f"{field}.path", final_paths
            )
            if root_relative in selected_root_paths:
                _fail(f"duplicate or conflicting model3d fact path {root_relative!r}")
            selected_root_paths.add(root_relative)
            payload = _read_evidenced_bytes(root, root_relative, evidence, object_backed=True)
            category = _MODEL_OBJECT_TYPES[record.unity_type]
            model_records[category].append((bundle_relative, payload))

    clips = tuple(
        {"name": name, "path": path}
        for path, name, _payload in sorted(clip_records, key=lambda item: (item[0], item[1]))
    )
    if not clips and model_payload is None:
        return Model3DProducerResult(None, coverage_proven, coverage_diagnostic)

    files: dict[str, bytes] = {}
    for path, _name, payload in clip_records:
        if path in files:
            _fail(f"duplicate AnimationClip output path {path!r}")
        files[path] = payload

    manifest = None
    if model_payload is not None:
        files["fbx/model.fbx"] = model_payload
        for path, payload in texture_files.items():
            if path in files:
                _fail(f"duplicate publication artifact path {path!r}")
            files[path] = payload
        for values in model_records.values():
            for path, payload in values:
                if path in files:
                    _fail(f"duplicate publication artifact path {path!r}")
                files[path] = payload
        try:
            manifest = build_model_bundle_manifest(
                region=region,
                bundle_path=bundle_path,
                textures=texture_files.keys(),
                avatars=(path for path, _ in model_records["avatars"]),
                materials=(path for path, _ in model_records["materials"]),
                prefabs=(path for path, _ in model_records["prefabs"]),
            )
        except Model3DManifestError as exc:
            raise Model3DProducerError(f"cannot build model bundle manifest: {exc}") from exc

    if evidence is not None:
        object_backed = {path for path, _name, _payload in clip_records}
        for values in model_records.values():
            object_backed.update(path for path, _payload in values)
        _record_evidence_outputs(evidence, bundle_path, files, object_backed)

    candidate = BundlePublication(
        bundle_path=bundle_path,
        manifest=manifest,
        files=files,
        include_model=model_payload is not None,
        animation_clips=clips,
    )
    return Model3DProducerResult(candidate, coverage_proven, coverage_diagnostic)


__all__ = [
    "Model3DProducerError",
    "Model3DProducerResult",
    "produce_bundle_publication_candidate",
]
