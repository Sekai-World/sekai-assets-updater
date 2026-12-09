"""Standalone exact-key rclone writer for an explicitly attested S3 namespace.

This module is deliberately not connected to the updater pipeline.  The owner
attestation below is a human declaration, not evidence that the rclone
configuration resolves to the declared physical namespace.  It records only a
direct S3 backend and an authority/container/prefix; crypt, union, alias, and
other wrapper backends are rejected.  The namespace digest excludes rclone
remote aliases, configuration contents, and credentials.

The S3 config whitelist pins static credentials, provider ``Other``, endpoint,
region, path-style addressing, and the exact encoding/bucket/directory-marker
options used by the command.  These are local argument/configuration checks;
they do not establish actual S3 service semantics or prove the human attestation.

Before calling this writer, the caller must pin the legacy execution context,
bootstrap and validate the complete historical model3d inventory, and hold its
own single-writer lock for the full publication/recovery operation.  This
writer has no cross-host lock, remote compare-and-swap, or rollback guarantee.
The caller must also provide a pre-created, persistent, owner-only temporary
root with no symlinks or untrusted writable ancestors.
The parent's local lock lease is not inherited by the child process (file
descriptors are closed); after a hard parent crash, the caller must externally
ensure any surviving rclone process has stopped, reconcile possible partial
remote writes before replay, and clean orphaned private temporary payload/config
files. Timeout, nonzero exit, and local cleanup failure can also occur after a
remote write has partly or fully succeeded, so the caller must treat them as
ambiguous and reconcile before replay.
Timeout and task cancellation kill and reap the local process group, but that
does not solve hard-crash recovery.
"""

from __future__ import annotations

import asyncio
import configparser
import hashlib
import ipaddress
import json
import math
import os
import re
import signal
import stat
import tempfile
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, NoReturn
from urllib.parse import urlsplit

__all__ = [
    "Model3DRcloneError",
    "OwnerNamespaceAttestation",
    "RcloneExecutionBinding",
    "RcloneExactKeyWriter",
    "ensure_non_overlapping_namespaces",
    "namespaces_overlap",
]

_DIGEST_RE = re.compile(r"[0-9a-f]{64}\Z")
_REMOTE_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
_CONTAINER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}\Z")
_REGION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,63}\Z")
_MAX_CONFIG_BYTES = 2 * 1024 * 1024
_MAX_BINARY_BYTES = 256 * 1024 * 1024
_MAX_PAYLOAD_BYTES = 512 * 1024 * 1024
_S3_ENCODING = "Slash,InvalidUtf8,Dot"
_S3_CONFIG_REQUIRED = frozenset(
    {
        "type",
        "provider",
        "env_auth",
        "access_key_id",
        "secret_access_key",
        "region",
        "endpoint",
        "encoding",
        "directory_markers",
        "no_check_bucket",
        "force_path_style",
    }
)
_S3_CONFIG_ALLOWED = _S3_CONFIG_REQUIRED | {"session_token"}
_DEFAULT_TIMEOUT_SECONDS = 60.0
_MIN_TIMEOUT_SECONDS = 0.05
_MAX_TIMEOUT_SECONDS = 300.0
_CLOUD_ENV_PREFIXES = (
    "ALIBABA_CLOUD_",
    "AWS_",
    "AZURE_",
    "BACKBLAZE_",
    "B2_",
    "CLOUD_",
    "CLOUDFLARE_",
    "COS_",
    "DIGITALOCEAN_",
    "DO_",
    "DO_SPACES_",
    "GCP_",
    "GCLOUD_",
    "GOOGLE_",
    "HETZNER_",
    "IBM_",
    "IBM_COS_",
    "LINODE_",
    "MINIO_",
    "OCI_",
    "ORACLE_",
    "OSS_",
    "OVH_",
    "R2_",
    "RACKSPACE_",
    "S3_",
    "SCW_",
    "STORJ_",
    "SWIFT_",
    "TENCENT_",
    "WASABI_",
)


class Model3DRcloneError(ValueError):
    """Raised when an exact-key rclone write cannot be proven safe to start."""


def _fail(message: str) -> NoReturn:
    raise Model3DRcloneError(message)


def _checked_text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        _fail(f"{field} must be a non-empty, trimmed string")
    try:
        value.encode("utf-8", "strict")
    except UnicodeError:
        _fail(f"{field} must be valid UTF-8 text")
    if any(
        unicodedata.category(character).startswith("C")
        or unicodedata.category(character) in {"Zl", "Zp"}
        for character in value
    ):
        _fail(f"{field} must not contain control characters")
    return value


def _validate_relative_path(value: object, field: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        _fail(f"{field} must be a string")
    if value == "" and allow_empty:
        return value
    try:
        value.encode("utf-8", "strict")
    except UnicodeError:
        _fail(f"{field} must be valid UTF-8 text")
    normalized = unicodedata.normalize("NFKC", value)
    if normalized.count("/") != value.count("/") or any(
        segment in {".", ".."} for segment in normalized.split("/")
    ):
        _fail(f"{field} contains a compatibility-normalized separator or traversal segment")
    if (
        not value
        or value.startswith("/")
        or value.endswith("/")
        or "//" in value
        or "\\" in value
        or ":" in value
        or "%" in value
        or any(
            unicodedata.category(character).startswith("C")
            or unicodedata.category(character) in {"Zl", "Zp"}
            for character in value
        )
        or any(character in normalized for character in ("\\", ":", "%"))
    ):
        _fail(f"{field} must be a canonical relative POSIX path")
    if any(segment in {"", ".", ".."} for segment in value.split("/")):
        _fail(f"{field} must not contain empty or traversal segments")
    return value


def _canonical_authority(value: object) -> str:
    authority = _checked_text(value, "authority")
    normalized = unicodedata.normalize("NFKC", authority)
    try:
        parsed = urlsplit(f"//{normalized}")
        port = parsed.port
    except ValueError:
        raise Model3DRcloneError("authority must be a canonical HTTPS endpoint authority") from None
    hostname = parsed.hostname
    if (
        not hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
        or "@" in parsed.netloc
        or (port is not None and port < 1)
    ):
        _fail("authority must be a canonical HTTPS endpoint authority")
    if ":" in hostname:
        try:
            canonical_host = f"[{ipaddress.IPv6Address(hostname).compressed.casefold()}]"
        except ipaddress.AddressValueError:
            _fail("authority must contain a valid host")
    else:
        canonical_host = hostname.casefold().rstrip(".")
        labels = canonical_host.split(".")
        if any(
            not label
            or len(label) > 63
            or re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?", label) is None
            for label in labels
        ):
            _fail("authority must contain a valid host")
    if port is not None and port != 443:
        canonical_host = f"{canonical_host}:{port}"
    return canonical_host


@dataclass(frozen=True, slots=True)
class OwnerNamespaceAttestation:
    """Owner-declared physical S3 namespace; not a verification of its truth.

    ``owner_attested=True`` is a deliberate caller assertion. ``authority``
    identifies the canonical physical HTTPS endpoint authority; ``container``
    is the exact S3 bucket name and ``prefix`` is the exact key prefix. The
    authority is canonicalized according to endpoint rules, but container and
    prefix retain their original spelling/codepoints for the destination and
    digest. Remote names and credentials are excluded from the digest.
    """

    authority: str
    container: str
    prefix: str
    backend: Literal["s3"]
    attested_by: str
    owner_attested: bool

    def __post_init__(self) -> None:
        canonical_authority = _canonical_authority(self.authority)
        container = _checked_text(self.container, "container")
        if _CONTAINER_RE.fullmatch(container) is None or ".." in container:
            _fail("container must be one unambiguous S3 bucket/container name")
        prefix = _validate_relative_path(self.prefix, "prefix", allow_empty=True)
        if self.backend != "s3":
            _fail("only the direct s3 backend is supported")
        _checked_text(self.attested_by, "attested_by")
        if self.owner_attested is not True:
            _fail("an explicit owner_attested=True declaration is required")
        object.__setattr__(self, "authority", canonical_authority)
        object.__setattr__(self, "container", container)
        object.__setattr__(self, "prefix", prefix)

    @property
    def digest(self) -> str:
        """Stable physical-scope digest, intentionally free of aliases/secrets."""

        payload = (
            '{"authority":'
            + _json_string(self.authority)
            + ',"backend":"s3","container":'
            + _json_string(self.container)
            + ',"prefix":'
            + _json_string(self.prefix)
            + ',"schema":"model3d.s3-owner-namespace.v1"}'
        ).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()


def _json_string(value: str) -> str:
    # All attestation fields have already been validated as UTF-8 text. JSON
    # escaping is still needed for quotes and backslashes in authority/prefix.
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _folded_prefix(value: str) -> tuple[str, ...]:
    normalized = unicodedata.normalize("NFKC", value).casefold()
    return tuple(part for part in normalized.split("/") if part)


def namespaces_overlap(left: OwnerNamespaceAttestation, right: OwnerNamespaceAttestation) -> bool:
    """Conservatively detect same or ancestor S3 namespace prefixes.

    Authority, bucket, and path comparisons are case-folded. This can report
    more overlap than a particular S3-compatible provider would, by design.
    It is a local validation helper, not a distributed lock or proof of target
    identity.
    """

    if not isinstance(left, OwnerNamespaceAttestation) or not isinstance(
        right, OwnerNamespaceAttestation
    ):
        raise TypeError("namespaces_overlap expects two owner namespace attestations")
    left_authority = unicodedata.normalize("NFKC", left.authority).casefold().rstrip(".")
    right_authority = unicodedata.normalize("NFKC", right.authority).casefold().rstrip(".")
    if (
        left.backend != right.backend
        or left_authority != right_authority
        or unicodedata.normalize("NFKC", left.container).casefold()
        != unicodedata.normalize("NFKC", right.container).casefold()
    ):
        return False
    left_prefix = _folded_prefix(left.prefix)
    right_prefix = _folded_prefix(right.prefix)
    common_length = min(len(left_prefix), len(right_prefix))
    return left_prefix[:common_length] == right_prefix[:common_length]


def ensure_non_overlapping_namespaces(
    attestations: Sequence[OwnerNamespaceAttestation],
) -> None:
    """Reject a multi-target set whose physical namespaces conservatively overlap.

    Distinct exact digests do not make case-folded or NFKC-equivalent S3
    prefixes safe to enroll as independent targets.
    """

    if isinstance(attestations, (str, bytes)) or not isinstance(attestations, Sequence):
        raise TypeError("attestations must be a sequence of owner namespace attestations")
    targets = tuple(attestations)
    if any(not isinstance(target, OwnerNamespaceAttestation) for target in targets):
        raise TypeError("every target must be an OwnerNamespaceAttestation")
    for index, left in enumerate(targets):
        for right in targets[index + 1 :]:
            if namespaces_overlap(left, right):
                _fail(
                    "multiple target namespaces overlap even though their exact identities differ"
                )


def _absolute_path(value: object, field: str) -> Path:
    if not isinstance(value, (str, os.PathLike)):
        _fail(f"{field} must be an absolute filesystem path")
    try:
        raw = os.fspath(value)
    except TypeError:
        _fail(f"{field} must be an absolute filesystem path")
    if not isinstance(raw, str) or not os.path.isabs(raw) or raw != os.path.normpath(raw):
        _fail(f"{field} must be an already-normalized absolute path")
    return Path(raw)


def _check_path_components(path: Path, *, trusted_binary: bool = False) -> None:
    absolute = Path(os.path.abspath(os.fspath(path)))
    current = Path(absolute.anchor)
    parts = absolute.parts[1:]
    for index, component in enumerate(parts):
        current /= component
        try:
            info = os.lstat(current)
        except OSError:
            _fail("a pinned local path is missing or cannot be inspected")
        if stat.S_ISLNK(info.st_mode):
            _fail("symlink components are not allowed in pinned local paths")
        is_final = index == len(parts) - 1
        if not is_final and not stat.S_ISDIR(info.st_mode):
            _fail("pinned local path contains a non-directory component")
        if not is_final and stat.S_IMODE(info.st_mode) & 0o022:
            _fail("pinned local path has a group/world-writable parent directory")
        if trusted_binary and info.st_uid not in {0, os.geteuid()}:
            _fail("rclone binary path contains a directory not owned by a trusted uid")


def _open_pinned_file(path: Path, *, config: bool) -> tuple[int, os.stat_result]:
    _check_path_components(path, trusted_binary=not config)
    descriptor: int | None = None
    try:
        before = os.lstat(path)
        if not stat.S_ISREG(before.st_mode):
            _fail("pinned local file must be a regular file")
        flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags)
        after = os.fstat(descriptor)
    except OSError:
        if descriptor is not None:
            os.close(descriptor)
        _fail("a pinned local file is missing or cannot be opened safely")
    if (
        not stat.S_ISREG(after.st_mode)
        or stat.S_ISLNK(before.st_mode)
        or (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino)
    ):
        os.close(descriptor)
        _fail("a pinned local file changed while it was being opened")
    mode = stat.S_IMODE(after.st_mode)
    if config:
        if after.st_uid != os.geteuid() or mode & 0o077 or mode & 0o7000:
            os.close(descriptor)
            _fail("rclone config must be a private, owner-owned regular file")
    elif mode & 0o022 or mode & 0o7000 or not mode & 0o111:
        os.close(descriptor)
        _fail("rclone binary has unsafe permissions or is not executable")
    elif after.st_uid not in {0, os.geteuid()}:
        os.close(descriptor)
        _fail("rclone binary must be owned by a trusted uid")
    return descriptor, after


def _read_config(path: Path, expected_digest: str) -> bytes:
    descriptor, info = _open_pinned_file(path, config=True)
    try:
        if info.st_size > _MAX_CONFIG_BYTES:
            _fail("rclone config exceeds the private config size limit")
        chunks: list[bytes] = []
        remaining = _MAX_CONFIG_BYTES + 1
        while remaining:
            chunk = os.read(descriptor, min(64 * 1024, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        content = b"".join(chunks)
    except OSError:
        _fail("rclone config cannot be read safely")
    finally:
        os.close(descriptor)
    if len(content) > _MAX_CONFIG_BYTES:
        _fail("rclone config exceeds the private config size limit")
    if hashlib.sha256(content).hexdigest() != expected_digest:
        _fail("rclone config content does not match its pinned SHA-256")
    return content


def _snapshot_binary(path: Path, expected_digest: str, directory: Path) -> Path:
    source_descriptor, source_info = _open_pinned_file(path, config=False)
    if source_info.st_size <= 0 or source_info.st_size > _MAX_BINARY_BYTES:
        os.close(source_descriptor)
        _fail("rclone binary exceeds the executable snapshot size limit")
    snapshot = directory / "rclone"
    target_descriptor: int | None = None
    source_digest = hashlib.sha256()
    total = 0
    try:
        target_descriptor = os.open(
            snapshot,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o700,
        )
        os.fchmod(target_descriptor, 0o700)
        while True:
            chunk = os.read(source_descriptor, 1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > _MAX_BINARY_BYTES:
                _fail("rclone binary exceeds the executable snapshot size limit")
            source_digest.update(chunk)
            view = memoryview(chunk)
            while view:
                written = os.write(target_descriptor, view)
                if written <= 0:
                    raise OSError("short executable snapshot write")
                view = view[written:]
    except OSError:
        _fail("rclone binary cannot be copied to a private executable snapshot")
    finally:
        os.close(source_descriptor)
        if target_descriptor is not None:
            os.close(target_descriptor)
    if total != source_info.st_size or source_digest.hexdigest() != expected_digest:
        _fail("rclone binary content does not match its pinned SHA-256")

    snapshot_descriptor, snapshot_info = _open_pinned_file(snapshot, config=False)
    snapshot_digest = hashlib.sha256()
    try:
        if snapshot_info.st_size != total or snapshot_info.st_size > _MAX_BINARY_BYTES:
            _fail("private executable snapshot size does not match the pinned binary")
        while chunk := os.read(snapshot_descriptor, 1024 * 1024):
            snapshot_digest.update(chunk)
    except OSError:
        _fail("private executable snapshot cannot be verified")
    finally:
        os.close(snapshot_descriptor)
    if snapshot_digest.hexdigest() != expected_digest:
        _fail("private executable snapshot hash does not match the pinned binary")
    return snapshot


def _check_digest(value: object, field: str) -> str:
    if not isinstance(value, str) or _DIGEST_RE.fullmatch(value) is None:
        _fail(f"{field} must be a lowercase SHA-256 digest")
    return value


@dataclass(frozen=True, slots=True)
class RcloneExecutionBinding:
    """Immutable binary/config/destination binding plus a caller-owned temp root.

    ``temp_root`` must already exist, be owner-only, and have no untrusted
    writable or symlink ancestors. It is checked on every write.
    """

    binary: str | os.PathLike[str]
    binary_sha256: str
    config: str | os.PathLike[str]
    config_sha256: str
    temp_root: str | os.PathLike[str]
    remote_name: str
    remote_base: str
    timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS

    def __post_init__(self) -> None:
        object.__setattr__(self, "binary", _absolute_path(self.binary, "binary"))
        object.__setattr__(self, "config", _absolute_path(self.config, "config"))
        object.__setattr__(self, "temp_root", _absolute_path(self.temp_root, "temp_root"))
        _check_digest(self.binary_sha256, "binary_sha256")
        _check_digest(self.config_sha256, "config_sha256")
        if (
            not isinstance(self.remote_name, str)
            or _REMOTE_NAME_RE.fullmatch(self.remote_name) is None
        ):
            _fail("remote_name must be one explicit rclone remote name")
        if not isinstance(self.remote_base, str):
            _fail("remote_base must be an explicit remote:container/prefix path")
        if isinstance(self.timeout_seconds, bool) or not isinstance(
            self.timeout_seconds, (int, float)
        ):
            _fail(
                f"timeout_seconds must be between {_MIN_TIMEOUT_SECONDS} and "
                f"{_MAX_TIMEOUT_SECONDS} seconds"
            )
        try:
            timeout_seconds = float(self.timeout_seconds)
        except (OverflowError, ValueError):
            _fail(
                f"timeout_seconds must be between {_MIN_TIMEOUT_SECONDS} and "
                f"{_MAX_TIMEOUT_SECONDS} seconds"
            )
        if (
            not math.isfinite(timeout_seconds)
            or not _MIN_TIMEOUT_SECONDS <= timeout_seconds <= _MAX_TIMEOUT_SECONDS
        ):
            _fail(
                f"timeout_seconds must be between {_MIN_TIMEOUT_SECONDS} and "
                f"{_MAX_TIMEOUT_SECONDS} seconds"
            )
        object.__setattr__(self, "timeout_seconds", timeout_seconds)


def _expected_remote_base(attestation: OwnerNamespaceAttestation, remote_name: str) -> str:
    base = f"{remote_name}:{attestation.container}"
    return f"{base}/{attestation.prefix}" if attestation.prefix else base


class _CaseSensitiveConfigParser(configparser.ConfigParser):
    def optionxform(self, optionstr: str) -> str:
        return optionstr


def _validate_config(
    content: bytes, remote_name: str, attestation: OwnerNamespaceAttestation
) -> None:
    try:
        text = content.decode("utf-8", "strict")
        parser = _CaseSensitiveConfigParser(interpolation=None, strict=True)
        parser.read_string(text)
    except (UnicodeError, configparser.Error, ValueError):
        raise Model3DRcloneError(
            "rclone config is not a valid, unambiguous direct-S3 configuration"
        ) from None
    if parser.defaults() or parser.sections() != [remote_name]:
        _fail("rclone config must contain exactly the explicitly bound remote")
    section = parser[remote_name]
    if section.get("type", "") != "s3":
        _fail("only a direct s3 rclone remote is supported; wrappers and aliases are rejected")
    options = set(section)
    if options - _S3_CONFIG_ALLOWED or not _S3_CONFIG_REQUIRED.issubset(options):
        _fail("rclone S3 config must use the reviewed minimal option allowlist")
    if section["provider"] != "Other":
        _fail("only the explicitly endpoint-bound S3 provider Other is supported")
    if section["env_auth"] != "false":
        _fail("rclone config must explicitly disable environment credential discovery")
    for field in ("access_key_id", "secret_access_key"):
        value = section[field]
        if not value or value != value.strip() or any(character.isspace() for character in value):
            _fail("rclone S3 config must use explicit static credentials")
    if "session_token" in section:
        token = section["session_token"]
        if not token or token != token.strip():
            _fail("configured S3 session token must be non-empty and trimmed")
    if _REGION_RE.fullmatch(section["region"]) is None:
        _fail("rclone S3 config must specify one explicit region")
    endpoint = section["endpoint"]
    if endpoint != endpoint.strip():
        _fail("rclone S3 endpoint must be a trimmed HTTPS origin")
    _checked_text(endpoint, "endpoint")
    try:
        parsed_endpoint = urlsplit(endpoint)
    except ValueError:
        raise Model3DRcloneError("rclone S3 endpoint must be a simple HTTPS origin") from None
    if (
        parsed_endpoint.scheme.casefold() != "https"
        or not parsed_endpoint.hostname
        or "@" in parsed_endpoint.netloc
        or parsed_endpoint.path not in {"", "/"}
        or parsed_endpoint.query
        or parsed_endpoint.fragment
    ):
        _fail("rclone S3 endpoint must be a simple HTTPS origin without credentials or path")
    endpoint_authority = _canonical_authority(parsed_endpoint.netloc)
    if endpoint_authority != attestation.authority:
        _fail("rclone endpoint authority does not match the owner-attested authority")
    if section["encoding"] != _S3_ENCODING:
        _fail("rclone S3 encoding must match the fixed, reviewed encoding")
    if section["directory_markers"] != "false":
        _fail("rclone S3 directory markers must be explicitly disabled")
    if section["no_check_bucket"] != "true":
        _fail("rclone S3 bucket checking/creation must be explicitly disabled")
    if section["force_path_style"] != "true":
        _fail("rclone S3 path-style addressing must be explicitly enabled")


def _reject_ambient_credentials() -> None:
    names = {
        name
        for name in os.environ
        if name.upper().startswith("RCLONE_") or name.upper().startswith(_CLOUD_ENV_PREFIXES)
    }
    if names:
        _fail("ambient rclone/cloud credential environment is present; refusing to inherit it")


def _write_private_file(directory: Path, filename: str, payload: bytes) -> Path:
    path = directory / filename
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            view = memoryview(payload)
            while view:
                written = os.write(descriptor, view)
                if written <= 0:
                    raise OSError("short write")
                view = view[written:]
        finally:
            os.close(descriptor)
    except OSError:
        _fail("cannot create the private temporary rclone source")
    return path


def _validate_private_temp_root(path: Path) -> None:
    absolute = Path(os.path.abspath(os.fspath(path)))
    current = Path(absolute.anchor)
    parts = absolute.parts[1:]
    if not parts:
        _fail("caller-provided private temp root must not be the filesystem root")
    for index, component in enumerate(parts):
        current /= component
        try:
            info = os.lstat(current)
        except OSError:
            _fail("caller-provided private temp root is missing or cannot be inspected")
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            _fail("caller-provided private temp root must have only real directory components")
        if info.st_uid not in {0, os.geteuid()} or stat.S_IMODE(info.st_mode) & 0o022:
            _fail("caller-provided private temp root has an untrusted writable ancestor")
        if index == len(parts) - 1 and (
            info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) & 0o077
            or stat.S_IMODE(info.st_mode) & 0o700 != 0o700
            or stat.S_IMODE(info.st_mode) & 0o7000
        ):
            _fail("caller-provided private temp root must be owner-only and writable")


def _make_private_directory(temp_root: Path) -> Path:
    _validate_private_temp_root(temp_root)
    try:
        directory = Path(tempfile.mkdtemp(prefix="model3d-rclone-", dir=temp_root))
        info = os.lstat(directory)
    except OSError:
        _fail("cannot create a private temporary rclone source directory")
    if (
        not stat.S_ISDIR(info.st_mode)
        or stat.S_ISLNK(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) & 0o077
    ):
        try:
            directory.rmdir()
        except OSError:
            pass
        _fail("temporary rclone source directory is not private")
    return directory


def _cleanup_private_source(directory: Path) -> None:
    try:
        (directory / "payload.bin").unlink(missing_ok=True)
        (directory / "rclone.conf").unlink(missing_ok=True)
        (directory / "rclone").unlink(missing_ok=True)
        directory.rmdir()
    except OSError:
        _fail("cannot remove the private temporary rclone source")


async def _kill_and_reap(process: asyncio.subprocess.Process) -> bool:
    """Kill the isolated process group, reap its leader, and report new cancel."""

    try:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGKILL)
        else:  # pragma: no cover - this project runs on POSIX/macOS
            process.kill()
    except ProcessLookupError:
        pass
    except OSError:
        try:
            process.kill()
        except ProcessLookupError:
            pass

    reaper = asyncio.create_task(process.wait())
    cancelled_during_reap = False
    while not reaper.done():
        try:
            await asyncio.shield(reaper)
        except asyncio.CancelledError:  # NOSONAR - deferred until reaped; callers re-raise
            cancelled_during_reap = True
    # Retrieve any exception raised by wait rather than leaving an unobserved task.
    reaper.result()
    return cancelled_during_reap


async def _spawn_rclone(command: tuple[str, ...]) -> asyncio.subprocess.Process:
    """Acquire a process even if cancellation races subprocess creation."""

    spawn = asyncio.create_task(
        asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            env={},
            close_fds=True,
            start_new_session=True,
        )
    )
    try:
        return await asyncio.shield(spawn)
    except asyncio.CancelledError:
        while not spawn.done():
            try:
                await asyncio.shield(spawn)
            except asyncio.CancelledError:  # NOSONAR - deferred, re-raised below
                continue
            except (OSError, ValueError):
                break
        if spawn.done() and not spawn.cancelled() and spawn.exception() is None:
            await _kill_and_reap(spawn.result())
        raise


@dataclass(frozen=True, slots=True)
class RcloneExactKeyWriter:
    """Issue only one fixed, shell-less ``rclone copyto`` per exact relative key."""

    attestation: OwnerNamespaceAttestation
    binding: RcloneExecutionBinding

    def __post_init__(self) -> None:
        if not isinstance(self.attestation, OwnerNamespaceAttestation):
            raise TypeError("attestation must be an OwnerNamespaceAttestation")
        if not isinstance(self.binding, RcloneExecutionBinding):
            raise TypeError("binding must be an RcloneExecutionBinding")
        if self.binding.remote_base != _expected_remote_base(
            self.attestation, self.binding.remote_name
        ):
            _fail("remote_base does not exactly match the attested container and prefix")

    @property
    def target_digest(self) -> str:
        """Return only the physical namespace attestation digest."""

        return self.attestation.digest

    async def write(self, key: str, payload: bytes) -> None:
        """Overwrite exactly ``remote_base/key`` with the supplied complete bytes."""

        _validate_relative_path(key, "key")
        full_key = f"{self.attestation.prefix}/{key}" if self.attestation.prefix else key
        if len(full_key.encode("utf-8")) > 1024:
            _fail("exact S3 object key exceeds the 1024-byte key limit")
        if not isinstance(payload, bytes):
            _fail("payload must be bytes")
        if len(payload) > _MAX_PAYLOAD_BYTES:
            _fail("payload exceeds the exact-key writer size limit")
        if os.name != "posix":
            _fail("the exact-key writer requires POSIX process-group termination")

        _reject_ambient_credentials()
        _validate_private_temp_root(Path(self.binding.temp_root))
        config_content = _read_config(Path(self.binding.config), self.binding.config_sha256)
        _validate_config(config_content, self.binding.remote_name, self.attestation)

        source_directory = _make_private_directory(Path(self.binding.temp_root))
        try:
            binary_snapshot = _snapshot_binary(
                Path(self.binding.binary), self.binding.binary_sha256, source_directory
            )
            source_path = _write_private_file(source_directory, "payload.bin", payload)
            config_snapshot = _write_private_file(source_directory, "rclone.conf", config_content)
            destination = f"{self.binding.remote_base}/{key}"
            # create_subprocess_exec never invokes a shell. No caller-provided
            # arguments are accepted; --ignore-times is fixed to overwrite even
            # equal-size objects. All streams are discarded to prevent secrets
            # from entering logs, exceptions, or captured output.
            command = (
                os.fspath(binary_snapshot),
                "--config",
                os.fspath(config_snapshot),
                "--ask-password=false",
                "--s3-no-check-bucket=true",
                "--s3-directory-markers=false",
                "--s3-force-path-style=true",
                f"--s3-encoding={_S3_ENCODING}",
                "copyto",
                "--ignore-times",
                "--",
                os.fspath(source_path),
                destination,
            )
            try:
                process = await _spawn_rclone(command)
            except (OSError, ValueError):
                _fail("cannot start the pinned rclone process")

            try:
                await asyncio.wait_for(process.wait(), timeout=self.binding.timeout_seconds)
            except TimeoutError:
                cancelled_during_reap = await _kill_and_reap(process)
                if cancelled_during_reap:
                    raise asyncio.CancelledError from None
                _fail("rclone exact-key write timed out")
            except asyncio.CancelledError:
                await _kill_and_reap(process)
                raise
            if process.returncode != 0:
                _fail(f"rclone exact-key write failed with exit status {process.returncode}")
        finally:
            _cleanup_private_source(source_directory)
