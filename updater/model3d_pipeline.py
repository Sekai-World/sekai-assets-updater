"""Fail-closed integration between extraction and durable model3d publication.

This adapter supports fixed OpenDAL filesystem roots and the standalone
model3d-rclone exact-key writer with an explicit operator attestation of its S3
physical namespace. Rclone aliases are never treated as target identities.
Because rclone children do not inherit the publication lease, every rclone
write is preceded by a durable dirty marker; interrupted attempts require
single-use operator confirmation before recovery.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import stat
import tempfile
import threading
import uuid
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Iterator, TypeVar, cast

from anyio import Path as AnyPath

from updater.model3d_evidence import EvidenceCollector
from updater.model3d_manifest import (
    MANIFEST_REGIONS,
    MODEL_BUNDLE_INDEX_PATH,
    MODEL_BUNDLE_MODEL_PATH,
    Model3DManifestError,
    build_model_bundle_index,
    model_bundle_file_path,
    model_bundle_manifest_path,
    validate_manifest_path,
)
from updater.model3d_producer import Model3DProducerResult
from updater.model3d_publication import (
    BundlePublication,
    Model3DPublicationError,
    PublicationResult,
    publish_model3d_transaction,
    resume_model3d_transaction,
)
from updater.model3d_rclone import (
    Model3DRcloneError,
    OwnerNamespaceAttestation,
    RcloneExactKeyWriter,
    RcloneExecutionBinding,
    namespaces_overlap,
)
from updater.model3d_state import Model3DStateStore
from updater.security import derive_remote_key
from updater.state import (
    StateLock,
    StateNotFoundError,
    StateValidationError,
    atomic_write_json,
    derive_active_state_paths,
    durable_unlink,
)
from updater.storage.opendal import upload_to_storage_opendal
from updater.storage.remote import validate_upload_sources


class Model3DPipelineError(ValueError):
    """Raised when model3d publication lacks explicit safe target configuration."""


@dataclass(frozen=True, slots=True)
class _Target:
    digest: str
    storage: Mapping[str, Any]
    root: Path | None
    device: int | None
    inode: int | None
    prefix: str
    namespace: Path | None
    namespace_identity: tuple[int, int] | None
    rclone_writer: RcloneExactKeyWriter | None = None
    rclone_binding_digest: str | None = None


@dataclass(frozen=True, slots=True)
class _Context:
    store: Model3DStateStore
    staging_root: Path
    region: str
    targets: tuple[str, ...]
    target_by_digest: Mapping[str, _Target]
    max_concurrent_uploads: int


class _ReentrantPublicationStateStore(Model3DStateStore):
    """Permit the lane's outer async-upload lease to enclose core publication."""

    def __init__(self, path: os.PathLike[str] | str) -> None:
        super().__init__(path)
        self._publication_lease_local = threading.local()

    @contextmanager
    def publication_lease(self) -> Iterator[None]:
        depth = getattr(self._publication_lease_local, "depth", 0)
        if depth == 0:
            lease = StateLock(self.publication_lease_path).acquire()
            self._publication_lease_local.lease = lease
        self._publication_lease_local.depth = depth + 1
        try:
            yield
        finally:
            depth = self._publication_lease_local.depth - 1
            self._publication_lease_local.depth = depth
            if depth == 0:
                lease = self._publication_lease_local.lease
                del self._publication_lease_local.lease
                lease.release()


_PUBLICATION_THREAD_LOCK = threading.Lock()
_ThreadResult = TypeVar("_ThreadResult")


def model3d_publication_enabled(config: object) -> bool:
    """Resolve the opt-in switch without treating malformed values as enabled."""

    value = getattr(config, "ENABLE_MODEL3D_PUBLICATION", False)
    if type(value) is not bool:
        raise Model3DPipelineError("ENABLE_MODEL3D_PUBLICATION must be a bool")
    return value


def _config_path(config: object, name: str) -> Path:
    value = getattr(config, name, None)
    if value is None:
        raise Model3DPipelineError(f"{name} must name a pre-created absolute path")
    try:
        raw = os.fspath(value)
    except TypeError as exc:
        raise Model3DPipelineError(f"{name} must be path-like") from exc
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        raise Model3DPipelineError(f"{name} must be a non-empty text path")
    path = Path(raw)
    if not path.is_absolute() or path.as_posix() != raw:
        raise Model3DPipelineError(f"{name} must be absolute and normalized")
    return path


def _check_no_symlinks(path: Path, *, allow_missing_leaf: bool = False) -> None:
    absolute = Path(os.path.abspath(os.fspath(path)))
    current = Path(absolute.anchor)
    for index, component in enumerate(absolute.parts[1:]):
        current /= component
        try:
            mode = os.lstat(current).st_mode
        except FileNotFoundError:
            if allow_missing_leaf and index == len(absolute.parts[1:]) - 1:
                return
            raise Model3DPipelineError(f"required model3d path is missing: {current}") from None
        except OSError as exc:
            raise Model3DPipelineError(f"cannot inspect model3d path {current}: {exc}") from exc
        if stat.S_ISLNK(mode):
            raise Model3DPipelineError(f"model3d path cannot contain symlinks: {current}")
        if index < len(absolute.parts[1:]) - 1 and not stat.S_ISDIR(mode):
            raise Model3DPipelineError(f"model3d path component is not a directory: {current}")


def _check_existing_directory(path: Path, label: str) -> None:
    _check_no_symlinks(path)
    try:
        info = os.lstat(path)
    except OSError as exc:
        raise Model3DPipelineError(f"cannot inspect {label}: {exc}") from exc
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise Model3DPipelineError(f"{label} must be a pre-created real directory")


def _region(config: object) -> str:
    raw_region = getattr(config, "REGION", None)
    value = getattr(raw_region, "value", raw_region)
    if not isinstance(value, str) or value not in MANIFEST_REGIONS:
        raise Model3DPipelineError(
            f"REGION must resolve to one of the model3d regions {MANIFEST_REGIONS!r}"
        )
    return value


def _path_is_within(path: Path, parent: Path) -> bool:
    return path == parent or path.is_relative_to(parent)


def _casefolded_path_is_within(path: Path, parent: Path) -> bool:
    path_parts = tuple(part.casefold() for part in path.parts)
    parent_parts = tuple(part.casefold() for part in parent.parts)
    return path_parts[: len(parent_parts)] == parent_parts


def _paths_overlap(left: Path, right: Path) -> bool:
    return (
        _path_is_within(left, right)
        or _path_is_within(right, left)
        # Do not infer case sensitivity from Path.resolve(): macOS volumes may
        # resolve case aliases to the same directory while preserving either
        # spelling. Conservatively reject case-folded overlaps on every volume.
        or _casefolded_path_is_within(left, right)
        or _casefolded_path_is_within(right, left)
    )


def _directory_identity(path: Path) -> tuple[int, int] | None:
    try:
        info = os.stat(path)
    except (OSError, ValueError):
        return None
    if not stat.S_ISDIR(info.st_mode):
        return None
    return info.st_dev, info.st_ino


def _directory_ancestor_identities(path: Path) -> set[tuple[int, int]]:
    identities: set[tuple[int, int]] = set()
    current = path
    while True:
        identity = _directory_identity(current)
        if identity is not None:
            identities.add(identity)
        if current.parent == current:
            return identities
        current = current.parent


def _physical_directories_overlap(
    left: Path,
    right: Path,
    *,
    left_identity: tuple[int, int] | None = None,
) -> bool:
    """Compare existing directory ancestry by inode, not path spelling alone."""

    left_identity = left_identity or _directory_identity(left)
    right_identity = _directory_identity(right)
    left_ancestors = _directory_ancestor_identities(left)
    right_ancestors = _directory_ancestor_identities(right)
    return (left_identity is not None and left_identity in right_ancestors) or (
        right_identity is not None and right_identity in left_ancestors
    )


def _effective_target_namespace(root: Path, prefix: str) -> tuple[Path, tuple[int, int] | None]:
    namespace = root.joinpath(*prefix.split("/")) if prefix else root
    current = root
    for component in prefix.split("/") if prefix else ():
        current /= component
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            break
        except OSError as exc:
            raise Model3DPipelineError(f"cannot inspect target namespace {current}: {exc}") from exc
        if stat.S_ISLNK(info.st_mode):
            raise Model3DPipelineError(f"target namespace cannot contain symlinks: {current}")
        if not stat.S_ISDIR(info.st_mode):
            raise Model3DPipelineError(f"target namespace component is not a directory: {current}")
    resolved = namespace.resolve(strict=False)
    try:
        info = os.stat(namespace, follow_symlinks=False)
    except FileNotFoundError:
        identity = None
    except OSError as exc:
        raise Model3DPipelineError(f"cannot inspect target namespace {namespace}: {exc}") from exc
    else:
        if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
            raise Model3DPipelineError(f"target namespace must be a directory: {namespace}")
        identity = (info.st_dev, info.st_ino)
    return resolved, identity


def _target_namespaces_overlap(left: _Target, right: _Target) -> bool:
    if left.rclone_writer is not None and right.rclone_writer is not None:
        return namespaces_overlap(left.rclone_writer.attestation, right.rclone_writer.attestation)
    if left.namespace is None or right.namespace is None:
        return False
    if _paths_overlap(left.namespace, right.namespace):
        return True
    if _physical_directories_overlap(
        left.namespace,
        right.namespace,
        left_identity=left.namespace_identity,
    ):
        return True
    if (left.device, left.inode) == (right.device, right.inode):
        left_parts = tuple(part.casefold() for part in left.prefix.split("/") if part)
        right_parts = tuple(part.casefold() for part in right.prefix.split("/") if part)
        return (
            left_parts[: len(right_parts)] == right_parts
            or right_parts[: len(left_parts)] == left_parts
        )
    return False


def _resolve_targets(config: object) -> tuple[dict[str, _Target], tuple[str, ...]]:
    storage_list = getattr(config, "ASSET_REMOTE_STORAGE", None)
    if not isinstance(storage_list, list):
        raise Model3DPipelineError("ASSET_REMOTE_STORAGE must list the fixed model3d targets")
    if any(
        not isinstance(storage, Mapping) or not isinstance(storage.get("type"), str)
        for storage in storage_list
    ):
        raise Model3DPipelineError("ASSET_REMOTE_STORAGE contains a malformed target")
    normal_targets = [storage for storage in storage_list if storage.get("type") == "normal"]
    if not normal_targets:
        raise Model3DPipelineError(
            "model3d publication requires at least one normal storage target"
        )

    targets: dict[str, _Target] = {}
    rclone_aliases: set[str] = set()
    for index, storage in enumerate(normal_targets):
        backend = storage.get("backend")
        if backend == "model3d-rclone":
            if set(storage) != {"type", "backend", "attestation", "binding"}:
                raise Model3DPipelineError(
                    f"normal target {index} must contain only its explicit rclone attestation and binding"
                )
            attestation_value = storage.get("attestation")
            binding_value = storage.get("binding")
            if not isinstance(attestation_value, Mapping) or set(attestation_value) != {
                "authority",
                "container",
                "prefix",
                "backend",
                "attested_by",
                "owner_attested",
            }:
                raise Model3DPipelineError(
                    f"normal target {index} must declare the complete physical S3 attestation"
                )
            if not isinstance(binding_value, Mapping) or set(binding_value) not in (
                {
                    "binary",
                    "binary_sha256",
                    "config",
                    "config_sha256",
                    "temp_root",
                    "remote_name",
                    "remote_base",
                },
                {
                    "binary",
                    "binary_sha256",
                    "config",
                    "config_sha256",
                    "temp_root",
                    "remote_name",
                    "remote_base",
                    "timeout_seconds",
                },
            ):
                raise Model3DPipelineError(
                    f"normal target {index} must use the reviewed rclone execution binding fields"
                )
            try:
                attestation = OwnerNamespaceAttestation(**dict(attestation_value))
                binding = RcloneExecutionBinding(**dict(binding_value))
                writer = RcloneExactKeyWriter(attestation=attestation, binding=binding)
            except (Model3DRcloneError, TypeError, ValueError) as exc:
                raise Model3DPipelineError(
                    f"normal target {index} has an invalid owner-attested rclone binding: {exc}"
                ) from exc

            alias = binding.remote_name.casefold()
            if alias in rclone_aliases:
                raise Model3DPipelineError(
                    "normal rclone targets must not reuse a remote alias; aliases are not physical identities"
                )
            rclone_aliases.add(alias)

            identity = attestation.digest
            if identity in targets:
                raise Model3DPipelineError(
                    "ASSET_REMOTE_STORAGE contains duplicate model3d targets"
                )
            binding_payload = json.dumps(
                {
                    "attestation": attestation.digest,
                    "binary": os.fspath(binding.binary),
                    "binary_sha256": binding.binary_sha256,
                    "config": os.fspath(binding.config),
                    "config_sha256": binding.config_sha256,
                    "temp_root": os.fspath(binding.temp_root),
                    "remote_name": binding.remote_name,
                    "remote_base": binding.remote_base,
                    "timeout_seconds": binding.timeout_seconds,
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
            binding_digest = hashlib.sha256(binding_payload).hexdigest()
            targets[identity] = _Target(
                digest=identity,
                storage=storage,
                root=None,
                device=None,
                inode=None,
                prefix=attestation.prefix,
                namespace=None,
                namespace_identity=None,
                rclone_writer=writer,
                rclone_binding_digest=binding_digest,
            )
            continue

        if backend != "opendal" or storage.get("scheme") != "fs":
            raise Model3DPipelineError(
                "model3d publication supports only fixed OpenDAL fs or explicitly attested "
                "model3d-rclone targets; "
                f"normal target {index} has an unknown or aliased identity"
            )
        options = storage.get("options")
        if not isinstance(options, Mapping) or set(options) != {"root"}:
            raise Model3DPipelineError(
                f"normal target {index} must use exactly one OpenDAL fs 'root' option"
            )
        raw_root = options.get("root")
        if not isinstance(raw_root, str) or not raw_root.startswith("/"):
            raise Model3DPipelineError(f"normal target {index} fs root must be an absolute path")
        root = Path(raw_root)
        if root.as_posix() != raw_root:
            raise Model3DPipelineError(f"normal target {index} fs root must be normalized")
        if Path(os.path.normpath(raw_root)).as_posix() != raw_root:
            raise Model3DPipelineError(f"normal target {index} fs root must be canonical")
        _check_existing_directory(root, f"normal target {index} fs root")
        resolved_root = root.resolve(strict=True)
        if resolved_root != root and not os.path.samefile(root, resolved_root):
            raise Model3DPipelineError(f"normal target {index} fs root must be canonical")
        root_info = os.stat(root, follow_symlinks=False)
        root_mode = stat.S_IMODE(root_info.st_mode)
        if (
            root == Path(root.anchor)
            or root_info.st_uid != os.geteuid()
            or root_mode & 0o022
            or root_mode & 0o300 != 0o300
        ):
            raise Model3DPipelineError(
                f"normal target {index} fs root must be owner-writable and not group/world-writable"
            )

        raw_prefix = storage.get("prefix", "")
        if raw_prefix is None:
            raw_prefix = ""
        if not isinstance(raw_prefix, str):
            raise Model3DPipelineError(f"normal target {index} prefix must be a string")
        probe = "__model3d_identity_probe__"
        prefixed_probe = derive_remote_key(probe, raw_prefix)
        prefix = prefixed_probe[: -(len(probe) + 1)] if prefixed_probe.endswith(f"/{probe}") else ""
        namespace, namespace_identity = _effective_target_namespace(root, prefix)
        identity = json.dumps(
            {
                "backend": "opendal",
                "scheme": "fs",
                "root": raw_root,
                "root_device": root_info.st_dev,
                "root_inode": root_info.st_ino,
                "prefix": prefix,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        digest = hashlib.sha256(identity).hexdigest()
        if digest in targets:
            raise Model3DPipelineError("ASSET_REMOTE_STORAGE contains duplicate model3d targets")
        storage_snapshot = dict(storage)
        storage_snapshot["options"] = dict(options)
        targets[digest] = _Target(
            digest=digest,
            storage=storage_snapshot,
            root=root,
            device=root_info.st_dev,
            inode=root_info.st_ino,
            prefix=prefix,
            namespace=namespace,
            namespace_identity=namespace_identity,
        )

    target_values = list(targets.values())
    for index, target in enumerate(target_values):
        for other in target_values[index + 1 :]:
            if _target_namespaces_overlap(target, other):
                left_namespace = target.namespace or f"S3 identity {target.digest}"
                right_namespace = other.namespace or f"S3 identity {other.digest}"
                raise Model3DPipelineError(
                    "normal target namespaces must be disjoint; overlapping destinations "
                    f"are not permitted ({left_namespace} and {right_namespace})"
                )

    ordered = tuple(sorted(targets))
    return targets, ordered


def validate_model3d_publication_targets(config: object) -> None:
    """Validate the complete pinned target set without reading/writing remotes."""

    if not model3d_publication_enabled(config):
        raise Model3DPipelineError("model3d-rclone targets require ENABLE_MODEL3D_PUBLICATION=True")
    _resolve_targets(config)


def _check_state_paths(store: Model3DStateStore) -> None:
    _check_existing_directory(store.path.parent, "MODEL3D_STATE_PATH parent")
    parent_info = os.stat(store.path.parent, follow_symlinks=False)
    parent_mode = stat.S_IMODE(parent_info.st_mode)
    if parent_info.st_uid != os.geteuid() or parent_mode & 0o022 or parent_mode & 0o300 != 0o300:
        raise Model3DPipelineError(
            "MODEL3D_STATE_PATH parent must be owner-writable and not group/world-writable"
        )
    for path in (
        store.path,
        store.lock_path,
        store.publication_lease_path,
        _rclone_dirty_marker_path(store),
        _rclone_recovery_audit_path(store),
    ):
        _check_no_symlinks(path, allow_missing_leaf=True)
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise Model3DPipelineError(f"cannot inspect model3d state path {path}: {exc}") from exc
        if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
            raise Model3DPipelineError(f"model3d state/lock path must be a regular file: {path}")
        if info.st_uid != os.geteuid():
            raise Model3DPipelineError(f"model3d state/lock path is not owned by this user: {path}")
        if path == store.path and stat.S_IMODE(info.st_mode) & 0o077:
            raise Model3DPipelineError("MODEL3D_STATE_PATH must be private to its owner")
        if path == _rclone_dirty_marker_path(store) and stat.S_IMODE(info.st_mode) & 0o077:
            raise Model3DPipelineError("model3d rclone dirty marker must be private to its owner")
        if path == _rclone_recovery_audit_path(store) and stat.S_IMODE(info.st_mode) & 0o077:
            raise Model3DPipelineError(
                "model3d rclone recovery evidence must be private to its owner"
            )


def _updater_state_paths(config: object):
    required = (
        "DL_LIST_CACHE_PATH",
        "ASSET_BUNDLE_INFO_CACHE_PATH",
        "GAME_VERSION_JSON_CACHE_PATH",
    )
    values = [getattr(config, name, None) for name in required]
    if any(value is None for value in values):
        raise Model3DPipelineError(
            "model3d publication requires explicit updater state and lock paths for isolation checks"
        )
    try:
        dl_list_path, metadata_path, version_path = cast(
            tuple[
                os.PathLike[str] | str,
                os.PathLike[str] | str,
                os.PathLike[str] | str,
            ],
            tuple(values),
        )
        return derive_active_state_paths(
            getattr(config, "UPDATER_MODE", "assets"),
            dl_list_path,
            metadata_path,
            version_path,
        )
    except (OSError, TypeError, ValueError, StateValidationError) as exc:
        raise Model3DPipelineError(
            f"cannot resolve updater state paths for isolation: {exc}"
        ) from exc


def _rclone_dirty_marker_path(store: Model3DStateStore) -> Path:
    return store.path.with_name(f".{store.path.name}.rclone-dirty.json")


def _rclone_recovery_audit_path(store: Model3DStateStore) -> Path:
    return store.path.with_name(f".{store.path.name}.rclone-recovery.jsonl")


def _rclone_binding_records(context: _Context) -> list[dict[str, str]]:
    return [
        {
            "target_digest": target.digest,
            "binding_digest": target.rclone_binding_digest,
        }
        for target in sorted(context.target_by_digest.values(), key=lambda item: item.digest)
        if target.rclone_writer is not None and target.rclone_binding_digest is not None
    ]


def _validate_rclone_dirty_marker(value: object) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != {
        "schema_version",
        "transaction_id",
        "target_digests",
        "binding_digests",
        "attempt_id",
    }:
        raise Model3DPipelineError("model3d rclone dirty marker has missing or unknown fields")
    if type(value["schema_version"]) is not int or value["schema_version"] != 1:
        raise Model3DPipelineError("model3d rclone dirty marker has an unsupported schema")
    transaction_id = value["transaction_id"]
    if not isinstance(transaction_id, str) or not transaction_id or len(transaction_id) > 256:
        raise Model3DPipelineError("model3d rclone dirty marker has an invalid transaction id")
    target_digests = value["target_digests"]
    if (
        not isinstance(target_digests, list)
        or any(
            not isinstance(digest, str)
            or len(digest) != 64
            or any(character not in "0123456789abcdef" for character in digest)
            for digest in target_digests
        )
        or target_digests != sorted(set(target_digests))
    ):
        raise Model3DPipelineError("model3d rclone dirty marker has invalid target identities")
    bindings = value["binding_digests"]
    if not isinstance(bindings, list) or not bindings:
        raise Model3DPipelineError("model3d rclone dirty marker has no pinned execution bindings")
    normalized_bindings: list[dict[str, str]] = []
    for binding in bindings:
        if not isinstance(binding, dict) or set(binding) != {"target_digest", "binding_digest"}:
            raise Model3DPipelineError("model3d rclone dirty marker has an invalid binding record")
        for field in ("target_digest", "binding_digest"):
            digest = binding[field]
            if (
                not isinstance(digest, str)
                or len(digest) != 64
                or any(character not in "0123456789abcdef" for character in digest)
            ):
                raise Model3DPipelineError(
                    "model3d rclone dirty marker has an invalid binding digest"
                )
        normalized_bindings.append(
            {
                "target_digest": binding["target_digest"],
                "binding_digest": binding["binding_digest"],
            }
        )
    if normalized_bindings != sorted(normalized_bindings, key=lambda item: item["target_digest"]):
        raise Model3DPipelineError("model3d rclone dirty marker bindings are not canonical")
    if len({item["target_digest"] for item in normalized_bindings}) != len(normalized_bindings):
        raise Model3DPipelineError("model3d rclone dirty marker contains duplicate bindings")
    attempt_id = value["attempt_id"]
    if (
        not isinstance(attempt_id, str)
        or len(attempt_id) != 32
        or any(character not in "0123456789abcdef" for character in attempt_id)
    ):
        raise Model3DPipelineError("model3d rclone dirty marker has an invalid attempt id")
    return {
        "schema_version": 1,
        "transaction_id": transaction_id,
        "target_digests": list(target_digests),
        "binding_digests": normalized_bindings,
        "attempt_id": attempt_id,
    }


def _read_rclone_dirty_marker(context: _Context) -> dict[str, Any] | None:
    path = _rclone_dirty_marker_path(context.store)
    _check_no_symlinks(path, allow_missing_leaf=True)
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise Model3DPipelineError(f"cannot inspect model3d rclone dirty marker: {exc}") from exc
    if (
        not stat.S_ISREG(info.st_mode)
        or stat.S_ISLNK(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) & 0o077
        or info.st_size > 64 * 1024
    ):
        raise Model3DPipelineError("model3d rclone dirty marker is not a private regular file")

    def reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, item in pairs:
            if key in result:
                raise ValueError("duplicate object key")
            result[key] = item
        return result

    try:
        raw = path.read_bytes()
        marker = json.loads(raw.decode("utf-8"), object_pairs_hook=reject_duplicate_keys)
    except (OSError, UnicodeError, ValueError, TypeError) as exc:
        raise Model3DPipelineError(
            "model3d rclone dirty marker is unreadable or malformed"
        ) from exc
    checked = _validate_rclone_dirty_marker(marker)
    if checked["target_digests"] != list(context.targets):
        raise Model3DPipelineError(
            "model3d rclone dirty marker target identities differ from the configured targets"
        )
    if checked["binding_digests"] != _rclone_binding_records(context):
        raise Model3DPipelineError(
            "model3d rclone dirty marker execution bindings differ from the pinned configuration"
        )
    return checked


def _new_rclone_dirty_marker(context: _Context, transaction_id: str) -> dict[str, Any]:
    return _validate_rclone_dirty_marker(
        {
            "schema_version": 1,
            "transaction_id": transaction_id,
            "target_digests": list(context.targets),
            "binding_digests": _rclone_binding_records(context),
            "attempt_id": uuid.uuid4().hex,
        }
    )


def _write_rclone_dirty_marker(
    context: _Context,
    transaction_id: str,
    *,
    replacing_attempt_id: str | None = None,
) -> dict[str, Any]:
    if not _rclone_binding_records(context):
        raise Model3DPipelineError(
            "cannot create an rclone dirty marker without a pinned rclone target"
        )
    existing = _read_rclone_dirty_marker(context)
    if existing is not None and (
        replacing_attempt_id is None or existing["attempt_id"] != replacing_attempt_id
    ):
        raise Model3DPipelineError(
            "model3d rclone recovery is dirty; an explicit per-run orphan and remote-state "
            "confirmation is required before another write"
        )
    marker = _new_rclone_dirty_marker(context, transaction_id)
    atomic_write_json(
        _rclone_dirty_marker_path(context.store), marker, _validate_rclone_dirty_marker
    )
    return marker


def _clear_rclone_dirty_marker(context: _Context, attempt_id: str) -> None:
    marker = _read_rclone_dirty_marker(context)
    if marker is None:
        return
    if marker["attempt_id"] != attempt_id:
        raise Model3DPipelineError("model3d rclone dirty marker changed during publication")
    durable_unlink(_rclone_dirty_marker_path(context.store))


def _consume_rclone_recovery_confirmation(
    config: object, context: _Context, marker: Mapping[str, Any]
) -> dict[str, Any]:
    confirmation = getattr(config, "MODEL3D_RCLONE_RECOVERY_CONFIRMATION", None)
    expected = {
        "attempt_id",
        "transaction_id",
        "target_digests",
        "binding_digests",
        "orphan_processes_stopped",
        "remote_state_checked",
    }
    if (
        not isinstance(confirmation, Mapping)
        or set(confirmation) != expected
        or confirmation.get("attempt_id") != marker["attempt_id"]
        or confirmation.get("transaction_id") != marker["transaction_id"]
        or confirmation.get("target_digests") != marker["target_digests"]
        or confirmation.get("binding_digests") != marker["binding_digests"]
        or confirmation.get("orphan_processes_stopped") is not True
        or confirmation.get("remote_state_checked") is not True
    ):
        raise Model3DPipelineError(
            "model3d rclone automatic recovery is disabled because a prior process may have "
            "left rclone running; explicitly set MODEL3D_RCLONE_RECOVERY_CONFIRMATION for "
            f"attempt {marker['attempt_id']}, transaction {marker['transaction_id']}, and "
            "the exact target/binding digest lists after confirming orphan processes stopped "
            "and remote state was checked"
        )
    try:
        mutable_config = cast(Any, config)
        mutable_config.MODEL3D_RCLONE_RECOVERY_CONFIRMATION = None
    except (AttributeError, TypeError) as exc:
        raise Model3DPipelineError(
            "rclone recovery confirmation cannot be consumed and is not safe to reuse"
        ) from exc
    if getattr(config, "MODEL3D_RCLONE_RECOVERY_CONFIRMATION", None) is not None:
        raise Model3DPipelineError("rclone recovery confirmation could not be consumed")
    _append_rclone_recovery_evidence(context, marker)
    return _write_rclone_dirty_marker(
        context,
        marker["transaction_id"],
        replacing_attempt_id=marker["attempt_id"],
    )


def _append_rclone_recovery_evidence(context: _Context, marker: Mapping[str, Any]) -> None:
    """Durably retain the operator acknowledgement before retrying remote writes."""

    path = _rclone_recovery_audit_path(context.store)
    _check_no_symlinks(path, allow_missing_leaf=True)
    payload = (
        json.dumps(
            {
                "action": "manual_orphan_and_remote_state_confirmation_consumed",
                "attempt_id": marker["attempt_id"],
                "transaction_id": marker["transaction_id"],
                "target_digests": marker["target_digests"],
                "binding_digests": marker["binding_digests"],
                "orphan_processes_stopped": True,
                "remote_state_checked": True,
                "recorded_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n"
    ).encode("utf-8")
    descriptor: int | None = None
    try:
        descriptor = os.open(
            path,
            os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) & 0o077
        ):
            raise Model3DPipelineError("model3d rclone recovery evidence file is not private")
        view = memoryview(payload)
        while view:
            written = os.write(descriptor, view)
            if written <= 0:
                raise OSError("short rclone recovery evidence write")
            view = view[written:]
        os.fsync(descriptor)
    except (OSError, ValueError) as exc:
        raise Model3DPipelineError("cannot durably retain rclone recovery evidence") from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)
    try:
        descriptor = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    except OSError as exc:
        raise Model3DPipelineError(
            "cannot durably flush rclone recovery evidence directory"
        ) from exc


def _check_target_storage_isolation(
    targets: Mapping[str, _Target],
    store: Model3DStateStore,
    staging_root: Path,
    updater_paths,
) -> None:
    protected = [
        store.path,
        store.path.parent,
        store.lock_path,
        store.publication_lease_path,
        _rclone_dirty_marker_path(store),
        _rclone_recovery_audit_path(store),
        staging_root,
        staging_root / "active",
        staging_root / "preparing",
        staging_root / "gc",
        updater_paths.queue,
        updater_paths.asset_metadata,
        updater_paths.game_version,
        updater_paths.journal,
        updater_paths.lock,
        updater_paths.queue.parent,
    ]
    protected_paths = [
        Path(os.path.abspath(os.fspath(path))).resolve(strict=False) for path in protected
    ]
    rclone_local_paths = [
        Path(os.path.abspath(os.fspath(path)))
        for target in targets.values()
        if target.rclone_writer is not None
        for path in (
            target.rclone_writer.binding.binary,
            target.rclone_writer.binding.config,
            target.rclone_writer.binding.temp_root,
        )
    ]
    for target in targets.values():
        if target.rclone_writer is not None:
            temp_root = Path(target.rclone_writer.binding.temp_root)
            for protected_path in protected_paths:
                if _paths_overlap(temp_root, protected_path):
                    raise Model3DPipelineError(
                        "pinned rclone temporary root overlaps model3d/updater recovery or state "
                        f"storage: {temp_root} conflicts with {protected_path}"
                    )
            continue
        if target.namespace is None:
            raise Model3DPipelineError("model3d target has no validated namespace")
        for local_path in rclone_local_paths:
            if _paths_overlap(target.namespace, local_path) or _physical_directories_overlap(
                target.namespace,
                local_path,
                left_identity=target.namespace_identity,
            ):
                raise Model3DPipelineError(
                    "fixed filesystem target namespace overlaps a pinned rclone binary, config, "
                    f"or temporary root: {target.namespace} conflicts with {local_path}"
                )
        for protected_path in protected_paths:
            if _paths_overlap(target.namespace, protected_path) or _physical_directories_overlap(
                target.namespace,
                protected_path,
                left_identity=target.namespace_identity,
            ):
                raise Model3DPipelineError(
                    "fixed fs target namespace overlaps model3d/updater recovery or state "
                    f"storage: {target.namespace} conflicts with {protected_path}"
                )


def _context(config: object) -> _Context:
    if getattr(config, "MODEL3D_PUBLICATION_AUTHORIZED", False) is not True:
        raise Model3DPipelineError(
            "model3d publication requires MODEL3D_PUBLICATION_AUTHORIZED=True"
        )
    if getattr(config, "MODEL3D_SINGLE_WRITER_CONFIRMED", False) is not True:
        raise Model3DPipelineError(
            "model3d publication requires MODEL3D_SINGLE_WRITER_CONFIRMED=True"
        )

    state_path = _config_path(config, "MODEL3D_STATE_PATH")
    staging_root = _config_path(config, "MODEL3D_STAGING_ROOT")
    _check_existing_directory(staging_root, "MODEL3D_STAGING_ROOT")
    stage_info = os.lstat(staging_root)
    stage_mode = stat.S_IMODE(stage_info.st_mode)
    if stage_info.st_uid != os.geteuid() or stage_mode & 0o077 or stage_mode & 0o700 != 0o700:
        raise Model3DPipelineError(
            "MODEL3D_STAGING_ROOT must be owner-owned, private, and writable"
        )

    store = _ReentrantPublicationStateStore(state_path)
    _check_state_paths(store)
    region = _region(config)
    targets, target_digests = _resolve_targets(config)
    _check_target_storage_isolation(
        targets,
        store,
        staging_root,
        _updater_state_paths(config),
    )
    max_concurrent_uploads = getattr(config, "MAX_CONCURRENCY_UPLOADS", 1)
    if type(max_concurrent_uploads) is not int or max_concurrent_uploads < 1:
        max_concurrent_uploads = 1
    return _Context(
        store,
        staging_root,
        region,
        target_digests,
        targets,
        max_concurrent_uploads,
    )


def _load_or_bootstrap_state(context: _Context, config: object) -> dict[str, Any]:
    try:
        snapshot = context.store.load()
    except StateNotFoundError:
        bootstrap = getattr(config, "MODEL3D_BOOTSTRAP", None)
        if not isinstance(bootstrap, Mapping) or set(bootstrap) != {
            "trusted",
            "source",
            "inventory",
        }:
            raise Model3DPipelineError(
                "model3d state is absent; provide an explicit trusted MODEL3D_BOOTSTRAP "
                "inventory and provenance record"
            ) from None
        source = bootstrap.get("source")
        inventory = bootstrap.get("inventory")
        if (
            bootstrap.get("trusted") is not True
            or not isinstance(source, dict)
            or not isinstance(inventory, dict)
        ):
            raise Model3DPipelineError(
                "MODEL3D_BOOTSTRAP requires trusted=True and explicit source/inventory objects"
            ) from None
        _validate_trusted_inventory(inventory, context.region)
        snapshot = context.store.bootstrap(
            region=context.region,
            baseline=inventory,
            source=source,
            trusted=True,
            target_digests=context.targets,
        )

    if snapshot["region"] != context.region:
        raise Model3DPipelineError("model3d state region does not match configured REGION")
    if tuple(snapshot["target_identities"]) != context.targets:
        raise Model3DPipelineError(
            "model3d state target identities do not exactly match configured fixed targets"
        )
    _validate_trusted_inventory(snapshot["inventory"], context.region)
    return snapshot


def _validated_historical_artifact_keys(
    bundle_path: str,
    record: Mapping[str, Any],
    models: bool,
    animation_clips: list[Any],
) -> list[str] | None:
    """Validate an optional complete artifact inventory and return its exact keys."""

    if "artifacts" not in record:
        return None
    artifacts = record["artifacts"]
    if not isinstance(artifacts, list):
        raise Model3DPipelineError(f"trusted model3d artifacts for {bundle_path!r} must be a list")
    if any(
        not isinstance(clip, Mapping)
        or set(clip) != {"name", "path"}
        or not isinstance(clip.get("name"), str)
        or not isinstance(clip.get("path"), str)
        for clip in animation_clips
    ):
        raise Model3DPipelineError(f"trusted model3d clips for {bundle_path!r} are incomplete")

    try:
        expected_model_key = model_bundle_file_path(bundle_path, MODEL_BUNDLE_MODEL_PATH)
        expected_manifest_key = model_bundle_manifest_path(bundle_path)
        expected_clip_keys = {
            model_bundle_file_path(bundle_path, clip["path"]) for clip in animation_clips
        }
    except (KeyError, Model3DManifestError) as exc:
        raise Model3DPipelineError(
            f"trusted model3d artifacts have invalid referenced paths for {bundle_path!r}: {exc}"
        ) from exc

    keys: list[str] = []
    roles_by_key: dict[str, str] = {}
    manifest_count = 0
    for index, artifact in enumerate(artifacts):
        if not isinstance(artifact, Mapping) or set(artifact) != {
            "role",
            "key",
            "size",
            "sha256",
        }:
            raise Model3DPipelineError(
                f"trusted model3d artifact {index} for {bundle_path!r} is malformed"
            )
        role, key, size, digest = (
            artifact["role"],
            artifact["key"],
            artifact["size"],
            artifact["sha256"],
        )
        if (
            not isinstance(role, str)
            or role not in {"data", "manifest"}
            or not isinstance(key, str)
        ):
            raise Model3DPipelineError(
                f"trusted model3d artifact {index} for {bundle_path!r} has an invalid role/key"
            )
        if type(size) is not int or not 0 <= size <= 512 * 1024 * 1024:
            raise Model3DPipelineError(
                f"trusted model3d artifact {index} for {bundle_path!r} has an invalid size"
            )
        if (
            not isinstance(digest, str)
            or len(digest) != 64
            or any(character not in "0123456789abcdef" for character in digest)
        ):
            raise Model3DPipelineError(
                f"trusted model3d artifact {index} for {bundle_path!r} has an invalid SHA-256"
            )
        try:
            canonical_key = validate_manifest_path(key)
            if derive_remote_key(key) != key or canonical_key != key:
                raise Model3DPipelineError(
                    f"trusted model3d artifact key is not canonical: {key!r}"
                )
        except (Model3DManifestError, ValueError) as exc:
            raise Model3DPipelineError(
                f"trusted model3d artifact key is unsafe for {bundle_path!r}: {exc}"
            ) from exc

        if role == "manifest":
            manifest_count += 1
            if key != expected_manifest_key or not models:
                raise Model3DPipelineError(
                    f"trusted model3d manifest artifact does not match {bundle_path!r}"
                )
        elif not key.startswith(f"{bundle_path}/") or key == expected_manifest_key:
            raise Model3DPipelineError(
                f"trusted model3d data artifact does not belong to {bundle_path!r}: {key!r}"
            )

        folded_key = key.casefold()
        if folded_key in roles_by_key:
            raise Model3DPipelineError(
                f"trusted model3d artifacts contain colliding keys for {bundle_path!r}: {key!r}"
            )
        for previous_key in keys:
            if _key_namespace_overlaps(key, previous_key):
                raise Model3DPipelineError(
                    "trusted model3d artifacts contain file/directory-overlapping keys: "
                    f"{previous_key!r} and {key!r}"
                )
        roles_by_key[folded_key] = role
        keys.append(key)

    data_keys = {key for key in keys if roles_by_key[key.casefold()] == "data"}
    if manifest_count != int(models):
        raise Model3DPipelineError(
            f"trusted model3d artifacts for {bundle_path!r} are missing the exact manifest inventory"
        )
    if models and expected_model_key not in data_keys:
        raise Model3DPipelineError(
            f"trusted model3d artifacts for {bundle_path!r} are missing the model data key"
        )
    if not expected_clip_keys.issubset(data_keys):
        raise Model3DPipelineError(
            f"trusted model3d artifacts for {bundle_path!r} are missing animation clip data keys"
        )
    return keys


def _validate_trusted_inventory(inventory: Mapping[str, Any], region: str) -> None:
    """Validate that trusted history can form a complete contract index."""

    model_paths: list[str] = []
    clips: list[dict[str, str]] = []
    namespaces: list[str] = []
    retained_keys: dict[str, str] = {}
    index_key = MODEL_BUNDLE_INDEX_PATH.casefold()
    for bundle_path, record in inventory.items():
        try:
            normalized_bundle_path = validate_manifest_path(bundle_path)
        except Model3DManifestError as exc:
            raise Model3DPipelineError(
                f"trusted model3d inventory has an invalid bundle path {bundle_path!r}: {exc}"
            ) from exc
        if normalized_bundle_path != bundle_path:
            raise Model3DPipelineError(
                f"trusted model3d inventory bundle path is not canonical: {bundle_path!r}"
            )
        for previous in namespaces:
            if _key_namespace_overlaps(bundle_path, previous):
                raise Model3DPipelineError(
                    "trusted model3d inventory contains overlapping bundle namespaces: "
                    f"{previous!r} and {bundle_path!r}"
                )
        namespaces.append(bundle_path)
        if not isinstance(record, Mapping):
            raise Model3DPipelineError(
                f"trusted model3d inventory record for {bundle_path!r} is malformed"
            )
        models = record.get("models")
        animation_clips = record.get("animationClips")
        if type(models) is not bool or not isinstance(animation_clips, list):
            raise Model3DPipelineError(
                f"trusted model3d inventory record for {bundle_path!r} lacks complete metadata"
            )
        artifact_keys = _validated_historical_artifact_keys(
            bundle_path, record, models, animation_clips
        )
        if artifact_keys is None and models:
            model_paths.append(bundle_path)
            try:
                model_key = model_bundle_file_path(bundle_path, MODEL_BUNDLE_MODEL_PATH)
                key = model_bundle_manifest_path(bundle_path)
            except Model3DManifestError as exc:
                raise Model3DPipelineError(
                    f"trusted model3d inventory has an invalid manifest path for {bundle_path!r}"
                ) from exc
            _register_retained_key(retained_keys, model_key, index_key)
            _register_retained_key(retained_keys, key, index_key)
        elif models:
            model_paths.append(bundle_path)
        for clip in animation_clips:
            if (
                not isinstance(clip, Mapping)
                or set(clip) != {"name", "path"}
                or not isinstance(clip.get("name"), str)
                or not isinstance(clip.get("path"), str)
            ):
                raise Model3DPipelineError(
                    f"trusted model3d inventory clips for {bundle_path!r} are incomplete"
                )
            clips.append(
                {
                    "bundlePath": bundle_path,
                    "name": clip["name"],
                    "path": clip["path"],
                }
            )
            if artifact_keys is None:
                try:
                    key = model_bundle_file_path(bundle_path, clip["path"])
                except Model3DManifestError as exc:
                    raise Model3DPipelineError(
                        f"trusted model3d inventory has an invalid clip path for {bundle_path!r}"
                    ) from exc
                _register_retained_key(retained_keys, key, index_key)
        if artifact_keys is not None:
            for key in artifact_keys:
                _register_retained_key(retained_keys, key, index_key)
        if _key_namespace_overlaps(MODEL_BUNDLE_INDEX_PATH, bundle_path):
            raise Model3DPipelineError(
                f"trusted model3d bundle namespace conflicts with fixed index key {MODEL_BUNDLE_INDEX_PATH!r}"
            )
    try:
        build_model_bundle_index(
            region=region,
            generated_at="2026-01-01T00:00:00Z",
            model_bundle_paths=model_paths,
            animation_clips=clips,
        )
    except Model3DManifestError as exc:
        raise Model3DPipelineError(f"trusted model3d inventory is incomplete: {exc}") from exc


def _key_namespace_overlaps(key: str, namespace: str) -> bool:
    key = key.casefold().rstrip("/")
    namespace = namespace.casefold().rstrip("/")
    return key == namespace or key.startswith(f"{namespace}/") or namespace.startswith(f"{key}/")


def _register_retained_key(retained: dict[str, str], key: str, index_key: str) -> None:
    folded = key.casefold()
    if _key_namespace_overlaps(folded, index_key):
        raise Model3DPipelineError(
            f"trusted model3d artifact key conflicts with fixed index key {MODEL_BUNDLE_INDEX_PATH!r}"
        )
    previous = retained.get(folded)
    if previous is not None:
        raise Model3DPipelineError(
            f"trusted model3d history contains colliding retained keys {previous!r} and {key!r}"
        )
    for previous_key in retained.values():
        if _key_namespace_overlaps(key, previous_key):
            raise Model3DPipelineError(
                "trusted model3d history contains file/directory-overlapping retained keys "
                f"{previous_key!r} and {key!r}"
            )
    retained[folded] = key


def _write_payload_to_target(target: _Target, key: str, payload: bytes) -> None:
    """Use the existing async OpenDAL writer from a worker thread, one key at a time."""

    key = derive_remote_key(key)
    if target.rclone_writer is not None:
        asyncio.run(target.rclone_writer.write(key, payload))
        return
    if target.root is None or target.device is None or target.inode is None:
        raise Model3DPipelineError("fixed model3d target has no validated filesystem identity")
    _check_existing_directory(target.root, "fixed model3d target root")
    root_info = os.stat(target.root, follow_symlinks=False)
    if (root_info.st_dev, root_info.st_ino) != (target.device, target.inode):
        raise Model3DPipelineError("fixed model3d target identity changed during publication")
    namespace, namespace_identity = _effective_target_namespace(target.root, target.prefix)
    if namespace != target.namespace or (
        target.namespace_identity is not None and namespace_identity != target.namespace_identity
    ):
        raise Model3DPipelineError("fixed model3d target namespace changed during publication")
    root_mode = stat.S_IMODE(root_info.st_mode)
    if root_info.st_uid != os.geteuid() or root_mode & 0o022 or root_mode & 0o300 != 0o300:
        raise Model3DPipelineError("fixed model3d target permissions changed during publication")
    with tempfile.TemporaryDirectory(prefix="sekai-model3d-upload-") as temporary_root:
        root = Path(temporary_root)
        source = root.joinpath(*key.split("/"))
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(payload)

        from anyio import Path as AnyPath

        asyncio.run(
            upload_to_storage_opendal(
                [AnyPath(source.as_posix())],
                AnyPath(root.as_posix()),
                target.storage,
                max_concurrent_uploads=1,
            )
        )


def _upload_callback(context: _Context):
    def upload(target_digest: str, key: str, payload: bytes) -> None:
        target = context.target_by_digest.get(target_digest)
        if target is None:
            raise Model3DPipelineError("publication requested an unenrolled target identity")
        _write_payload_to_target(target, key, payload)

    return upload


def _stage_transaction_id(staging_root: Path) -> str | None:
    """Read only the selector; resume_model3d_transaction revalidates all staged bytes."""

    active = staging_root / "active"
    preparing = staging_root / "preparing"
    active_exists = os.path.lexists(active)
    preparing_exists = os.path.lexists(preparing)
    if active_exists and preparing_exists:
        raise Model3DPipelineError("both active and preparing model3d stages exist")
    stage = active if active_exists else preparing if preparing_exists else None
    if stage is None:
        return None

    _check_existing_directory(stage, "model3d transaction stage")
    intent_path = stage / "intent.json"
    if not os.path.lexists(intent_path):
        if stage == active:
            raise Model3DPipelineError("active model3d stage is missing its durable intent")
        return None
    try:
        info = os.lstat(intent_path)
        if (
            not stat.S_ISREG(info.st_mode)
            or stat.S_ISLNK(info.st_mode)
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) & 0o077
            or info.st_size > 16 * 1024 * 1024
        ):
            raise Model3DPipelineError("model3d transaction selector is not a private regular file")
        raw = intent_path.read_bytes()

        def reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
            result: dict[str, object] = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError(f"duplicate JSON object key {key!r}")
                result[key] = value
            return result

        intent = json.loads(raw.decode("utf-8"), object_pairs_hook=reject_duplicate_keys)
    except (OSError, UnicodeError, ValueError, TypeError) as exc:
        raise Model3DPipelineError(f"cannot select staged model3d transaction: {exc}") from exc
    transaction_id = intent.get("transaction_id") if isinstance(intent, dict) else None
    if not isinstance(transaction_id, str) or not transaction_id.strip():
        raise Model3DPipelineError("staged model3d transaction has no usable transaction id")
    return transaction_id


async def _run_thread_to_completion(
    function: Callable[..., _ThreadResult], /, *args: Any, **kwargs: Any
) -> _ThreadResult:
    """Defer cancellation until blocking coordinator work really stops."""

    worker = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    cancellation: asyncio.CancelledError | None = None
    while not worker.done():
        try:
            await asyncio.shield(worker)
        except asyncio.CancelledError as exc:  # NOSONAR - deferred, re-raised below
            if cancellation is None:
                cancellation = exc
    try:
        result = worker.result()
    except BaseException as exc:
        if cancellation is not None:
            cancellation.add_note(
                f"model3d worker also failed while completing cancellation: {exc}"
            )
            raise cancellation from exc
        raise
    if cancellation is not None:
        raise cancellation
    return result


async def _run_serialized_thread(
    function: Callable[..., _ThreadResult], /, *args: Any, **kwargs: Any
) -> _ThreadResult:
    """Serialize local operations without blocking an event loop on a thread lock."""

    while not _PUBLICATION_THREAD_LOCK.acquire(blocking=False):  # NOSONAR - not awaitable
        await asyncio.sleep(0.01)
    try:
        return await _run_thread_to_completion(function, *args, **kwargs)
    finally:
        _PUBLICATION_THREAD_LOCK.release()


async def run_model3d_worker(
    function: Callable[..., _ThreadResult], /, *args: Any, **kwargs: Any
) -> _ThreadResult:
    """Run model3d synchronous work without permitting early cancellation cleanup."""

    return await _run_thread_to_completion(function, *args, **kwargs)


def _resume_gc_only(context: _Context, snapshot: dict[str, Any]) -> PublicationResult | None:
    completed = [
        transaction_id
        for transaction_id, transaction in snapshot["transactions"].items()
        if transaction["status"] == "completed"
    ]
    transaction_id = completed[0] if completed else uuid.uuid4().hex
    try:
        result = resume_model3d_transaction(
            context.store,
            context.staging_root,
            transaction_id,
            target_digests=context.targets,
            upload=_upload_callback(context),
            authorized=True,
        )
    except Model3DPublicationError as exc:
        if not completed and str(exc) == (
            "requested recovery transaction is absent from durable state and staging"
        ):
            return None
        raise
    return result if completed else None


def _resume_transaction_with_rclone_guard(
    context: _Context,
    transaction_id: str,
    *,
    replacing_attempt_id: str | None = None,
) -> PublicationResult:
    marker = (
        _write_rclone_dirty_marker(
            context,
            transaction_id,
            replacing_attempt_id=replacing_attempt_id,
        )
        if _rclone_binding_records(context)
        else None
    )
    result = resume_model3d_transaction(
        context.store,
        context.staging_root,
        transaction_id,
        target_digests=context.targets,
        upload=_upload_callback(context),
        authorized=True,
    )
    if marker is not None:
        _clear_rclone_dirty_marker(context, marker["attempt_id"])
    return result


def _recover_sync_unlocked(config: object) -> PublicationResult | None:
    context = _context(config)
    with context.store.publication_lease():
        return _recover_context_with_lease(context, config)


def _recover_context_with_lease(context: _Context, config: object) -> PublicationResult | None:
    dirty_marker = _read_rclone_dirty_marker(context)
    if dirty_marker is not None:
        dirty_marker = _consume_rclone_recovery_confirmation(config, context, dirty_marker)
    snapshot = _load_or_bootstrap_state(context, config)
    pending = [
        transaction_id
        for transaction_id, transaction in snapshot["transactions"].items()
        if transaction["status"] == "pending"
    ]
    if len(pending) > 1:
        raise Model3DPipelineError("model3d state has more than one pending transaction")
    transaction_id = pending[0] if pending else _stage_transaction_id(context.staging_root)
    if (
        dirty_marker is not None
        and transaction_id is not None
        and dirty_marker["transaction_id"] != transaction_id
    ):
        raise Model3DPipelineError(
            "model3d rclone dirty marker transaction does not match the pending recovery transaction"
        )
    if transaction_id is None:
        preparing = context.staging_root / "preparing"
        if os.path.lexists(preparing):
            try:
                resume_model3d_transaction(
                    context.store,
                    context.staging_root,
                    "discard-incomplete-preparation",
                    target_digests=context.targets,
                    upload=_upload_callback(context),
                    authorized=True,
                )
            except Model3DPublicationError:
                if not os.path.lexists(preparing) and not os.path.lexists(
                    context.staging_root / "active"
                ):
                    if dirty_marker is not None:
                        _clear_rclone_dirty_marker(context, dirty_marker["attempt_id"])
                    return None
                raise
            raise Model3DPipelineError(
                "incomplete model3d preparation unexpectedly resumed without an intent"
            )
        if os.path.lexists(context.staging_root / "gc"):
            result = _resume_gc_only(context, snapshot)
            if dirty_marker is not None:
                _clear_rclone_dirty_marker(context, dirty_marker["attempt_id"])
            return result
        if dirty_marker is not None:
            _clear_rclone_dirty_marker(context, dirty_marker["attempt_id"])
        return None

    return _resume_transaction_with_rclone_guard(
        context,
        transaction_id,
        replacing_attempt_id=(dirty_marker["attempt_id"] if dirty_marker else None),
    )


def _recover_sync(config: object) -> PublicationResult | None:
    return _recover_sync_unlocked(config)


async def recover_model3d_publication(config: object) -> PublicationResult | None:
    """Recover or bootstrap before metadata fetch, including zero-download runs."""

    if not model3d_publication_enabled(config):
        return None
    return await _run_serialized_thread(_recover_sync, config)


def _generated_at() -> str:
    return datetime.now(UTC).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def _publish_sync(
    config: object,
    candidate: BundlePublication,
    evidence: EvidenceCollector | None = None,
) -> PublicationResult:
    context = _context(config)
    with context.store.publication_lease():
        if _read_rclone_dirty_marker(context) is not None:
            raise Model3DPipelineError(
                "model3d rclone recovery is dirty; run recovery with an explicit per-run "
                "orphan-process and remote-state confirmation before publishing"
            )
        _load_or_bootstrap_state(context, config)
        transaction_id = uuid.uuid4().hex
        marker = (
            _write_rclone_dirty_marker(context, transaction_id)
            if _rclone_binding_records(context)
            else None
        )
        try:
            result = _publish_candidate_in_context(
                context, candidate, transaction_id=transaction_id, evidence=evidence
            )
        except BaseException:
            raise
        else:
            if marker is not None:
                _clear_rclone_dirty_marker(context, marker["attempt_id"])
            return result


def _publish_candidate_in_context(
    context: _Context,
    candidate: BundlePublication,
    *,
    transaction_id: str | None = None,
    evidence: EvidenceCollector | None = None,
) -> PublicationResult:
    return publish_model3d_transaction(
        context.store,
        context.staging_root,
        transaction_id or uuid.uuid4().hex,
        [candidate],
        generated_at=_generated_at(),
        target_digests=context.targets,
        upload=_upload_callback(context),
        authorized=True,
        evidence=evidence,
    )


async def publish_model3d_candidate(
    config: object,
    candidate: BundlePublication,
    evidence: EvidenceCollector | None = None,
) -> PublicationResult:
    """Publish one producer candidate without blocking the pipeline event loop."""

    if not model3d_publication_enabled(config):
        raise Model3DPipelineError("model3d publication is not enabled")
    return await _run_serialized_thread(_publish_sync, config, candidate, evidence)


def _retained_inventory_keys(
    inventory: Mapping[str, Any], candidate: BundlePublication | None
) -> tuple[set[str], set[str], set[str], str | None]:
    retained = {MODEL_BUNDLE_INDEX_PATH.casefold()}
    historical_namespaces = set(inventory)
    incomplete_historical_namespaces: set[str] = set()
    candidate_namespace: str | None = None
    for bundle_path, record in inventory.items():
        if record["models"]:
            retained.add(model_bundle_file_path(bundle_path, MODEL_BUNDLE_MODEL_PATH).casefold())
            retained.add(model_bundle_manifest_path(bundle_path).casefold())
        for clip in record["animationClips"]:
            retained.add(model_bundle_file_path(bundle_path, clip["path"]).casefold())
        artifacts = record.get("artifacts")
        if isinstance(artifacts, list):
            retained.update(
                artifact["key"].casefold()
                for artifact in artifacts
                if isinstance(artifact, Mapping) and isinstance(artifact.get("key"), str)
            )
        else:
            incomplete_historical_namespaces.add(bundle_path)

    if candidate is not None:
        if not isinstance(candidate, BundlePublication):
            raise Model3DPipelineError("model3d candidate has an unsupported type")
        try:
            bundle_path = validate_manifest_path(candidate.bundle_path)
            for existing in historical_namespaces:
                if existing != bundle_path and _key_namespace_overlaps(existing, bundle_path):
                    raise Model3DPipelineError(
                        "candidate bundle namespace overlaps trusted history: "
                        f"{existing!r} and {bundle_path!r}"
                    )
            if _key_namespace_overlaps(MODEL_BUNDLE_INDEX_PATH, bundle_path):
                raise Model3DPipelineError(
                    "candidate bundle namespace conflicts with the fixed model3d index"
                )
            candidate_namespace = bundle_path
            if not isinstance(candidate.files, Mapping):
                raise Model3DPipelineError("candidate files must be a mapping")
            for relative_path in candidate.files:
                retained.add(model_bundle_file_path(bundle_path, relative_path).casefold())
            if candidate.manifest is not None:
                retained.add(model_bundle_manifest_path(bundle_path).casefold())
            for clip in candidate.animation_clips:
                if not isinstance(clip, Mapping) or not isinstance(clip.get("path"), str):
                    raise Model3DPipelineError("candidate animation clip metadata is malformed")
                retained.add(model_bundle_file_path(bundle_path, clip["path"]).casefold())
        except Model3DManifestError as exc:
            raise Model3DPipelineError(f"candidate has an unsafe retained key: {exc}") from exc
    return retained, historical_namespaces, incomplete_historical_namespaces, candidate_namespace


def _validate_model3d_legacy_upload(
    context: _Context,
    snapshot: dict[str, Any],
    extracted_root: str,
    exported_paths: list[Any],
    candidate: BundlePublication | None,
) -> list[tuple[Any, str]]:
    _validate_trusted_inventory(snapshot["inventory"], context.region)
    try:
        _root, sources = validate_upload_sources(exported_paths, AnyPath(extracted_root))
    except (OSError, TypeError, ValueError) as exc:
        raise Model3DPipelineError(f"cannot validate legacy upload keys: {exc}") from exc
    legacy_keys = {relative_key.casefold(): relative_key for _path, relative_key in sources}
    (
        retained,
        historical_namespaces,
        incomplete_historical_namespaces,
        candidate_namespace,
    ) = _retained_inventory_keys(snapshot["inventory"], candidate)
    retained_keys = {
        target.digest: {derive_remote_key(key, target.prefix).casefold() for key in retained}
        for target in context.target_by_digest.values()
    }
    for target in context.target_by_digest.values():
        for relative_key in legacy_keys.values():
            effective_key = derive_remote_key(relative_key, target.prefix).casefold()
            if effective_key in retained_keys[target.digest] or any(
                _key_namespace_overlaps(effective_key, key) for key in retained_keys[target.digest]
            ):
                raise Model3DPipelineError(
                    f"legacy upload key collides with a retained model3d key: {relative_key!r}"
                )
            for namespace in historical_namespaces:
                # An exact same-bundle update may have independent ordinary
                # outputs only when a complete artifact inventory proves the
                # new key is disjoint from every known historical resource.
                if namespace == candidate_namespace:
                    if namespace in incomplete_historical_namespaces and _key_namespace_overlaps(
                        relative_key, namespace
                    ):
                        raise Model3DPipelineError(
                            "legacy upload cannot enter a same-bundle historical namespace "
                            "without a complete artifact inventory: "
                            f"{relative_key!r}"
                        )
                    continue
                if _key_namespace_overlaps(relative_key, namespace):
                    raise Model3DPipelineError(
                        "legacy upload key overlaps a retained historical model3d namespace: "
                        f"{relative_key!r}"
                    )
            if candidate_namespace is not None and _key_namespace_overlaps(
                relative_key, candidate_namespace
            ):
                folded_key = relative_key.casefold().rstrip("/")
                folded_candidate = candidate_namespace.casefold().rstrip("/")
                if folded_key == folded_candidate or folded_candidate.startswith(f"{folded_key}/"):
                    raise Model3DPipelineError(
                        "legacy upload key is an ancestor of the candidate bundle namespace: "
                        f"{relative_key!r}"
                    )
    return sources


def _upload_model3d_legacy_sources(
    context: _Context,
    extracted_root: str,
    sources: list[tuple[Any, str]],
) -> None:
    """Write legacy outputs through the exact target bindings validated under lease."""

    if not sources:
        return
    root = AnyPath(extracted_root)
    for digest in context.targets:
        target = context.target_by_digest[digest]
        if target.rclone_writer is not None:
            for source, relative_key in sources:
                payload = Path(os.fspath(source)).read_bytes()
                _write_payload_to_target(target, relative_key, payload)
            continue
        asyncio.run(
            upload_to_storage_opendal(
                [AnyPath(os.fspath(source)) for source, _relative_key in sources],
                root,
                target.storage,
                max_concurrent_uploads=context.max_concurrent_uploads,
            )
        )


def _upload_legacy_and_publish_sync(
    config: object,
    extracted_root: str,
    exported_paths: list[Any],
    candidate: BundlePublication | None,
    evidence: EvidenceCollector | None = None,
) -> PublicationResult | None:
    context = _context(config)
    with context.store.publication_lease():
        _recover_context_with_lease(context, config)
        snapshot = _load_or_bootstrap_state(context, config)
        pending = [
            transaction_id
            for transaction_id, transaction in snapshot["transactions"].items()
            if transaction["status"] == "pending"
        ]
        if pending:
            raise Model3DPipelineError(
                "legacy upload refused because model3d publication recovery remains pending"
            )
        unresolved_stages = [
            name
            for name in ("active", "preparing", "gc")
            if os.path.lexists(context.staging_root / name)
        ]
        if unresolved_stages:
            raise Model3DPipelineError(
                "legacy upload refused because model3d staging recovery remains unresolved: "
                + ", ".join(unresolved_stages)
            )
        sources = _validate_model3d_legacy_upload(
            context, snapshot, extracted_root, exported_paths, candidate
        )
        transaction_id = uuid.uuid4().hex
        marker = (
            _write_rclone_dirty_marker(context, transaction_id)
            if _rclone_binding_records(context)
            else None
        )
        try:
            _upload_model3d_legacy_sources(context, extracted_root, sources)
            if candidate is None:
                result = None
            else:
                result = _publish_candidate_in_context(
                    context, candidate, transaction_id=transaction_id, evidence=evidence
                )
        except BaseException:
            # An exception can follow a remote partial write. Keep the durable
            # marker so a later process cannot automatically replay rclone.
            raise
        else:
            if marker is not None:
                _clear_rclone_dirty_marker(context, marker["attempt_id"])
            return result


async def upload_model3d_artifact(
    config: object,
    extracted_root: str,
    exported_paths: list[Any],
    candidate: BundlePublication | None,
    evidence: EvidenceCollector | None = None,
) -> PublicationResult | None:
    """Lease preflight, pinned legacy writes, and candidate commit as one attempt.

    ``evidence`` only covers the candidate's artifacts and their writes; the legacy uploads in
    the same attempt are outside it.
    """

    if not model3d_publication_enabled(config):
        raise Model3DPipelineError("model3d publication is not enabled")
    return await _run_serialized_thread(
        _upload_legacy_and_publish_sync,
        config,
        extracted_root,
        exported_paths,
        candidate,
        evidence,
    )


def require_proven_animation_coverage(result: Model3DProducerResult) -> BundlePublication | None:
    """Refuse to advance the full-history index when extraction coverage is unknown."""

    if not result.animation_clip_coverage_proven:
        candidate_detail = (
            " The absence of a model3d candidate is not proof that the bundle has no AnimationClip objects."
            if result.candidate is None
            else ""
        )
        raise Model3DPipelineError(
            "model3d publication refused because AnimationClip coverage is unproven: "
            f"{result.animation_clip_coverage_diagnostic}{candidate_detail}"
        )
    return result.candidate


__all__ = [
    "Model3DPipelineError",
    "model3d_publication_enabled",
    "publish_model3d_candidate",
    "recover_model3d_publication",
    "require_proven_animation_coverage",
    "run_model3d_worker",
    "upload_model3d_artifact",
    "validate_model3d_publication_targets",
]
