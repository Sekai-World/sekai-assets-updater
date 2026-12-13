"""Evidence records for the opt-in model3d evidence path (Issue #100, step 4).

This module is pure: it neither loads Unity data nor changes extraction, publication or the
coverage gate. It defines the evidence document, a strict validator, a collector that computes
every output digest from the bytes it is handed (capture sites hand over a ``Digest`` taken in
the scope of their own write), a verifying wrapper for a writer callback, and a pinned,
digest-checked file read. See ``docs/MODEL3D_EVIDENCE_PATH_DESIGN.md``.

The evidence says only that recorded bytes, object rows and writer calls are consistent with
each other. It never claims that a bundle, an object set or the AnimationClip set is complete,
and a document that sets ``coverage.proven`` is invalid.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, NoReturn

EVIDENCE_SCHEMA: Final = "sekai.model3d.evidence/1"
ORIGIN_EXTRACTION_READ: Final = "extraction_read"
ENTRY_SERIALIZED_FILE: Final = "serialized_file"
ENTRY_RESOURCE: Final = "resource"
BINDING_PAYLOAD_IDENTICAL: Final = "payload_identical"
BINDING_BYTES_ONLY: Final = "bytes_only"
BINDING_DERIVED: Final = "derived"
DIGEST_ORIGIN_POST_WRITE_READ: Final = "post_write_read"
ROLE_DATA: Final = "data"
ROLE_MANIFEST: Final = "manifest"
ROLE_INDEX: Final = "index"
OUTCOME_RETURNED: Final = "returned"
OUTCOME_RAISED: Final = "raised"
# Mirrors the loader's hard snapshot ceiling (512 MiB).
MAXIMUM_SNAPSHOT_BYTES: Final = 512 * 1024 * 1024

LIMITS: Final[tuple[str, ...]] = (
    "The entry mapping is a position, not an identity or a completeness statement.",
    "Native TypeTree JSON is not the final payload; the transform is recorded, not proven "
    "equivalent.",
    "Entry paths, names and payload hashes are not identities; duplicates are separate rows.",
    "Resources are not resolved to the serialized files that reference them.",
    "Serialized externals and AssetBundle.dependencies are not interpreted.",
    "The bundle, any object set and the AnimationClip set are not claimed complete.",
    "Budget figures are logical reservations, not process memory.",
    "A write receipt is not remote durability.",
    "bytes_only artifacts have no object binding and a post-hoc digest.",
    "A derived output's inputs name only outputs of this attempt; the full-history index also "
    "depends on the historical inventory, which is not recorded here.",
    "An object row with no payload_identical output was digested when it was written and is not "
    "read back at publication.",
)

_HEX = frozenset("0123456789abcdef")
_ORIGINS = frozenset({ORIGIN_EXTRACTION_READ})
_ENTRY_KINDS = frozenset({ENTRY_SERIALIZED_FILE, ENTRY_RESOURCE})
_ROLES = frozenset({ROLE_DATA, ROLE_MANIFEST, ROLE_INDEX})
_BINDINGS = frozenset({BINDING_PAYLOAD_IDENTICAL, BINDING_BYTES_ONLY, BINDING_DERIVED})
# The JSON TypeTree objects that get object rows, by Unity class id.
_OBJECT_TYPE_BY_CLASS: Final = {1: "GameObject", 21: "Material", 74: "AnimationClip", 90: "Avatar"}
_OUTCOMES = frozenset({OUTCOME_RETURNED, OUTCOME_RAISED})
_MAX_PATH_BYTES = 4096
_READ_CHUNK_BYTES = 1024 * 1024
_TOP_KEYS = frozenset(
    {"schema", "snapshot", "entries", "objects", "outputs", "writes", "coverage", "limits"}
)
_SNAPSHOT_KEYS = frozenset({"sha256", "size", "origin", "observed", "loader", "unity_version"})
_OBSERVED_KEYS = frozenset({"st_size", "st_mtime_ns", "st_dev", "st_ino"})
_LOADER_KEYS = frozenset({"name", "version", "budget", "usage"})
_ENTRY_KEYS = frozenset({"entry_ordinal", "entry_size", "kind", "file_index", "resource_index"})
_OBJECT_KEYS = frozenset(
    {
        "row",
        "path",
        "entry_ordinal",
        "file_index",
        "path_id",
        "class_id",
        "unity_type",
        "native_json",
        "transform",
        "payload",
    }
)
_OUTPUT_KEYS = frozenset(
    {"key", "role", "size", "sha256", "binding", "sources", "inputs", "digest_origin"}
)
_WRITE_KEYS = frozenset({"order", "target_digest", "key", "sha256", "size", "outcome"})


class Model3DEvidenceError(ValueError):
    """Raised when evidence cannot be recorded, verified or trusted."""


def _fail(message: str) -> NoReturn:
    raise Model3DEvidenceError(message)


def sha256_hex(data: bytes) -> str:
    """Return the lowercase SHA-256 of ``data``."""

    return hashlib.sha256(data).hexdigest()


def canonical_json(document: object) -> bytes:
    """Serialize ``document`` as sorted, compact, NaN-free UTF-8 JSON."""

    try:
        return json.dumps(
            document,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise Model3DEvidenceError(f"evidence is not serializable JSON: {exc}") from exc


def evidence_sha256(document: object) -> str:
    """Return the digest consumers compute over the canonical document bytes."""

    return sha256_hex(canonical_json(document))


@dataclass(frozen=True, slots=True)
class Digest:
    """SHA-256 and byte length of one byte string.

    Capture sites compute it from the very bytes they write, in the same scope as the write, so
    that large payloads need not be kept alive until the evidence is assembled.
    """

    sha256: str
    size: int

    def __post_init__(self) -> None:
        _digest(self.sha256, "sha256")
        _int(self.size, "size")

    @classmethod
    def of(cls, data: bytes) -> Digest:
        if not isinstance(data, bytes):
            _fail("a digest can only be taken of bytes")
        return cls(sha256_hex(data), len(data))


def _is_int(value: object, *, minimum: int | None = 0) -> bool:
    # ``type(...) is int`` also excludes ``bool`` and every other ``int`` subclass.
    return isinstance(value, int) and type(value) is int and (minimum is None or value >= minimum)


def _int(value: object, field: str, *, minimum: int | None = 0) -> int:
    if not isinstance(value, int) or not _is_int(value, minimum=minimum):
        _fail(f"{field} must be an integer" + (f" >= {minimum}" if minimum is not None else ""))
    return value


def _text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value or "\x00" in value:
        _fail(f"{field} must be a non-empty string")
    return value


def _digest(value: object, field: str) -> str:
    if not isinstance(value, str) or len(value) != 64 or not _HEX.issuperset(value):
        _fail(f"{field} must be a lowercase SHA-256 digest")
    return value


def _safe_relative(value: object, field: str) -> str:
    text = _text(value, field)
    if len(text.encode("utf-8", "surrogatepass")) > _MAX_PATH_BYTES or "\\" in text:
        _fail(f"{field} must be a bounded POSIX relative path")
    if text.startswith("/") or any(part in {"", ".", ".."} for part in text.split("/")):
        _fail(f"{field} must be a safe relative path: {text!r}")
    return text


def _exact_keys(value: object, keys: frozenset[str], field: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping) or not all(isinstance(key, str) for key in value):
        _fail(f"{field} must be an object")
    if set(value) != keys:
        _fail(f"{field} has missing or unknown fields")
    return value


def _list(value: object, field: str) -> list[Any]:
    if not isinstance(value, list):
        _fail(f"{field} must be an array")
    return value


def _int_mapping(value: object, field: str) -> dict[str, int]:
    if not isinstance(value, Mapping) or not value:
        _fail(f"{field} must be a non-empty object")
    result: dict[str, int] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not key:
            _fail(f"{field} keys must be non-empty strings")
        result[key] = _int(item, f"{field}.{key}")
    return result


def _digest_and_size(value: object, field: str) -> tuple[str, int]:
    record = _exact_keys(value, frozenset({"sha256", "size"}), field)
    return _digest(record["sha256"], f"{field}.sha256"), _int(record["size"], f"{field}.size")


def _check_serialized_entry(
    entry: Mapping[str, Any], field: str, index: int, by_file: dict[int, int]
) -> None:
    file_index = _int(entry["file_index"], f"{field}.file_index")
    if entry["resource_index"] is not None:
        _fail(f"{field}.resource_index must be null for a serialized file")
    if file_index in by_file:
        _fail(f"{field}.file_index repeats {file_index}")
    by_file[file_index] = index


def _check_resource_entry(entry: Mapping[str, Any], field: str, resources: set[int]) -> None:
    resource_index = _int(entry["resource_index"], f"{field}.resource_index")
    if entry["file_index"] is not None:
        _fail(f"{field}.file_index must be null for a resource")
    if resource_index in resources:
        _fail(f"{field}.resource_index repeats {resource_index}")
    resources.add(resource_index)


def _entry_index(entries: list[Any]) -> dict[int, int]:
    """Validate the entry table and return ``file_index -> entry_ordinal``."""

    by_file: dict[int, int] = {}
    resources: set[int] = set()
    for index, raw in enumerate(entries):
        field = f"entries[{index}]"
        entry = _exact_keys(raw, _ENTRY_KEYS, field)
        if _int(entry["entry_ordinal"], f"{field}.entry_ordinal") != index:
            _fail(f"{field}.entry_ordinal must equal its position")
        _int(entry["entry_size"], f"{field}.entry_size")
        kind = entry["kind"]
        if kind == ENTRY_SERIALIZED_FILE:
            _check_serialized_entry(entry, field, index, by_file)
        elif kind == ENTRY_RESOURCE:
            _check_resource_entry(entry, field, resources)
        else:
            _fail(f"{field}.kind is not a known entry kind")
    return by_file


def _validate_snapshot(value: object) -> None:
    snapshot = _exact_keys(value, _SNAPSHOT_KEYS, "snapshot")
    _digest(snapshot["sha256"], "snapshot.sha256")
    size = _int(snapshot["size"], "snapshot.size")
    if snapshot["origin"] not in _ORIGINS:
        _fail("snapshot.origin is not a supported digest origin")
    observed = _exact_keys(snapshot["observed"], _OBSERVED_KEYS, "snapshot.observed")
    for key in _OBSERVED_KEYS:
        _int(observed[key], f"snapshot.observed.{key}")
    if observed["st_size"] != size:
        _fail("snapshot.observed.st_size must equal snapshot.size")
    loader = _exact_keys(snapshot["loader"], _LOADER_KEYS, "snapshot.loader")
    _text(loader["name"], "snapshot.loader.name")
    _text(loader["version"], "snapshot.loader.version")
    _int_mapping(loader["budget"], "snapshot.loader.budget")
    _int_mapping(loader["usage"], "snapshot.loader.usage")
    _text(snapshot["unity_version"], "snapshot.unity_version")


def _check_object_type(class_id: int, unity_type: str, field: str) -> None:
    if _OBJECT_TYPE_BY_CLASS.get(class_id) != unity_type:
        _fail(f"{field} class {class_id} is not the evidence-eligible type {unity_type!r}")


def _check_role_binding(role: object, binding: object, field: str) -> None:
    """Data files are bound to an object or to bytes; manifests and the index are derived."""

    if (role == ROLE_DATA) == (binding == BINDING_DERIVED):
        _fail(f"{field} role {role!r} does not fit binding {binding!r}")


def _validate_objects(objects: list[Any], by_file: dict[int, int]) -> list[tuple[str, int, str]]:
    """Validate object rows; return each row's ``(payload sha256, payload size, path)``."""

    paths: set[str] = set()
    identities: set[tuple[int, int]] = set()
    payloads: list[tuple[str, int, str]] = []
    for index, raw in enumerate(objects):
        field = f"objects[{index}]"
        row = _exact_keys(raw, _OBJECT_KEYS, field)
        if _int(row["row"], f"{field}.row") != index:
            _fail(f"{field}.row must equal its position")
        path = _safe_relative(row["path"], f"{field}.path")
        if path in paths:
            _fail(f"{field}.path repeats {path!r}")
        paths.add(path)
        ordinal = _int(row["entry_ordinal"], f"{field}.entry_ordinal")
        file_index = _int(row["file_index"], f"{field}.file_index")
        if by_file.get(file_index) != ordinal:
            _fail(f"{field} does not map file_index {file_index} to entry {ordinal}")
        path_id = _int(row["path_id"], f"{field}.path_id", minimum=None)
        if (file_index, path_id) in identities:
            _fail(f"{field} repeats object identity ({file_index}, {path_id})")
        identities.add((file_index, path_id))
        _check_object_type(
            _int(row["class_id"], f"{field}.class_id"),
            _text(row["unity_type"], f"{field}.unity_type"),
            field,
        )
        _digest_and_size(row["native_json"], f"{field}.native_json")
        transform = _exact_keys(
            row["transform"], frozenset({"id", "version"}), f"{field}.transform"
        )
        _text(transform["id"], f"{field}.transform.id")
        _text(transform["version"], f"{field}.transform.version")
        payload_digest, payload_size = _digest_and_size(row["payload"], f"{field}.payload")
        payloads.append((payload_digest, payload_size, path))
    return payloads


class _OutputRules:
    """What the output rows validated so far imply for the rows after them."""

    def __init__(self, payloads: list[tuple[str, int, str]]) -> None:
        self.payloads = payloads
        self.used_rows: set[int] = set()
        self.by_key: dict[str, tuple[str, int]] = {}


def _output_lists(output: Mapping[str, Any], field: str) -> tuple[list[Any], list[Any]]:
    return (
        _list(output["sources"], f"{field}.sources"),
        _list(output["inputs"], f"{field}.inputs"),
    )


def _check_payload_identical_output(
    output: Mapping[str, Any],
    field: str,
    key: str,
    fingerprint: tuple[str, int],
    rules: _OutputRules,
) -> None:
    sources, inputs = _output_lists(output, field)
    if len(sources) != 1 or inputs or output["digest_origin"] is not None:
        _fail(f"{field} must have exactly one source and no inputs or digest origin")
    row = _int(sources[0], f"{field}.sources[0]")
    if row >= len(rules.payloads) or row in rules.used_rows:
        _fail(f"{field}.sources[0] is out of range or already bound")
    row_digest, row_size, row_path = rules.payloads[row]
    if (row_digest, row_size) != fingerprint:
        _fail(f"{field} bytes differ from object row {row}'s payload")
    if row_path != key:
        _fail(f"{field}.key must be the path of its source object row {row}")
    rules.used_rows.add(row)


def _check_bytes_only_output(output: Mapping[str, Any], field: str) -> None:
    sources, inputs = _output_lists(output, field)
    if sources or inputs or output["digest_origin"] != DIGEST_ORIGIN_POST_WRITE_READ:
        _fail(f"{field} must have no sources or inputs and a post-write digest origin")


def _check_derived_output(output: Mapping[str, Any], field: str, earlier: set[str]) -> None:
    sources, inputs = _output_lists(output, field)
    if sources or output["digest_origin"] is not None:
        _fail(f"{field} must have no object sources and no digest origin")
    if len(set(inputs)) != len(inputs):
        _fail(f"{field}.inputs repeats a key")
    if not all(isinstance(item, str) and item in earlier for item in inputs):
        _fail(f"{field}.inputs must name earlier output keys")


def _check_output_binding(
    output: Mapping[str, Any],
    field: str,
    key: str,
    fingerprint: tuple[str, int],
    rules: _OutputRules,
) -> None:
    binding = output["binding"]
    if binding == BINDING_PAYLOAD_IDENTICAL:
        _check_payload_identical_output(output, field, key, fingerprint, rules)
    elif binding == BINDING_BYTES_ONLY:
        _check_bytes_only_output(output, field)
    elif binding == BINDING_DERIVED:
        _check_derived_output(output, field, set(rules.by_key))
    else:
        _fail(f"{field}.binding is not a known binding")


def _validate_outputs(
    outputs: list[Any], payloads: list[tuple[str, int, str]]
) -> dict[str, tuple[str, int]]:
    """Validate output rows; return ``key -> (sha256, size)``."""

    rules = _OutputRules(payloads)
    folded: set[str] = set()
    index_seen = False
    for index, raw in enumerate(outputs):
        field = f"outputs[{index}]"
        output = _exact_keys(raw, _OUTPUT_KEYS, field)
        key = _safe_relative(output["key"], f"{field}.key")
        if key.casefold() in folded:
            _fail(f"{field}.key collides case-insensitively with an earlier key: {key!r}")
        folded.add(key.casefold())
        if output["role"] not in _ROLES:
            _fail(f"{field}.role is not a known role")
        fingerprint = (
            _digest(output["sha256"], f"{field}.sha256"),
            _int(output["size"], f"{field}.size"),
        )
        _output_lists(output, field)
        _check_role_binding(output["role"], output["binding"], field)
        if output["role"] == ROLE_INDEX:
            if index_seen or output["binding"] != BINDING_DERIVED:
                _fail(f"{field} must be the only index output and must be derived")
            index_seen = True
        _check_output_binding(output, field, key, fingerprint, rules)
        rules.by_key[key] = fingerprint
    return rules.by_key


def _validate_writes(writes: list[Any], by_key: dict[str, tuple[str, int]]) -> None:
    for index, raw in enumerate(writes):
        field = f"writes[{index}]"
        write = _exact_keys(raw, _WRITE_KEYS, field)
        if _int(write["order"], f"{field}.order") != index:
            _fail(f"{field}.order must equal its position")
        _digest(write["target_digest"], f"{field}.target_digest")
        key = write["key"]
        if not isinstance(key, str) or key not in by_key:
            _fail(f"{field}.key does not name an output")
        if by_key[key] != (
            _digest(write["sha256"], f"{field}.sha256"),
            _int(write["size"], f"{field}.size"),
        ):
            _fail(f"{field} differs from its output's digest or size")
        if write["outcome"] not in _OUTCOMES:
            _fail(f"{field}.outcome is not a known outcome")


def validate_evidence_document(document: object) -> None:
    """Check ``document`` against every document-checkable invariant, or raise."""

    doc = _exact_keys(document, _TOP_KEYS, "evidence")
    if doc["schema"] != EVIDENCE_SCHEMA:
        _fail("evidence.schema is not supported")
    _validate_snapshot(doc["snapshot"])
    entries = _list(doc["entries"], "entries")
    by_file = _entry_index(entries)
    payloads = _validate_objects(_list(doc["objects"], "objects"), by_file)
    by_key = _validate_outputs(_list(doc["outputs"], "outputs"), payloads)
    _validate_writes(_list(doc["writes"], "writes"), by_key)
    coverage = _exact_keys(doc["coverage"], frozenset({"proven"}), "coverage")
    if coverage["proven"] is not False:
        _fail("coverage.proven must be false: evidence never proves completeness")
    if doc["limits"] != list(LIMITS):
        _fail("evidence.limits must carry the fixed non-claims")
    canonical_json(doc)


@dataclass(frozen=True, slots=True)
class FileObservation:
    """Tripwire data about a file at read time. It is not an identity."""

    st_size: int
    st_mtime_ns: int
    st_dev: int
    st_ino: int

    def to_document(self) -> dict[str, int]:
        return {
            "st_size": self.st_size,
            "st_mtime_ns": self.st_mtime_ns,
            "st_dev": self.st_dev,
            "st_ino": self.st_ino,
        }


@dataclass(frozen=True, slots=True)
class PinnedRead:
    """Bytes read through one descriptor, with their digest and the tripwire data."""

    data: bytes
    sha256: str
    observation: FileObservation


def _observe(info: os.stat_result) -> FileObservation:
    return FileObservation(info.st_size, info.st_mtime_ns, info.st_dev, info.st_ino)


def _read_regular(descriptor: int, maximum_bytes: int) -> PinnedRead:
    before = os.fstat(descriptor)
    if not stat.S_ISREG(before.st_mode):
        _fail("pinned read target must be a regular file")
    if before.st_size > maximum_bytes:
        _fail(f"pinned read target has {before.st_size} bytes; the limit is {maximum_bytes}")
    chunks: list[bytes] = []
    remaining = before.st_size
    while remaining:
        chunk = os.read(descriptor, min(remaining, _READ_CHUNK_BYTES))
        if not chunk:
            _fail("pinned read target shrank while it was being read")
        chunks.append(chunk)
        remaining -= len(chunk)
    if os.read(descriptor, 1):
        _fail("pinned read target grew while it was being read")
    after = os.fstat(descriptor)
    if _observe(before) != _observe(after):
        _fail("pinned read target changed while it was being read")
    data = b"".join(chunks)
    return PinnedRead(data, sha256_hex(data), _observe(before))


def read_pinned_file(
    root: str | os.PathLike[str],
    relative: str,
    *,
    maximum_bytes: int = MAXIMUM_SNAPSHOT_BYTES,
    expected_sha256: str | None = None,
    expected_size: int | None = None,
) -> PinnedRead:
    """Read one regular file below ``root`` through a single descriptor.

    Every component below ``root`` is opened relative to its parent with ``O_NOFOLLOW``, so no
    path is resolved twice and a symlink in or at the end of ``relative`` is refused. ``root``
    itself must not be a symlink; validating its ancestors is the caller's job. The read must
    reach EOF exactly at the size reported by ``fstat`` and the file's stat tuple must be
    unchanged afterwards; those are tripwires, and ``expected_sha256`` / ``expected_size`` are
    what is actually trusted.
    """

    root_text = os.fspath(root)
    if not isinstance(root_text, str) or not os.path.isabs(root_text):
        _fail("pinned read root must be an absolute path")
    parts = _safe_relative(relative, "relative").split("/")
    extra = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | extra
    directory: int | None = None
    descriptor: int | None = None
    try:
        directory = os.open(root_text, directory_flags)
        for part in parts[:-1]:
            child = os.open(part, directory_flags, dir_fd=directory)
            os.close(directory)
            directory = child
        # O_NONBLOCK keeps a FIFO from hanging the open; the descriptor is checked below.
        descriptor = os.open(
            parts[-1], os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | extra, dir_fd=directory
        )
        result = _read_regular(descriptor, maximum_bytes)
    except OSError as exc:
        raise Model3DEvidenceError(f"cannot read pinned file {relative!r}: {exc}") from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if directory is not None:
            os.close(directory)
    if expected_size is not None and len(result.data) != expected_size:
        _fail(f"pinned file {relative!r} has {len(result.data)} bytes, expected {expected_size}")
    if expected_sha256 is not None and result.sha256 != _digest(expected_sha256, "expected_sha256"):
        _fail(f"pinned file {relative!r} does not match its recorded digest")
    return result


@dataclass(frozen=True, slots=True)
class EntryRecord:
    """One root entry-table row exactly as the real loader reported it."""

    entry_ordinal: int
    entry_size: int
    kind: str
    file_index: int | None = None
    resource_index: int | None = None

    def to_document(self) -> dict[str, Any]:
        return {
            "entry_ordinal": self.entry_ordinal,
            "entry_size": self.entry_size,
            "kind": self.kind,
            "file_index": self.file_index,
            "resource_index": self.resource_index,
        }


@dataclass(frozen=True, slots=True)
class SnapshotRecord:
    """The verified input snapshot and the loader that parsed it."""

    sha256: str
    size: int
    origin: str
    observation: FileObservation
    loader_name: str
    loader_version: str
    budget: Mapping[str, int]
    usage: Mapping[str, int]
    unity_version: str

    def to_document(self) -> dict[str, Any]:
        return {
            "sha256": self.sha256,
            "size": self.size,
            "origin": self.origin,
            "observed": self.observation.to_document(),
            "loader": {
                "name": self.loader_name,
                "version": self.loader_version,
                "budget": dict(self.budget),
                "usage": dict(self.usage),
            },
            "unity_version": self.unity_version,
        }


@dataclass(frozen=True, slots=True)
class ObjectCapture:
    """What a capture site observed for one object whose payload it wrote to a path."""

    file_index: int
    path_id: int
    class_id: int
    unity_type: str
    native_json: Digest
    payload: Digest
    transform_id: str
    transform_version: str


@dataclass(frozen=True, slots=True)
class ExtractionCapture:
    """The picklable result of one evidence-mode extraction, before facts filter it.

    ``objects`` is keyed by extraction-root-relative output path; a later write to the same path
    replaces the earlier capture, mirroring what remains on disk.
    """

    snapshot: SnapshotRecord
    entries: tuple[EntryRecord, ...]
    objects: Mapping[str, ObjectCapture]


def _check_bytes_only_inputs(
    source_path: str | None, input_keys: list[str], digest_origin: str | None
) -> None:
    if source_path is not None or input_keys or digest_origin != DIGEST_ORIGIN_POST_WRITE_READ:
        _fail("bytes_only needs a post_write_read digest origin and no sources or inputs")


class EvidenceCollector:
    """Accumulate evidence for one bundle extraction attempt.

    Every digest is computed here from the bytes the caller passes, never accepted from the
    caller, so recording and writing share one expression of the bytes.
    """

    def __init__(self, snapshot: SnapshotRecord, entries: Iterable[EntryRecord]) -> None:
        self._snapshot = snapshot.to_document()
        self._entries = [entry.to_document() for entry in entries]
        self._by_file = _entry_index(self._entries)
        _validate_snapshot(self._snapshot)
        self._objects: dict[str, dict[str, Any]] = {}
        self._identities: dict[tuple[int, int], str] = {}
        self._outputs: dict[str, dict[str, Any]] = {}
        self._folded: set[str] = set()
        self._bound_paths: set[str] = set()
        self._writes: list[dict[str, Any]] = []

    def record_object(
        self,
        *,
        path: str,
        file_index: int,
        path_id: int,
        class_id: int,
        unity_type: str,
        native_json: bytes | Digest,
        payload: bytes | Digest,
        transform_id: str,
        transform_version: str,
    ) -> None:
        """Record one object whose ``payload`` was written to ``path`` (root-relative).

        ``native_json`` and ``payload`` are the bytes themselves or their :class:`Digest`.

        The entry ordinal comes from the loader's table, never from a formula. A later record
        for the same ``path`` supersedes the earlier one, as the later writer's bytes are the
        ones that remain on disk.
        """

        path = _safe_relative(path, "path")
        native_digest = Digest.of(native_json) if isinstance(native_json, bytes) else native_json
        payload_digest = Digest.of(payload) if isinstance(payload, bytes) else payload
        if not isinstance(native_digest, Digest) or not isinstance(payload_digest, Digest):
            _fail("native_json and payload must be bytes or a Digest")
        file_index = _int(file_index, "file_index")
        path_id = _int(path_id, "path_id", minimum=None)
        ordinal = self._by_file.get(file_index)
        if ordinal is None:
            _fail(f"file_index {file_index} is not a serialized-file entry of this snapshot")
        if path in self._bound_paths:
            _fail(f"object row for {path!r} is already bound to an output and cannot change")
        owner = self._identities.get((file_index, path_id))
        if owner is not None and owner != path:
            _fail(f"object ({file_index}, {path_id}) is already recorded for {owner!r}")
        class_id = _int(class_id, "class_id")
        unity_type = _text(unity_type, "unity_type")
        _check_object_type(class_id, unity_type, "object")
        row = {
            "entry_ordinal": ordinal,
            "file_index": file_index,
            "path_id": path_id,
            "class_id": class_id,
            "unity_type": unity_type,
            "native_json": {"sha256": native_digest.sha256, "size": native_digest.size},
            "transform": {
                "id": _text(transform_id, "transform_id"),
                "version": _text(transform_version, "transform_version"),
            },
            "payload": {"sha256": payload_digest.sha256, "size": payload_digest.size},
        }
        # Validation is complete, so the earlier row for this path (if any) can be superseded.
        superseded = self._objects.pop(path, None)
        if superseded is not None:
            self._identities.pop((superseded["file_index"], superseded["path_id"]), None)
        self._objects[path] = row
        self._identities[(file_index, path_id)] = path

    def _check_payload_identical(
        self, key: str, source_path: str, fingerprint: tuple[str, int]
    ) -> None:
        if source_path != key:
            _fail("a payload_identical output must be keyed by its source object's path")
        row = self._objects.get(source_path)
        if row is None:
            _fail(f"no object row was recorded for source path {source_path!r}")
        if source_path in self._bound_paths:
            _fail(f"object row for {source_path!r} is already bound to an output")
        if (row["payload"]["sha256"], row["payload"]["size"]) != fingerprint:
            _fail(f"output {key!r} bytes differ from the recorded object payload")

    def _check_derived_output(
        self, source_path: str | None, input_keys: list[str], digest_origin: str | None
    ) -> None:
        if source_path is not None or digest_origin is not None:
            _fail("derived outputs have no object source and no digest origin")
        if len(set(input_keys)) != len(input_keys) or not all(
            item in self._outputs for item in input_keys
        ):
            _fail("derived inputs must name distinct, already recorded output keys")

    def _check_output_binding(
        self,
        key: str,
        binding: str,
        source_path: str | None,
        input_keys: list[str],
        digest_origin: str | None,
        fingerprint: tuple[str, int],
    ) -> None:
        if binding == BINDING_PAYLOAD_IDENTICAL:
            if input_keys or digest_origin is not None or source_path is None:
                _fail("payload_identical needs one source path and no inputs or digest origin")
            self._check_payload_identical(key, source_path, fingerprint)
        elif binding == BINDING_BYTES_ONLY:
            _check_bytes_only_inputs(source_path, input_keys, digest_origin)
        elif binding == BINDING_DERIVED:
            self._check_derived_output(source_path, input_keys, digest_origin)
        else:
            _fail(f"binding must be one of {sorted(_BINDINGS)}")

    def record_output(
        self,
        *,
        key: str,
        role: str,
        payload: bytes,
        binding: str,
        source_path: str | None = None,
        inputs: Sequence[str] = (),
        digest_origin: str | None = None,
    ) -> None:
        """Record the exact bytes of one artifact that is about to be staged and written."""

        key = _safe_relative(key, "key")
        if not isinstance(payload, bytes):
            _fail("payload must be bytes")
        if role not in _ROLES:
            _fail(f"role must be one of {sorted(_ROLES)}")
        if key.casefold() in self._folded:
            _fail(f"output key collides with an earlier key: {key!r}")
        digest, size = sha256_hex(payload), len(payload)
        input_keys = list(inputs)
        _check_role_binding(role, binding, "output")
        if role == ROLE_INDEX and (
            binding != BINDING_DERIVED
            or any(output["role"] == ROLE_INDEX for output in self._outputs.values())
        ):
            _fail("the index output must be derived and can be recorded only once")
        self._check_output_binding(
            key, binding, source_path, input_keys, digest_origin, (digest, size)
        )
        self._folded.add(key.casefold())
        if binding == BINDING_PAYLOAD_IDENTICAL and source_path is not None:
            self._bound_paths.add(source_path)
        self._outputs[key] = {
            "key": key,
            "role": role,
            "size": size,
            "sha256": digest,
            "binding": binding,
            "source_path": source_path,
            "inputs": input_keys,
            "digest_origin": digest_origin,
        }

    def output_keys(self) -> frozenset[str]:
        """Return the keys of every output recorded so far."""

        return frozenset(self._outputs)

    def object_payload(self, path: str) -> Digest | None:
        """Return the recorded payload digest of the object row for ``path``, if any."""

        row = self._objects.get(path)
        if row is None:
            return None
        return Digest(row["payload"]["sha256"], row["payload"]["size"])

    def check_output_bytes(self, key: str, payload: bytes) -> None:
        """Fail unless ``payload`` is exactly the recorded output for ``key``."""

        if not isinstance(payload, bytes):
            _fail("payload must be bytes")
        output = self._outputs.get(key)
        if output is None:
            _fail(f"no evidence was recorded for output key {key!r}")
        if (output["sha256"], output["size"]) != (sha256_hex(payload), len(payload)):
            _fail(f"bytes for {key!r} differ from the recorded evidence")

    def record_write(self, target_digest: str, key: str, payload: bytes, outcome: str) -> None:
        """Record that exactly these bytes were handed to a target's writer."""

        self.check_output_bytes(key, payload)
        if outcome not in _OUTCOMES:
            _fail(f"outcome must be one of {sorted(_OUTCOMES)}")
        self._writes.append(
            {
                "order": len(self._writes),
                "target_digest": _digest(target_digest, "target_digest"),
                "key": key,
                "sha256": sha256_hex(payload),
                "size": len(payload),
                "outcome": outcome,
            }
        )

    def to_document(self) -> dict[str, Any]:
        """Build and validate the evidence document. It always carries ``proven: false``."""

        rows = {path: index for index, path in enumerate(self._objects)}
        objects = [{"row": rows[path], "path": path, **row} for path, row in self._objects.items()]
        outputs = []
        for output in self._outputs.values():
            record = {name: value for name, value in output.items() if name != "source_path"}
            source_path = output["source_path"]
            record["sources"] = [] if source_path is None else [rows[source_path]]
            outputs.append(record)
        document = {
            "schema": EVIDENCE_SCHEMA,
            "snapshot": self._snapshot,
            "entries": self._entries,
            "objects": objects,
            "outputs": outputs,
            "writes": list(self._writes),
            "coverage": {"proven": False},
            "limits": list(LIMITS),
        }
        validate_evidence_document(document)
        return json.loads(canonical_json(document))


class VerifyingUpload:
    """Wrap a ``(target_digest, key, payload)`` writer so it only sees evidenced bytes.

    The check and the call use the same immutable ``bytes`` object. A mismatch raises before the
    writer runs. A receipt means the bytes were handed to the writer, not that a remote holds
    them.
    """

    def __init__(
        self,
        collector: EvidenceCollector,
        upload: Callable[[str, str, bytes], None],
    ) -> None:
        self._collector = collector
        self._upload = upload

    def __call__(self, target_digest: str, key: str, payload: bytes) -> None:
        _digest(target_digest, "target_digest")
        self._collector.check_output_bytes(key, payload)
        try:
            result = self._upload(target_digest, key, payload)
        except BaseException:
            self._collector.record_write(target_digest, key, payload, OUTCOME_RAISED)
            raise
        if result is not None:
            # An awaitable or any other value means the write was not completed synchronously.
            close = getattr(result, "close", None)
            if callable(close):
                close()
            self._collector.record_write(target_digest, key, payload, OUTCOME_RAISED)
            _fail("the upload callback must return None after a complete synchronous write")
        self._collector.record_write(target_digest, key, payload, OUTCOME_RETURNED)


__all__ = [
    "BINDING_BYTES_ONLY",
    "BINDING_DERIVED",
    "BINDING_PAYLOAD_IDENTICAL",
    "DIGEST_ORIGIN_POST_WRITE_READ",
    "ENTRY_RESOURCE",
    "ENTRY_SERIALIZED_FILE",
    "EVIDENCE_SCHEMA",
    "LIMITS",
    "MAXIMUM_SNAPSHOT_BYTES",
    "OUTCOME_RAISED",
    "OUTCOME_RETURNED",
    "ORIGIN_EXTRACTION_READ",
    "ROLE_DATA",
    "ROLE_INDEX",
    "ROLE_MANIFEST",
    "Digest",
    "EntryRecord",
    "EvidenceCollector",
    "ExtractionCapture",
    "FileObservation",
    "Model3DEvidenceError",
    "ObjectCapture",
    "PinnedRead",
    "SnapshotRecord",
    "VerifyingUpload",
    "canonical_json",
    "evidence_sha256",
    "read_pinned_file",
    "sha256_hex",
    "validate_evidence_document",
]
