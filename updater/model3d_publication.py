"""Opt-in, caller-driven publication of model3d bundle artifacts.

This module has no storage integration and is not wired into the updater
pipeline.  It only calls the synchronous uploader supplied by its caller.  The
caller must explicitly authorize each start/recovery, bootstrap a trusted
``Model3DStateStore``, and supply the complete enrolled target identity set.

The uploader contract is deliberately narrow: ``upload(target_digest, key,
payload)`` must write the complete bytes at that exact remote key, be
idempotent, support deterministic overwrite/retry, and bind ``target_digest``
to the fixed destination identity.  A caller must ensure single-writer use of
each remote destination.  The local flock lease only coordinates cooperating
processes on this host; there is no cross-host lock, remote CAS, rollback, or
cross-storage atomicity.  Consequently a failure can leave a partial remote
publication.  Recovery replays only the fixed staged bytes and requires the
same target identities.

The caller must also provide an already-created, durable, owner-only staging
root. Its parent entry and any newly created ancestor entries are caller-owned
and must be durably synced before use; staging and state may live under
different parents. This module fsyncs every file and directory entry it
creates, renames, or removes below that root.

Inventory records used by the index builder have ``models`` (a bool) and
``animationClips`` (a list of ``{name, path}`` records).  The complete trusted
history must use that shape; unknown/missing historical index metadata is
rejected rather than silently omitted.  New inventory records additionally
retain artifact hashes and the index candidate's digest so the state
transaction binds the staging intent.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import re
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, NoReturn, TypeAlias

from updater.model3d_evidence import (
    BINDING_DERIVED,
    ROLE_INDEX,
    ROLE_MANIFEST,
    EvidenceCollector,
    Model3DEvidenceError,
    VerifyingUpload,
)
from updater.model3d_manifest import (
    MODEL_BUNDLE_INDEX_PATH,
    MODEL_BUNDLE_MODEL_PATH,
    Model3DManifestError,
    build_model_bundle_index,
    model_bundle_file_path,
    model_bundle_manifest_path,
    validate_manifest_path,
    validate_model_bundle_manifest,
)
from updater.model3d_state import Model3DStateStore
from updater.security import (
    SecurityError,
    derive_remote_key,
    resolve_secure_path,
    validate_contained_file,
)

PathInput: TypeAlias = str | os.PathLike[str]
UploadCallable: TypeAlias = Callable[[str, str, bytes], None]

STAGING_DIRECTORY_NAME = "active"
PREPARING_DIRECTORY_NAME = "preparing"
GC_DIRECTORY_NAME = "gc"
STAGING_OWNER_FILENAME = ".owner"
_INTENT_FILENAME = "intent.json"
_INTENT_TEMPORARY_FILENAME = "intent.tmp"
STAGING_OWNER_BYTES = b"sekai-model3d-publication-stage-v1\n"
STAGING_SCHEMA_VERSION = 3
MAX_ARTIFACTS = 10_000
MAX_ARTIFACT_BYTES = 512 * 1024 * 1024
MAX_TRANSACTION_BYTES = 2 * 1024 * 1024 * 1024
MAX_INTENT_BYTES = 16 * 1024 * 1024
_SHA256 = frozenset("0123456789abcdef")

__all__ = [
    "BundlePublication",
    "Model3DPublicationError",
    "PublicationResult",
    "publish_model3d_transaction",
    "resume_model3d_transaction",
]


class Model3DPublicationError(ValueError):
    """Raised when publication intent or local staging cannot be trusted."""


@dataclass(frozen=True, slots=True)
class BundlePublication:
    """Bytes and index facts for one bundle being published.

    ``files`` is keyed by bundle-relative paths. If ``manifest`` is present,
    its referenced model files must be present. Each clip has exactly
    ``name`` and ``path``; its path must also exist in ``files`` and is scoped
    below ``bundle_path``. ``manifest=None`` is an animation-only bundle. The
    optional ``include_model`` is only a consistency assertion; model index
    membership is determined by whether a manifest is present.
    """

    bundle_path: str
    manifest: Mapping[str, object] | None
    files: Mapping[str, bytes]
    include_model: bool | None = None
    animation_clips: Sequence[Mapping[str, str]] = ()


@dataclass(frozen=True, slots=True)
class PublicationResult:
    transaction_id: str
    target_digests: tuple[str, ...]
    status: str


@dataclass(frozen=True, slots=True)
class _Artifact:
    role: str
    key: str
    bundle_path: str | None
    payload: bytes
    size: int
    sha256: str
    # Keys of the artifacts a derived artifact was built from; evidence only, never staged.
    inputs: tuple[str, ...] = ()

    def intent_record(self, staged_path: str) -> dict[str, object]:
        return {
            "role": self.role,
            "key": self.key,
            "bundle_path": self.bundle_path,
            "staged_path": staged_path,
            "size": self.size,
            "sha256": self.sha256,
        }


def _fail(message: str) -> NoReturn:
    raise Model3DPublicationError(message)


def _validate_transaction_id(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        _fail("transaction_id must be a non-empty string")
    return value


def _sha256(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _digest(value: object, field: str) -> str:
    if (
        not isinstance(value, str)
        or len(value) != 64
        or any(character not in _SHA256 for character in value)
    ):
        _fail(f"{field} must be a lowercase SHA-256 digest")
    return value


def _canonical_json(value: object, field: str) -> bytes:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise Model3DPublicationError(f"{field} is not serializable JSON: {exc}") from exc


def _path_identity(path: Path) -> str:
    return _sha256(os.fsencode(os.path.abspath(os.fspath(path))))


def _reject_symlink_components(path: Path, *, allow_missing_leaf: bool = False) -> None:
    absolute = Path(os.path.abspath(os.fspath(path)))
    current = Path(absolute.anchor)
    for index, component in enumerate(absolute.parts[1:]):
        current /= component
        try:
            mode = os.lstat(current).st_mode
        except FileNotFoundError:
            if allow_missing_leaf and index == len(absolute.parts[1:]) - 1:
                return
            raise Model3DPublicationError(f"required local path is missing: {current}") from None
        except OSError as exc:
            raise Model3DPublicationError(f"cannot inspect local path {current}: {exc}") from exc
        if stat.S_ISLNK(mode):
            raise Model3DPublicationError(f"symlink path component is not allowed: {current}")
        if index < len(absolute.parts[1:]) - 1 and not stat.S_ISDIR(mode):
            raise Model3DPublicationError(f"path component is not a directory: {current}")


def _check_store_paths(store: Model3DStateStore) -> None:
    parent = Path(os.path.abspath(os.fspath(store.path.parent)))
    _reject_symlink_components(parent)
    if not parent.is_dir():
        _fail(f"model3d state parent must be an existing directory: {parent}")
    for path, missing_ok in (
        (store.path, True),
        (store.lock_path, True),
        (store.publication_lease_path, True),
    ):
        absolute = Path(os.path.abspath(os.fspath(path)))
        _reject_symlink_components(absolute, allow_missing_leaf=missing_ok)
        try:
            mode = os.lstat(absolute).st_mode
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(mode):
            _fail(f"model3d state/lock path must be a regular file: {absolute}")


def _check_private_directory(path: Path) -> None:
    try:
        info = os.lstat(path)
    except OSError as exc:
        raise Model3DPublicationError(f"cannot inspect staging directory {path}: {exc}") from exc
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
        _fail(f"staging path must be a real directory: {path}")
    if info.st_uid != os.geteuid():
        _fail(f"staging directory is not owned by the current user: {path}")
    mode = stat.S_IMODE(info.st_mode)
    if mode & 0o077 or mode & 0o700 != 0o700:
        _fail(f"staging directory permissions are not private/writable: {path}")


def _fsync_directory(path: Path) -> None:
    try:
        descriptor = os.open(path.as_posix(), os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    except OSError as exc:
        raise Model3DPublicationError(
            f"failed to durably flush staging directory {path}: {exc}"
        ) from exc


def _durable_create_file(path: Path, payload: bytes) -> None:
    """Create a new private file and fsync its bytes; parent sync is batched."""

    descriptor: int | None = None
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        view = memoryview(payload)
        while view:
            written = os.write(descriptor, view)
            if written <= 0:
                raise OSError("short write while creating staged file")
            view = view[written:]
        os.fsync(descriptor)
    except OSError as exc:
        raise Model3DPublicationError(
            f"failed to durably create staged file {path}: {exc}"
        ) from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _prepare_staging_root(value: PathInput) -> Path:
    try:
        root = Path(os.path.abspath(os.fspath(value)))
        _reject_symlink_components(root)
        _check_private_directory(root)
        return root
    except (OSError, SecurityError) as exc:
        raise Model3DPublicationError(f"unsafe staging root: {exc}") from exc


def _ensure_authorized(authorized: bool) -> None:
    if authorized is not True:
        _fail("publication requires the explicit authorized=True assertion")


def _checked_targets(target_digests: Sequence[str], state: dict) -> tuple[str, ...]:
    if isinstance(target_digests, (str, bytes)) or not isinstance(target_digests, Sequence):
        _fail("target_digests must be a sequence of enrolled target identity digests")
    targets = tuple(
        _digest(item, f"target_digests[{index}]") for index, item in enumerate(target_digests)
    )
    if len(set(targets)) != len(targets):
        _fail("target_digests contains duplicates")
    targets = tuple(sorted(targets))
    enrolled = tuple(state["target_identities"])
    if not targets or targets != enrolled:
        _fail("caller target identities must exactly match the complete enrolled target set")
    return targets


def _plain_json(value: object, field: str) -> object:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not (-float("inf") < value < float("inf")):
            _fail(f"{field} contains a non-finite number")
        return value
    if isinstance(value, Mapping):
        result: dict[str, object] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                _fail(f"{field} contains a non-string object key")
            result[key] = _plain_json(item, f"{field}.{key}")
        return result
    if isinstance(value, list):
        return [_plain_json(item, f"{field}[{index}]") for index, item in enumerate(value)]
    _fail(f"{field} contains unsupported value type {type(value).__name__}")


def _manifest_file_paths(manifest: Mapping[str, object]) -> set[str]:
    textures = manifest.get("textures")
    if not isinstance(textures, list) or any(not isinstance(path, str) for path in textures):
        _fail("validated manifest textures must be a string list")
    expected = {"fbx/model.fbx", *textures}
    for field in ("avatars", "materials", "prefabs"):
        entries = manifest.get(field)
        if not isinstance(entries, list):
            _fail(f"validated manifest {field} must be a list")
        for entry in entries:
            if not isinstance(entry, Mapping) or not isinstance(entry.get("path"), str):
                _fail(f"validated manifest {field} entry must contain a path")
            expected.add(entry["path"])
    return expected


def _normalize_bundle(
    bundle: BundlePublication, region: str
) -> tuple[dict[str, Any], list[_Artifact]]:
    try:
        bundle_path = validate_manifest_path(bundle.bundle_path)
        manifest: Mapping[str, object] | None = None
        referenced: set[str] = set()
        if bundle.manifest is not None:
            if not isinstance(bundle.manifest, Mapping):
                _fail(f"manifest for {bundle_path!r} must be an object or None")
            manifest = validate_model_bundle_manifest(bundle.manifest)
            if manifest.get("region") != region:
                _fail(f"manifest region for {bundle_path!r} does not match the bootstrapped state")
            if manifest.get("bundlePath") != bundle_path:
                _fail(f"manifest bundlePath does not match {bundle_path!r}")
            referenced.update(_manifest_file_paths(manifest))
        elif bundle.include_model is True:
            _fail(f"include_model cannot be true without a manifest for {bundle_path!r}")
        model_entry = manifest is not None
        if bundle.include_model is not None:
            if type(bundle.include_model) is not bool or bundle.include_model is not model_entry:
                _fail(f"include_model for {bundle_path!r} must agree with manifest presence")
        if not isinstance(bundle.files, Mapping):
            _fail(f"files for {bundle_path!r} must be a mapping of relative paths to bytes")

        files: dict[str, bytes] = {}
        for raw_path, payload in bundle.files.items():
            file_path = validate_manifest_path(raw_path)
            if not isinstance(payload, bytes):
                _fail(f"file payload {bundle_path}/{file_path} must be bytes")
            files[file_path] = payload
        clips: list[dict[str, str]] = []
        if isinstance(bundle.animation_clips, (str, bytes)) or not isinstance(
            bundle.animation_clips, Sequence
        ):
            _fail(f"animation_clips for {bundle_path!r} must be a sequence")
        for index, clip in enumerate(bundle.animation_clips):
            if not isinstance(clip, Mapping) or set(clip) != {"name", "path"}:
                _fail(f"animation_clips[{index}] for {bundle_path!r} must contain name and path")
            name, path = clip["name"], clip["path"]
            if not isinstance(name, str) or not isinstance(path, str):
                _fail(f"animation_clips[{index}] for {bundle_path!r} must contain strings")
            clips.append({"name": name, "path": validate_manifest_path(path)})

        clip_paths = {clip["path"] for clip in clips}
        if referenced & clip_paths:
            _fail(
                f"animation clip paths conflict with manifest files for {bundle_path!r}: "
                f"{sorted(referenced & clip_paths)!r}"
            )
        if not model_entry and not clips:
            _fail(f"animation-only bundle {bundle_path!r} must contain at least one clip")
        expected_files = referenced | clip_paths
        if set(files) != expected_files:
            missing = sorted(expected_files - set(files))
            extra = sorted(set(files) - expected_files)
            _fail(
                f"bundle {bundle_path!r} file set must exactly match its manifest and clips "
                f"(missing={missing!r}, extra={extra!r})"
            )

        artifacts: list[_Artifact] = []
        for relative_path, payload in sorted(files.items()):
            key = model_bundle_file_path(bundle_path, relative_path)
            if key == model_bundle_manifest_path(bundle_path):
                _fail(f"data artifact collides with the independent manifest key: {key!r}")
            artifacts.append(_make_artifact("data", key, bundle_path, payload))
        if manifest is not None:
            plain_manifest = _plain_json(manifest, f"manifest[{bundle_path!r}]")
            manifest_payload = _canonical_json(plain_manifest, f"manifest[{bundle_path!r}]")
            manifest_key = model_bundle_manifest_path(bundle_path)
            manifest_inputs = tuple(
                model_bundle_file_path(bundle_path, relative_path)
                for relative_path in sorted(referenced)
            )
            artifacts.append(
                _make_artifact(
                    "manifest", manifest_key, bundle_path, manifest_payload, manifest_inputs
                )
            )
        inventory_fields: dict[str, object] = {
            "models": model_entry,
            "animationClips": clips,
        }
        return {"bundle_path": bundle_path, **inventory_fields}, artifacts
    except Model3DManifestError as exc:
        raise Model3DPublicationError(f"invalid bundle publication: {exc}") from exc


def _make_artifact(
    role: str,
    key: str,
    bundle_path: str | None,
    payload: bytes,
    inputs: tuple[str, ...] = (),
) -> _Artifact:
    # The storage boundary accepts only exact relative POSIX keys.
    _validate_remote_key(key)
    size = len(payload)
    if size > MAX_ARTIFACT_BYTES:
        _fail(f"artifact {key!r} exceeds the per-file staging limit")
    return _Artifact(role, key, bundle_path, payload, size, _sha256(payload), inputs)


def _validate_remote_key(key: str) -> None:
    try:
        if derive_remote_key(key) != key:
            _fail(f"remote key is not canonical: {key!r}")
    except SecurityError as exc:
        raise Model3DPublicationError(f"unsafe remote key {key!r}: {exc}") from exc


def _normalize_history_record(bundle_path: object, value: object) -> dict[str, Any]:
    try:
        path = validate_manifest_path(bundle_path)
    except Model3DManifestError as exc:
        raise Model3DPublicationError(f"unsafe historical bundle path: {exc}") from exc
    if not isinstance(value, Mapping):
        _fail(f"historical inventory record for {path!r} must be an object")
    if type(value.get("models")) is not bool:
        _fail(f"historical inventory record for {path!r} lacks a models boolean")
    clips = value.get("animationClips")
    if not isinstance(clips, list):
        _fail(f"historical inventory record for {path!r} lacks animationClips")
    normalized: list[dict[str, str]] = []
    for index, clip in enumerate(clips):
        if not isinstance(clip, Mapping) or set(clip) != {"name", "path"}:
            _fail(f"historical animationClips[{index}] for {path!r} is invalid")
        name, relative_path = clip["name"], clip["path"]
        if not isinstance(name, str) or not isinstance(relative_path, str):
            _fail(f"historical animationClips[{index}] for {path!r} is invalid")
        normalized.append({"name": name, "path": relative_path})
    return {"models": value["models"], "animationClips": normalized}


def _reject_bundle_namespace_overlaps(
    historical_paths: Sequence[str], candidate_paths: Sequence[str]
) -> None:
    """Reject nested bundle roots whose remote key namespaces can overlap.

    The trusted inventory contract does not promise a complete list of remote
    object keys. Exact bundle replacement is allowed, but an ancestor/descendant
    relationship is not: a child bundle's ordinary ``manifest.json`` can be a
    parent's real ``fbx/manifest.json`` key.
    """

    def nested(left: str, right: str) -> bool:
        left_folded = left.casefold()
        right_folded = right.casefold()
        return left_folded.startswith(f"{right_folded}/") or right_folded.startswith(
            f"{left_folded}/"
        )

    for index, left in enumerate(candidate_paths):
        for right in candidate_paths[index + 1 :]:
            if nested(left, right):
                _fail(f"transaction bundle namespaces overlap: {left!r} and {right!r}")
        for previous in historical_paths:
            if nested(left, previous):
                _fail(
                    f"bundle namespace {left!r} overlaps historical bundle {previous!r}; "
                    "historical remote resource keys are not complete"
                )


def _validate_index_resource_keys(
    inventory: Mapping[str, object], candidate: Mapping[str, object]
) -> None:
    """Reject resource-key collisions with the reserved index and between bundles."""

    def nested_namespace(left: str, right: str) -> bool:
        left_folded = left.casefold()
        right_folded = right.casefold()
        return left_folded.startswith(f"{right_folded}/") or right_folded.startswith(
            f"{left_folded}/"
        )

    history: list[tuple[str, list[tuple[str, str]], bool]] = []
    all_claims: list[tuple[str, str, str]] = []

    def collect(
        bundle_path_value: object,
        value: object,
        *,
        is_candidate: bool,
    ) -> tuple[str, list[tuple[str, str]], bool]:
        record = _normalize_history_record(bundle_path_value, value)
        if not isinstance(value, Mapping):
            _fail(f"model3d inventory record for {bundle_path_value!r} must be an object")
        bundle_path = validate_manifest_path(bundle_path_value)
        claims: list[tuple[str, str]] = []
        try:
            model_key = model_bundle_file_path(bundle_path, MODEL_BUNDLE_MODEL_PATH)
            manifest_key = model_bundle_manifest_path(bundle_path)
            if record["models"]:
                claims.extend(((model_key, "model"), (manifest_key, "manifest")))
            clip_keys: set[str] = set()
            for clip in record["animationClips"]:
                clip_path = validate_manifest_path(clip["path"])
                clip_key = model_bundle_file_path(bundle_path, clip_path)
                clip_keys.add(clip_key.casefold())
                claims.append((clip_key, "clip"))
        except Model3DManifestError as exc:
            raise Model3DPublicationError(
                f"invalid resource path in model3d inventory for {bundle_path!r}: {exc}"
            ) from exc

        if record["models"] and (
            model_key.casefold() in clip_keys or manifest_key.casefold() in clip_keys
        ):
            _fail(f"model or manifest resource conflicts with a clip for {bundle_path!r}")

        artifacts_complete = "artifacts" in value
        if is_candidate and not artifacts_complete:
            _fail(f"candidate bundle {bundle_path!r} lacks its exact artifact inventory")
        if artifacts_complete:
            artifact_records = value.get("artifacts")
            if not isinstance(artifact_records, list):
                _fail(f"artifact inventory for {bundle_path!r} must be a list")
            artifact_keys: dict[str, str] = {}
            data_keys: set[str] = set()
            manifest_count = 0
            for index, artifact in enumerate(artifact_records):
                if not isinstance(artifact, Mapping) or set(artifact) != {
                    "role",
                    "key",
                    "size",
                    "sha256",
                }:
                    _fail(f"artifact inventory entry {index} for {bundle_path!r} is invalid")
                role, key, size = artifact["role"], artifact["key"], artifact["size"]
                if (
                    not isinstance(role, str)
                    or role not in {"data", "manifest"}
                    or not isinstance(key, str)
                ):
                    _fail(f"artifact inventory entry {index} for {bundle_path!r} is invalid")
                if type(size) is not int or not 0 <= size <= MAX_ARTIFACT_BYTES:
                    _fail(f"artifact inventory entry {index} for {bundle_path!r} has invalid size")
                _digest(artifact["sha256"], f"artifact inventory[{bundle_path!r}].sha256")
                _validate_remote_key(key)
                folded_key = key.casefold()
                if folded_key in artifact_keys:
                    _fail(f"artifact inventory has colliding keys for {bundle_path!r}: {key!r}")
                artifact_keys[folded_key] = role
                if role == "manifest":
                    manifest_count += 1
                    if key != manifest_key:
                        _fail(f"manifest artifact key does not match bundle {bundle_path!r}")
                else:
                    try:
                        validate_manifest_path(key)
                    except Model3DManifestError as exc:
                        raise Model3DPublicationError(
                            f"unsafe artifact key {key!r} in {bundle_path!r}"
                        ) from exc
                    if not key.startswith(f"{bundle_path}/") or key == manifest_key:
                        _fail(f"data artifact key does not belong to bundle {bundle_path!r}")
                    data_keys.add(folded_key)
                claims.append((key, f"artifact-{role}"))
            if manifest_count > 1:
                _fail(f"artifact inventory has multiple manifests for {bundle_path!r}")
            if record["models"] and (
                model_key.casefold() not in data_keys
                or manifest_key.casefold() not in artifact_keys
            ):
                _fail(f"model artifact inventory is incomplete for {bundle_path!r}")
            if not clip_keys.issubset(data_keys):
                _fail(f"clip artifact inventory is incomplete for {bundle_path!r}")

        return bundle_path, claims, artifacts_complete

    for bundle_path, value in inventory.items():
        path, claims, complete = collect(bundle_path, value, is_candidate=False)
        history.append((path, claims, complete))
        all_claims.extend((path, key, role) for key, role in claims)

    for bundle_path, value in candidate.items():
        path, claims, _complete = collect(bundle_path, value, is_candidate=True)
        all_claims.extend((path, key, role) for key, role in claims)

    reserved_key = MODEL_BUNDLE_INDEX_PATH.casefold()
    for bundle_path, key, role in all_claims:
        if key.casefold() == reserved_key:
            _fail(
                f"{role} resource for bundle {bundle_path!r} collides with the reserved index key"
            )

    # Legacy inventory without an artifact list cannot prove that the fixed
    # index key is not already occupied by an unindexed bundle resource.
    for bundle_path, _claims, artifacts_complete in history:
        if not artifacts_complete and nested_namespace(bundle_path, MODEL_BUNDLE_INDEX_PATH):
            _fail(f"historical bundle {bundle_path!r} may contain the reserved model3d index key")

    for index, (left, _left_claims, left_complete) in enumerate(history):
        for right, _right_claims, right_complete in history[index + 1 :]:
            if nested_namespace(left, right) and not (left_complete and right_complete):
                _fail(
                    f"historical bundle namespaces overlap without complete artifact inventories: "
                    f"{left!r} and {right!r}"
                )

    owners_by_key: dict[str, set[str]] = {}
    for bundle_path, key, _role in all_claims:
        owners = owners_by_key.setdefault(key.casefold(), set())
        owners.add(bundle_path.casefold())
        if len(owners) > 1:
            _fail(f"resource key {key!r} is claimed across model3d bundles")


def _build_index(
    inventory: Mapping[str, object], candidate: Mapping[str, object], region: str, generated_at: str
) -> bytes:
    _reject_bundle_namespace_overlaps(list(inventory), list(candidate))
    _validate_index_resource_keys(inventory, candidate)
    merged = dict(inventory)
    merged.update(candidate)
    model_paths: list[str] = []
    animation_clips: list[dict[str, str]] = []
    casefolded: set[str] = set()
    for bundle_path in sorted(merged):
        path = validate_manifest_path(bundle_path)
        folded = path.casefold()
        if folded in casefolded:
            _fail(f"historical inventory contains case-colliding bundle paths: {path!r}")
        casefolded.add(folded)
        record = _normalize_history_record(path, merged[bundle_path])
        if record["models"]:
            model_paths.append(path)
        for clip in record["animationClips"]:
            animation_clips.append({"bundlePath": path, "name": clip["name"], "path": clip["path"]})
    try:
        index = build_model_bundle_index(
            region=region,
            generated_at=generated_at,
            model_bundle_paths=model_paths,
            animation_clips=animation_clips,
        )
    except Model3DManifestError as exc:
        raise Model3DPublicationError(
            f"cannot build complete model3d index candidate: {exc}"
        ) from exc
    return _canonical_json(index, "model3d index candidate")


def _artifact_descriptor(artifact: _Artifact) -> dict[str, Any]:
    return {
        "role": artifact.role,
        "key": artifact.key,
        "size": artifact.size,
        "sha256": artifact.sha256,
    }


def _assemble_candidate(
    bundle_records: Sequence[dict[str, Any]],
    artifacts: Sequence[_Artifact],
    index_payload: bytes,
    generated_at: str,
) -> dict[str, Any]:
    by_bundle: dict[str, list[dict[str, Any]]] = {}
    for artifact in artifacts:
        if artifact.bundle_path is None:
            continue
        by_bundle.setdefault(artifact.bundle_path, []).append(_artifact_descriptor(artifact))
    index_artifact = {
        "key": MODEL_BUNDLE_INDEX_PATH,
        "size": len(index_payload),
        "sha256": _sha256(index_payload),
        "generatedAt": generated_at,
    }
    candidate: dict[str, Any] = {}
    for record in bundle_records:
        bundle_path = record["bundle_path"]
        candidate[bundle_path] = {
            "models": record["models"],
            "animationClips": record["animationClips"],
            "artifacts": sorted(
                by_bundle[bundle_path], key=lambda item: (item["role"], item["key"])
            ),
            "indexArtifact": dict(index_artifact),
        }
    return candidate


def _ordered_artifacts(artifacts: Sequence[_Artifact], index_payload: bytes) -> list[_Artifact]:
    data = sorted((item for item in artifacts if item.role == "data"), key=lambda item: item.key)
    manifests = sorted(
        (item for item in artifacts if item.role == "manifest"), key=lambda item: item.key
    )
    index = _make_artifact("index", MODEL_BUNDLE_INDEX_PATH, None, index_payload)
    ordered = [*data, *manifests, index]
    if len(ordered) > MAX_ARTIFACTS:
        _fail("transaction exceeds the maximum artifact count")
    total = sum(item.size for item in ordered)
    if total > MAX_TRANSACTION_BYTES:
        _fail("transaction exceeds the total staging size limit")
    keys = [item.key for item in ordered]
    folded = [key.casefold() for key in keys]
    if len(set(folded)) != len(folded):
        _fail("transaction contains colliding remote keys")
    return ordered


def _create_stage(
    root: Path,
    *,
    store: Model3DStateStore,
    transaction_id: str,
    region: str,
    history_inventory: Mapping[str, object],
    targets: tuple[str, ...],
    candidate: dict[str, Any],
    artifacts: Sequence[_Artifact],
) -> dict[str, Any]:
    active = root / STAGING_DIRECTORY_NAME
    preparing = root / PREPARING_DIRECTORY_NAME
    if os.path.lexists(active) or os.path.lexists(preparing):
        _fail("an existing transaction stage must be recovered before creating another")
    try:
        os.mkdir(preparing, 0o700)
    except FileExistsError:
        _fail(f"an existing transaction preparation must be recovered first: {preparing}")
    _fsync_directory(root)
    _check_private_directory(preparing)
    _durable_create_file(preparing / STAGING_OWNER_FILENAME, STAGING_OWNER_BYTES)
    _fsync_directory(preparing)
    payload_directory = preparing / "payloads"
    os.mkdir(payload_directory, 0o700)
    _fsync_directory(preparing)
    _check_private_directory(payload_directory)

    staged_artifacts: list[dict[str, object]] = []
    for index, artifact in enumerate(artifacts):
        staged_path = f"payloads/{index:06d}.bin"
        _durable_create_file(payload_directory / f"{index:06d}.bin", artifact.payload)
        staged_artifacts.append(artifact.intent_record(staged_path))
    _fsync_directory(payload_directory)

    intent: dict[str, Any] = {
        "schema_version": STAGING_SCHEMA_VERSION,
        "transaction_id": transaction_id,
        "region": region,
        "state_identity": _path_identity(store.path),
        # Bind to the final fixed path, not the temporary preparing name.
        "staging_identity": _path_identity(active),
        "history_sha256": _sha256(_canonical_json(history_inventory, "historical inventory")),
        "target_digests": list(targets),
        "candidate": candidate,
        "artifacts": staged_artifacts,
    }
    intent_bytes = _canonical_json(intent, "transaction intent")
    if len(intent_bytes) > MAX_INTENT_BYTES:
        _fail("transaction intent exceeds the staging metadata limit")
    intent_temporary = preparing / _INTENT_TEMPORARY_FILENAME
    _durable_create_file(intent_temporary, intent_bytes)
    os.replace(intent_temporary, preparing / _INTENT_FILENAME)
    _fsync_directory(preparing)
    os.replace(preparing, active)
    _fsync_directory(root)
    return intent


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON object key {key!r}")
        result[key] = value
    return result


def _private_regular_file(
    root: Path,
    relative: str,
    *,
    max_bytes: int = MAX_TRANSACTION_BYTES,
) -> bytes:
    try:
        contained = validate_contained_file(root, relative)
        info = os.lstat(contained)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
            _fail(f"staged file is not private or is not owned by the current user: {relative}")
        if info.st_size > max_bytes:
            _fail(f"staged file exceeds its size limit: {relative}")
        with contained.open("rb") as stream:
            return stream.read(max_bytes + 1)
    except (OSError, ValueError) as exc:
        if isinstance(exc, Model3DPublicationError):
            raise
        raise Model3DPublicationError(
            f"cannot safely read staged file {relative!r}: {exc}"
        ) from exc


def _inspect_managed_stage_directory(
    path: Path,
    *,
    allow_partial_owner: bool = False,
    garbage_collection: bool = False,
) -> tuple[set[str], bool]:
    """Validate a reserved staging tree without following or deleting unknown files."""

    _check_private_directory(path)
    try:
        names = {entry.name for entry in os.scandir(path)}
    except OSError as exc:
        raise Model3DPublicationError(
            f"cannot inspect managed staging directory {path}: {exc}"
        ) from exc
    allowed = {STAGING_OWNER_FILENAME, "payloads", _INTENT_FILENAME}
    if not garbage_collection:
        allowed.add(_INTENT_TEMPORARY_FILENAME)
    if names - allowed:
        _fail(f"managed staging directory has unowned entries: {sorted(names - allowed)!r}")
    if not names:
        return names, False

    owner_valid = False
    if STAGING_OWNER_FILENAME in names:
        owner = _private_regular_file(
            path,
            STAGING_OWNER_FILENAME,
            max_bytes=len(STAGING_OWNER_BYTES),
        )
        if owner == STAGING_OWNER_BYTES:
            owner_valid = True
        elif not (
            allow_partial_owner
            and names == {STAGING_OWNER_FILENAME}
            and STAGING_OWNER_BYTES.startswith(owner)
        ):
            _fail(f"managed staging directory has an invalid ownership marker: {path}")
    elif names:
        _fail(f"managed staging directory lacks its ownership marker: {path}")

    if "payloads" in names:
        payload_directory = path / "payloads"
        _check_private_directory(payload_directory)
        try:
            payload_names = {entry.name for entry in os.scandir(payload_directory)}
        except OSError as exc:
            raise Model3DPublicationError(
                f"cannot inspect managed payload directory {payload_directory}: {exc}"
            ) from exc
        for name in payload_names:
            match = re.fullmatch(r"(\d{6})\.bin", name, re.ASCII)
            if match is None or int(match.group(1)) >= MAX_ARTIFACTS:
                _fail(f"managed payload directory has an unowned entry: {name!r}")
            file_path = payload_directory / name
            info = os.lstat(file_path)
            if (
                not stat.S_ISREG(info.st_mode)
                or stat.S_ISLNK(info.st_mode)
                or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) & 0o077
                or info.st_size > MAX_ARTIFACT_BYTES
            ):
                _fail(f"managed staged payload is unsafe: {file_path}")

    intent_names = (
        (_INTENT_FILENAME,)
        if garbage_collection
        else (_INTENT_FILENAME, _INTENT_TEMPORARY_FILENAME)
    )
    for name in intent_names:
        if name not in names:
            continue
        info = os.lstat(path / name)
        if (
            not stat.S_ISREG(info.st_mode)
            or stat.S_ISLNK(info.st_mode)
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) & 0o077
            or info.st_size > MAX_INTENT_BYTES
        ):
            _fail(f"managed staging intent file is unsafe: {path / name}")
    return names, owner_valid


def _validate_gc_payload_inventory(
    path: Path,
    store: Model3DStateStore,
    names: set[str],
) -> set[str]:
    """Bind recoverable GC contents to the durable completed transaction."""

    if names == {STAGING_OWNER_FILENAME}:
        # The previous GC pass can only leave the ownership marker after it has
        # removed the payload directory and intent, in that order.
        return set()
    if names not in (
        {STAGING_OWNER_FILENAME, _INTENT_FILENAME},
        {STAGING_OWNER_FILENAME, "payloads", _INTENT_FILENAME},
    ):
        _fail("garbage-collection stage has an impossible partial-cleanup shape")

    raw = _private_regular_file(path, _INTENT_FILENAME, max_bytes=MAX_INTENT_BYTES)
    try:
        intent = json.loads(raw.decode("utf-8"), object_pairs_hook=_reject_duplicate_keys)
    except (ValueError, TypeError) as exc:
        raise Model3DPublicationError(f"garbage-collection intent is corrupt: {exc}") from exc
    if not isinstance(intent, dict) or set(intent) != {
        "schema_version",
        "transaction_id",
        "region",
        "state_identity",
        "staging_identity",
        "history_sha256",
        "target_digests",
        "candidate",
        "artifacts",
    }:
        _fail("garbage-collection intent has missing or unknown fields")
    if _canonical_json(intent, "garbage-collection intent") != raw:
        _fail("garbage-collection intent is not canonical JSON")
    if (
        type(intent["schema_version"]) is not int
        or intent["schema_version"] != STAGING_SCHEMA_VERSION
    ):
        _fail("garbage-collection intent uses an unsupported schema")
    transaction_id = _validate_transaction_id(intent["transaction_id"])
    snapshot = store.load()
    transaction = snapshot["transactions"].get(transaction_id)
    if transaction is None or transaction["status"] != "completed":
        _fail("garbage-collection intent has no durable completed transaction")
    progress = transaction["target_progress"]
    if (
        not isinstance(progress, Mapping)
        or not progress
        or any(status != "succeeded" for status in progress.values())
    ):
        _fail("garbage-collection transaction does not have all targets completed")
    targets = sorted(progress)
    if (
        intent["region"] != snapshot["region"]
        or intent["state_identity"] != _path_identity(store.path)
        or intent["staging_identity"] != _path_identity(path.parent / STAGING_DIRECTORY_NAME)
        or intent["target_digests"] != targets
        or intent["candidate"] != transaction["candidate"]
    ):
        _fail("garbage-collection intent does not match trusted completed state")
    _digest(intent["history_sha256"], "garbage-collection history_sha256")

    expected = _expected_intent_artifacts(transaction["candidate"])
    if intent["artifacts"] != expected:
        _fail("garbage-collection artifacts do not match the durable candidate")
    expected_by_name = {
        Path(item["staged_path"]).name: item
        for item in expected
        if isinstance(item.get("staged_path"), str)
    }
    if len(expected_by_name) != len(expected):
        _fail("garbage-collection candidate has invalid staged payload names")

    payload_directory = path / "payloads"
    payload_names = (
        {entry.name for entry in os.scandir(payload_directory)} if "payloads" in names else set()
    )
    if payload_names - expected_by_name.keys():
        _fail("garbage-collection payloads exceed the durable artifact inventory")
    for name in sorted(payload_names):
        item = expected_by_name[name]
        payload = _private_regular_file(
            path,
            f"payloads/{name}",
            max_bytes=MAX_ARTIFACT_BYTES,
        )
        if len(payload) != item["size"] or _sha256(payload) != item["sha256"]:
            _fail(f"garbage-collection payload does not match durable inventory: {name}")
    return payload_names


def _remove_managed_stage_directory(
    path: Path,
    root: Path,
    *,
    allow_partial_owner: bool = False,
    gc_store: Model3DStateStore | None = None,
) -> None:
    """Remove only the coordinator's recognized files under a reserved child."""

    names, owner_valid = _inspect_managed_stage_directory(
        path,
        allow_partial_owner=allow_partial_owner,
        garbage_collection=gc_store is not None,
    )
    if not names:
        path.rmdir()
        _fsync_directory(root)
        return

    payload_directory = path / "payloads"
    payload_names: set[str] = set()
    if "payloads" in names:
        payload_names = {entry.name for entry in os.scandir(payload_directory)}
    if gc_store is not None:
        payload_names = _validate_gc_payload_inventory(path, gc_store, names)

    # Recheck both levels after all contents have been validated and before
    # deleting anything, so newly introduced user files are preserved.
    if {entry.name for entry in os.scandir(path)} != names:
        _fail("managed staging directory changed during cleanup validation")
    if (
        "payloads" in names
        and {entry.name for entry in os.scandir(payload_directory)} != payload_names
    ):
        _fail("managed payload directory changed during cleanup validation")

    if "payloads" in names:
        for name in sorted(payload_names):
            (payload_directory / name).unlink()
        _fsync_directory(payload_directory)
        payload_directory.rmdir()
        _fsync_directory(path)

    for name in (_INTENT_TEMPORARY_FILENAME, _INTENT_FILENAME):
        if name in names:
            (path / name).unlink()
            _fsync_directory(path)
    if STAGING_OWNER_FILENAME in names:
        if not owner_valid and not allow_partial_owner:
            _fail("refusing to remove an unrecognized staging ownership marker")
        (path / STAGING_OWNER_FILENAME).unlink()
        _fsync_directory(path)
    path.rmdir()
    _fsync_directory(root)


def _discard_incomplete_preparing(root: Path) -> None:
    preparing = root / PREPARING_DIRECTORY_NAME
    if not os.path.lexists(preparing):
        return
    names, _owner_valid = _inspect_managed_stage_directory(preparing, allow_partial_owner=True)
    if _INTENT_FILENAME in names:
        _fail("a complete preparation must be recovered, not discarded")
    _remove_managed_stage_directory(preparing, root, allow_partial_owner=True)


def _collect_stale_gc(root: Path, store: Model3DStateStore) -> None:
    garbage = root / GC_DIRECTORY_NAME
    if os.path.lexists(garbage):
        _remove_managed_stage_directory(garbage, root, gc_store=store)


def _expected_intent_artifacts(candidate: Mapping[str, Any]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    index_metadata: dict[str, Any] | None = None
    for bundle_path in sorted(candidate):
        record = candidate[bundle_path]
        if not isinstance(record, Mapping) or set(record) != {
            "models",
            "animationClips",
            "artifacts",
            "indexArtifact",
        }:
            _fail(f"transaction candidate record for {bundle_path!r} is malformed")
        history_record = _normalize_history_record(bundle_path, record)
        artifact_records = record["artifacts"]
        if not isinstance(artifact_records, list):
            _fail(f"candidate artifacts for {bundle_path!r} must be a list")
        seen_roles: set[str] = set()
        data_keys: set[str] = set()
        for artifact in artifact_records:
            if not isinstance(artifact, Mapping) or set(artifact) != {
                "role",
                "key",
                "size",
                "sha256",
            }:
                _fail(f"candidate artifact for {bundle_path!r} is malformed")
            role, key, size = artifact["role"], artifact["key"], artifact["size"]
            if role not in {"data", "manifest"} or not isinstance(key, str):
                _fail(f"candidate artifact for {bundle_path!r} has invalid role/key")
            if type(size) is not int or size < 0 or size > MAX_ARTIFACT_BYTES:
                _fail(f"candidate artifact {key!r} has invalid size")
            digest = _digest(artifact["sha256"], f"candidate artifact {key!r}.sha256")
            if role == "manifest" and key != model_bundle_manifest_path(bundle_path):
                _fail(f"candidate manifest key does not match bundle {bundle_path!r}")
            if role == "data":
                try:
                    validate_manifest_path(key)
                except Model3DManifestError as exc:
                    raise Model3DPublicationError(f"unsafe candidate data key {key!r}") from exc
                prefix = f"{bundle_path}/"
                if not key.startswith(prefix) or key == model_bundle_manifest_path(bundle_path):
                    _fail(f"candidate data key does not belong to bundle {bundle_path!r}")
                data_keys.add(key)
            _validate_remote_key(key)
            if role in seen_roles and role == "manifest":
                _fail(f"candidate for {bundle_path!r} has multiple manifests")
            seen_roles.add(role)
            entries.append(
                {
                    "role": role,
                    "key": key,
                    "bundle_path": bundle_path,
                    "size": size,
                    "sha256": digest,
                }
            )
        if "data" not in seen_roles:
            _fail(f"candidate for {bundle_path!r} is missing data artifacts")
        if history_record["models"] != ("manifest" in seen_roles):
            _fail(f"candidate model entry and manifest presence disagree for {bundle_path!r}")
        if not history_record["models"] and not history_record["animationClips"]:
            _fail(f"animation-only candidate {bundle_path!r} has no clips")
        for clip in history_record["animationClips"]:
            clip_key = model_bundle_file_path(bundle_path, clip["path"])
            if clip_key not in data_keys:
                _fail(f"candidate clip {clip['path']!r} has no matching data artifact")

        current_index = record["indexArtifact"]
        if not isinstance(current_index, Mapping) or set(current_index) != {
            "key",
            "size",
            "sha256",
            "generatedAt",
        }:
            _fail(f"candidate index metadata for {bundle_path!r} is malformed")
        if current_index["key"] != MODEL_BUNDLE_INDEX_PATH:
            _fail("candidate index metadata has an unexpected remote key")
        _validate_remote_key(current_index["key"])
        if (
            type(current_index["size"]) is not int
            or not 0 <= current_index["size"] <= MAX_ARTIFACT_BYTES
        ):
            _fail("candidate index metadata has an invalid size")
        _digest(current_index["sha256"], "candidate index sha256")
        if not isinstance(current_index["generatedAt"], str):
            _fail("candidate index generatedAt must be a string")
        normalized_index = dict(current_index)
        if index_metadata is None:
            index_metadata = normalized_index
        elif normalized_index != index_metadata:
            _fail("candidate bundles disagree about the fixed index artifact")

    if not candidate or index_metadata is None:
        _fail("publication candidate must contain at least one bundle")
    data = sorted(
        (item for item in entries if item["role"] == "data"), key=lambda item: item["key"]
    )
    manifests = sorted(
        (item for item in entries if item["role"] == "manifest"), key=lambda item: item["key"]
    )
    entries = [*data, *manifests]
    index_record: dict[str, Any] = {
        "role": "index",
        "key": MODEL_BUNDLE_INDEX_PATH,
        "bundle_path": None,
        "size": index_metadata["size"],
        "sha256": index_metadata["sha256"],
    }
    entries.append(index_record)
    if len(entries) > MAX_ARTIFACTS:
        _fail("candidate exceeds the maximum artifact count")
    if sum(item["size"] for item in entries) > MAX_TRANSACTION_BYTES:
        _fail("candidate exceeds the total staging size limit")
    keys = [item["key"] for item in entries]
    if len({key.casefold() for key in keys}) != len(keys):
        _fail("candidate contains colliding remote keys")
    for index, item in enumerate(entries):
        item["staged_path"] = f"payloads/{index:06d}.bin"
    return entries


def _validate_candidate_payload_relationships(
    candidate: Mapping[str, Any],
    artifacts: Sequence[Mapping[str, Any]],
    payloads: Sequence[bytes],
    region: str,
) -> None:
    """Tie every indexed clip/model claim to the exact staged data files."""

    by_bundle: dict[str, dict[str, bytes]] = {}
    manifests: dict[str, bytes] = {}
    for artifact, payload in zip(artifacts, payloads, strict=True):
        bundle_path = artifact["bundle_path"]
        if bundle_path is None:
            continue
        if artifact["role"] == "manifest":
            manifests[bundle_path] = payload
        elif artifact["role"] == "data":
            by_bundle.setdefault(bundle_path, {})[artifact["key"]] = payload

    for bundle_path, raw_record in candidate.items():
        record = _normalize_history_record(bundle_path, raw_record)
        data = by_bundle.get(bundle_path, {})
        prefix = f"{bundle_path}/"
        relative_files = {key[len(prefix) :] for key in data if key.startswith(prefix)}
        if len(relative_files) != len(data):
            _fail(f"candidate data artifact escaped bundle ownership: {bundle_path!r}")
        clip_paths = {clip["path"] for clip in record["animationClips"]}
        for clip_path in clip_paths:
            if model_bundle_file_path(bundle_path, clip_path) not in data:
                _fail(f"candidate clip {clip_path!r} has no matching staged data artifact")

        if record["models"]:
            manifest_payload = manifests.get(bundle_path)
            if manifest_payload is None:
                _fail(f"model candidate {bundle_path!r} has no independent manifest")
            try:
                manifest = json.loads(
                    manifest_payload.decode("utf-8"), object_pairs_hook=_reject_duplicate_keys
                )
                validated = validate_model_bundle_manifest(manifest)
            except (ValueError, TypeError) as exc:
                raise Model3DPublicationError(
                    f"staged manifest for {bundle_path!r} is invalid: {exc}"
                ) from exc
            if validated.get("bundlePath") != bundle_path or validated.get("region") != region:
                _fail(f"staged manifest identity does not match {bundle_path!r}")
            canonical_manifest = _canonical_json(
                _plain_json(validated, f"staged manifest[{bundle_path!r}]"),
                f"staged manifest[{bundle_path!r}]",
            )
            if canonical_manifest != manifest_payload:
                _fail(f"staged manifest for {bundle_path!r} is not canonical JSON")
            expected_model_files = _manifest_file_paths(validated)
            if expected_model_files & clip_paths:
                _fail(f"candidate clips conflict with model manifest files for {bundle_path!r}")
            expected_files = expected_model_files | clip_paths
        else:
            if bundle_path in manifests:
                _fail(f"animation-only bundle {bundle_path!r} unexpectedly has a manifest")
            if not record["animationClips"]:
                _fail(f"animation-only candidate {bundle_path!r} has no clips")
            expected_files = clip_paths
        if relative_files != expected_files:
            _fail(
                f"staged data files for {bundle_path!r} do not exactly match its manifest/clips "
                f"(expected={sorted(expected_files)!r}, actual={sorted(relative_files)!r})"
            )


def _load_stage(
    root: Path,
    *,
    store: Model3DStateStore,
    transaction_id: str,
    state_snapshot: dict[str, Any],
    targets: tuple[str, ...],
    allow_orphan: bool = False,
    stage_name: str = STAGING_DIRECTORY_NAME,
) -> tuple[dict[str, Any], list[dict[str, Any]], Path]:
    stage_directory = root / stage_name
    active_identity_path = root / STAGING_DIRECTORY_NAME
    _check_private_directory(root)
    _check_private_directory(stage_directory)
    _reject_symlink_components(stage_directory)
    try:
        active_names = {entry.name for entry in os.scandir(stage_directory)}
    except OSError as exc:
        raise Model3DPublicationError(
            f"cannot inspect transaction staging directory: {exc}"
        ) from exc
    if active_names != {STAGING_OWNER_FILENAME, _INTENT_FILENAME, "payloads"}:
        _fail("transaction staging directory has missing or unexpected entries")
    owner_payload = _private_regular_file(
        stage_directory,
        STAGING_OWNER_FILENAME,
        max_bytes=len(STAGING_OWNER_BYTES),
    )
    if owner_payload != STAGING_OWNER_BYTES:
        _fail("transaction staging ownership marker is invalid")
    payload_directory = stage_directory / "payloads"
    _check_private_directory(payload_directory)

    raw = _private_regular_file(
        stage_directory,
        _INTENT_FILENAME,
        max_bytes=MAX_INTENT_BYTES,
    )
    if len(raw) > MAX_INTENT_BYTES:
        _fail("transaction intent exceeds the staging metadata limit")
    try:
        intent = json.loads(raw.decode("utf-8"), object_pairs_hook=_reject_duplicate_keys)
    except (ValueError, TypeError) as exc:
        raise Model3DPublicationError(f"transaction intent is corrupt: {exc}") from exc
    if not isinstance(intent, dict) or set(intent) != {
        "schema_version",
        "transaction_id",
        "region",
        "state_identity",
        "staging_identity",
        "history_sha256",
        "target_digests",
        "candidate",
        "artifacts",
    }:
        _fail("transaction intent has missing or unknown fields")
    if (
        type(intent["schema_version"]) is not int
        or intent["schema_version"] != STAGING_SCHEMA_VERSION
    ):
        _fail("unsupported transaction staging schema")
    if intent["transaction_id"] != transaction_id:
        _fail("staged transaction id does not match the requested transaction")
    if intent["region"] != state_snapshot["region"]:
        _fail("staged region does not match the bootstrapped state")
    if intent["state_identity"] != _path_identity(store.path):
        _fail("staged transaction belongs to a different state file")
    if intent["staging_identity"] != _path_identity(active_identity_path):
        _fail("staged transaction belongs to a different staging location")
    _digest(intent["history_sha256"], "staged history_sha256")
    if intent["target_digests"] != list(targets):
        _fail("staged target identities drifted")

    transaction = state_snapshot["transactions"].get(transaction_id)
    orphan = transaction is None
    if orphan:
        if not allow_orphan:
            _fail("staged transaction is absent from durable model3d state")
        if any(item["status"] == "pending" for item in state_snapshot["transactions"].values()):
            _fail("cannot recover an orphan stage while another transaction is pending")
        if not isinstance(intent["candidate"], dict):
            _fail("orphan stage candidate must be an object")
        transaction = {
            "candidate": intent["candidate"],
            "target_progress": dict.fromkeys(targets, "pending"),
            "status": "pending",
        }
    elif transaction["candidate"] != intent["candidate"]:
        _fail("staging intent does not match the durable transaction candidate")
    if sorted(transaction["target_progress"]) != list(targets):
        _fail("durable transaction target identities drifted")
    if transaction["status"] != "completed":
        history_digest = _sha256(
            _canonical_json(state_snapshot["inventory"], "historical inventory")
        )
        if intent["history_sha256"] != history_digest:
            _fail("trusted historical inventory drifted since staging")

    expected = _expected_intent_artifacts(transaction["candidate"])
    if intent["artifacts"] != expected:
        _fail("staging artifact intent does not match the durable candidate")
    try:
        payload_names = {entry.name for entry in os.scandir(payload_directory)}
    except OSError as exc:
        raise Model3DPublicationError(f"cannot inspect staged payloads: {exc}") from exc
    expected_names = {Path(item["staged_path"]).name for item in expected}
    if payload_names != expected_names:
        _fail("staging payload directory has missing or unexpected files")

    total = 0
    payloads: list[bytes] = []
    for item in expected:
        relative = item["staged_path"]
        try:
            resolve_secure_path(stage_directory, relative)
        except (OSError, SecurityError) as exc:
            raise Model3DPublicationError(
                f"cannot safely resolve staged artifact {relative!r}: {exc}"
            ) from exc
        payload = _private_regular_file(stage_directory, relative, max_bytes=MAX_ARTIFACT_BYTES)
        if len(payload) > MAX_ARTIFACT_BYTES or len(payload) != item["size"]:
            _fail(f"staged artifact size mismatch for {item['key']!r}")
        if _sha256(payload) != item["sha256"]:
            _fail(f"staged artifact SHA-256 mismatch for {item['key']!r}")
        total += len(payload)
        payloads.append(payload)
    if total > MAX_TRANSACTION_BYTES:
        _fail("staged transaction exceeds the total size limit")
    _validate_candidate_payload_relationships(
        transaction["candidate"], expected, payloads, state_snapshot["region"]
    )

    # Rebuild the index candidate from the current full inventory and persisted
    # delta.  This proves that historical inventory was not dropped and that
    # the staged index bytes are the fixed candidate for this transaction.
    index_metadata = next(iter(transaction["candidate"].values()))["indexArtifact"]
    generated_at = index_metadata["generatedAt"]
    index_payload = _build_index(
        state_snapshot["inventory"],
        transaction["candidate"],
        state_snapshot["region"],
        generated_at,
    )
    index_item = expected[-1]
    if len(index_payload) != index_item["size"] or _sha256(index_payload) != index_item["sha256"]:
        _fail("rebuilt full-history index does not match the persisted candidate")
    if payloads[-1] != index_payload:
        _fail("staged index bytes do not match the rebuilt full-history candidate")

    for index, item in enumerate(expected):
        item["_payload"] = payloads[index]
    return intent, expected, stage_directory


def _remove_stage(active: Path, root: Path, store: Model3DStateStore) -> None:
    # State completion is durable before this call. First retire the active
    # name atomically, then garbage-collect only recognized coordinator files.
    _collect_stale_gc(root, store)
    if active != root / STAGING_DIRECTORY_NAME:
        _fail("refusing to retire a stage outside the active coordinator path")
    _inspect_managed_stage_directory(active)
    garbage = root / GC_DIRECTORY_NAME
    os.replace(active, garbage)
    _fsync_directory(root)
    _remove_managed_stage_directory(garbage, root, gc_store=store)


def _upload_and_commit(
    *,
    store: Model3DStateStore,
    transaction_id: str,
    targets: tuple[str, ...],
    callback: UploadCallable,
    artifacts: list[dict[str, Any]],
    active: Path,
    root: Path,
) -> PublicationResult:
    state_snapshot = store.load()
    transaction = state_snapshot["transactions"].get(transaction_id)
    if transaction is None:
        _fail("transaction is absent from durable model3d state")
    if transaction["status"] == "completed":
        _remove_stage(active, root, store)
        return PublicationResult(transaction_id, targets, "completed")

    for target in targets:
        progress = store.load()["transactions"][transaction_id]["target_progress"][target]
        if progress == "succeeded":
            continue
        store.update_target_progress(transaction_id, target, "in_progress")
        try:
            # Artifacts have already been verified and are ordered as all data,
            # all manifests, then exactly one index.  Never batch or parallelize.
            for item in artifacts:
                payload = item["_payload"]
                result = callback(target, item["key"], payload)
                if inspect.isawaitable(result):
                    close = getattr(result, "close", None)
                    if callable(close):
                        close()
                    _fail("upload callback must be synchronous")
                if result is not None:
                    _fail("upload callback must return None after a successful complete-key write")
            store.update_target_progress(transaction_id, target, "succeeded")
        except BaseException as exc:
            try:
                store.update_target_progress(transaction_id, target, "failed")
            except BaseException as state_exc:  # NOSONAR - original is re-raised below
                try:
                    exc.add_note(f"could not persist failed target progress: {state_exc}")
                except AttributeError:  # pragma: no cover - Python implementations without add_note
                    pass
            raise

    # The uploader is caller code and local files are outside the state lock.
    # Recheck the durable stage once more before accepting caller-reported
    # success, so mutation during an upload cannot be committed as this intent.
    final_snapshot = store.load()
    _load_stage(
        root,
        store=store,
        transaction_id=transaction_id,
        state_snapshot=final_snapshot,
        targets=targets,
    )
    completed = store.complete_transaction(transaction_id)
    if completed["transactions"][transaction_id]["status"] != "completed":
        _fail("state store did not durably complete the all-target transaction")
    _remove_stage(active, root, store)
    return PublicationResult(transaction_id, targets, "completed")


def _bind_evidence_outputs(evidence: EvidenceCollector, artifacts: Sequence[_Artifact]) -> None:
    """Check the staged artifacts against the evidence and record the derived ones.

    Data artifacts must already have been recorded, with exactly these bytes, by whoever read
    them; manifests and the index are built here, so their rows are recorded from the very
    ``_Artifact`` objects that will be staged. Any difference raises before anything is staged.
    """

    data = [artifact for artifact in artifacts if artifact.role == "data"]
    if evidence.output_keys() != {artifact.key for artifact in data}:
        raise Model3DEvidenceError("evidence outputs do not match the data artifacts to stage")
    for artifact in data:
        evidence.check_output_bytes(artifact.key, artifact.payload)
    for artifact in artifacts:
        if artifact.role == "manifest":
            role = ROLE_MANIFEST
        elif artifact.role == "index":
            role = ROLE_INDEX
        else:
            continue
        evidence.record_output(
            key=artifact.key,
            role=role,
            payload=artifact.payload,
            binding=BINDING_DERIVED,
            inputs=artifact.inputs,
        )


def publish_model3d_transaction(
    store: Model3DStateStore,
    staging_root: PathInput,
    transaction_id: str,
    bundles: Sequence[BundlePublication],
    *,
    generated_at: str,
    target_digests: Sequence[str],
    upload: UploadCallable,
    authorized: bool,
    evidence: EvidenceCollector | None = None,
) -> PublicationResult:
    """Persist then publish one complete model3d transaction.

    No remote call occurs until every bundle data file, any independent
    manifest, and full-history index candidate plus intent have been durably
    staged and the resumable state transaction has been recorded. A failed call
    retains staging and, once begun, state for
    :func:`resume_model3d_transaction`. A complete stage left by a crash just
    before ``begin_transaction`` is recoverable after target and history checks.
    ``staging_root`` must already exist with owner-only permissions; the caller
    is responsible for making its parent entry durable.

    With ``evidence`` the staged artifacts must match what the collector recorded, the derived
    ones are recorded from the staged objects, and every upload is checked against it and
    receipted. The collector describes one attempt and cannot be reused.
    """

    _ensure_authorized(authorized)
    if not callable(upload):
        _fail("upload must be a synchronous caller-supplied callable")
    transaction_id = _validate_transaction_id(transaction_id)
    if not isinstance(generated_at, str):
        _fail("generated_at must be a UTC timestamp string")
    if isinstance(bundles, (str, bytes)) or not isinstance(bundles, Sequence) or not bundles:
        _fail("bundles must be a non-empty sequence")

    _check_store_paths(store)
    with store.publication_lease():
        _check_store_paths(store)
        state_snapshot = store.load()
        targets = _checked_targets(target_digests, state_snapshot)
        if any(item["status"] == "pending" for item in state_snapshot["transactions"].values()):
            _fail("another model3d publication is pending and must be recovered first")
        if transaction_id in state_snapshot["transactions"]:
            _fail("transaction_id has already been used")

        bundle_records: list[dict[str, Any]] = []
        payload_artifacts: list[_Artifact] = []
        seen_bundles: set[str] = set()
        for bundle in bundles:
            if not isinstance(bundle, BundlePublication):
                _fail("bundles entries must be BundlePublication values")
            record, artifacts = _normalize_bundle(bundle, state_snapshot["region"])
            folded = record["bundle_path"].casefold()
            if folded in seen_bundles:
                _fail("bundles contains duplicate or case-colliding bundle paths")
            seen_bundles.add(folded)
            bundle_records.append(record)
            payload_artifacts.extend(artifacts)

        candidate_artifacts: dict[str, list[dict[str, Any]]] = {}
        for artifact in payload_artifacts:
            if artifact.bundle_path is not None:
                candidate_artifacts.setdefault(artifact.bundle_path, []).append(
                    _artifact_descriptor(artifact)
                )
        base_candidate: dict[str, dict[str, Any]] = {
            record["bundle_path"]: {
                "models": record["models"],
                "animationClips": record["animationClips"],
                "artifacts": candidate_artifacts[record["bundle_path"]],
            }
            for record in bundle_records
        }
        index_payload = _build_index(
            state_snapshot["inventory"],
            base_candidate,
            state_snapshot["region"],
            generated_at,
        )
        candidate = _assemble_candidate(
            bundle_records, payload_artifacts, index_payload, generated_at
        )
        artifacts = _ordered_artifacts(payload_artifacts, index_payload)
        total = sum(item.size for item in artifacts)
        if total > MAX_TRANSACTION_BYTES:
            _fail("transaction exceeds the total staging size limit")
        if evidence is not None:
            _bind_evidence_outputs(evidence, artifacts)
            upload = VerifyingUpload(evidence, upload)

        root = _prepare_staging_root(staging_root)
        _collect_stale_gc(root, store)
        _discard_incomplete_preparing(root)
        active = root / STAGING_DIRECTORY_NAME
        if os.path.lexists(active):
            _fail(f"an existing transaction stage must be recovered first: {active}")
        _create_stage(
            root,
            store=store,
            transaction_id=transaction_id,
            region=state_snapshot["region"],
            history_inventory=state_snapshot["inventory"],
            targets=targets,
            candidate=candidate,
            artifacts=artifacts,
        )
        store.begin_transaction(transaction_id, candidate, targets)
        # Re-read and re-hash the actual staged bytes before the first remote
        # operation; a successful memory-side write is not sufficient evidence.
        state_snapshot = store.load()
        _, staged_artifacts, active = _load_stage(
            root,
            store=store,
            transaction_id=transaction_id,
            state_snapshot=state_snapshot,
            targets=targets,
        )
        return _upload_and_commit(
            store=store,
            transaction_id=transaction_id,
            targets=targets,
            callback=upload,
            artifacts=staged_artifacts,
            active=active,
            root=root,
        )


def resume_model3d_transaction(
    store: Model3DStateStore,
    staging_root: PathInput,
    transaction_id: str,
    *,
    target_digests: Sequence[str],
    upload: UploadCallable,
    authorized: bool,
) -> PublicationResult:
    """Resume from protected staging only, including a validated pre-state orphan.

    The supplied staging root must already exist and have durable parent
    entries; this function never creates or replaces that caller-owned root.
    """

    _ensure_authorized(authorized)
    if not callable(upload):
        _fail("upload must be a synchronous caller-supplied callable")
    transaction_id = _validate_transaction_id(transaction_id)
    _check_store_paths(store)
    with store.publication_lease():
        _check_store_paths(store)
        state_snapshot = store.load()
        targets = _checked_targets(target_digests, state_snapshot)
        transaction = state_snapshot["transactions"].get(transaction_id)
        if transaction is not None and sorted(transaction["target_progress"]) != list(targets):
            _fail("durable transaction target identities drifted")

        root = _prepare_staging_root(staging_root)
        _collect_stale_gc(root, store)
        active = root / STAGING_DIRECTORY_NAME
        preparing = root / PREPARING_DIRECTORY_NAME
        active_exists = os.path.lexists(active)
        preparing_exists = os.path.lexists(preparing)
        if active_exists and preparing_exists:
            _fail("both active and preparing stages exist; refusing ambiguous recovery")

        if preparing_exists:
            names, _owner_valid = _inspect_managed_stage_directory(
                preparing, allow_partial_owner=True
            )
            if _INTENT_FILENAME not in names:
                _remove_managed_stage_directory(preparing, root, allow_partial_owner=True)
                if transaction is not None and transaction["status"] == "completed":
                    return PublicationResult(transaction_id, targets, "completed")
                if transaction is None:
                    _fail(
                        "incomplete preparation safely discarded; restart publication with source bytes"
                    )
                _fail("pending transaction preparation is incomplete; refusing remote writes")

            intent, _staged_artifacts, _preparing = _load_stage(
                root,
                store=store,
                transaction_id=transaction_id,
                state_snapshot=state_snapshot,
                targets=targets,
                allow_orphan=transaction is None,
                stage_name=PREPARING_DIRECTORY_NAME,
            )
            # The original process may have died after renaming intent.tmp to
            # intent.json but before syncing the preparing directory. Re-sync
            # every directory containing staged entries before making the
            # preparation visible as active.
            _fsync_directory(preparing / "payloads")
            _fsync_directory(preparing)
            os.replace(preparing, active)
            _fsync_directory(root)
            active_exists = True

        if not active_exists:
            if transaction is not None and transaction["status"] == "completed":
                return PublicationResult(transaction_id, targets, "completed")
            if transaction is None:
                _fail("requested recovery transaction is absent from durable state and staging")
            _fail("pending transaction staging is missing; refusing to reconstruct it")

        intent, artifacts, active = _load_stage(
            root,
            store=store,
            transaction_id=transaction_id,
            state_snapshot=state_snapshot,
            targets=targets,
            allow_orphan=transaction is None,
        )
        if transaction is None:
            # A complete stage may outlive a crash between its durable write
            # and begin_transaction.  Validate hashes, target enrollment, and
            # the exact trusted historical inventory before recreating state.
            store.begin_transaction(transaction_id, intent["candidate"], targets)
            state_snapshot = store.load()
            intent, artifacts, active = _load_stage(
                root,
                store=store,
                transaction_id=transaction_id,
                state_snapshot=state_snapshot,
                targets=targets,
            )
        return _upload_and_commit(
            store=store,
            transaction_id=transaction_id,
            targets=targets,
            callback=upload,
            artifacts=artifacts,
            active=active,
            root=root,
        )
