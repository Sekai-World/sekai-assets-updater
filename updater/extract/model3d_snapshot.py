"""Acquire one owned, digest-bound snapshot of a bundle for the opt-in model3d evidence path.

The bundle file is opened once through a pinned descriptor and read in full, so the parser sees
exactly the bytes that are hashed; later changes to the file cannot reach it. The digest is
what is trusted. The stat tuple recorded next to it is only a tripwire for a file that changed
while it was being read.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from updater.model3d_evidence import (
    ORIGIN_EXTRACTION_READ,
    EntryRecord,
    EvidenceCollector,
    ExtractionCapture,
    Model3DEvidenceError,
    ObjectCapture,
    SnapshotRecord,
    read_pinned_file,
    sha256_hex,
)
from updater.net.integrity import (
    UNITYFS_HEADER_READ_BYTES,
    DownloadIntegrityError,
    validate_unityfs_header,
)
from updater.unity_rs_adapter import UnityRsEnvironment, load_bundle_snapshot


@dataclass(frozen=True, slots=True)
class BundleSnapshot:
    """The loaded environment plus what the evidence needs to say about how it was loaded."""

    environment: UnityRsEnvironment
    record: SnapshotRecord
    entries: tuple[EntryRecord, ...]

    def capture(self, objects: dict[str, ObjectCapture]) -> ExtractionCapture:
        return ExtractionCapture(self.record, self.entries, dict(objects))


def acquire_bundle_snapshot(bundle_path: Path, unity_version: str | None) -> BundleSnapshot:
    """Read ``bundle_path`` once and load exactly those bytes, or raise ``Model3DEvidenceError``.

    There is no fallback to the path loader: any refusal means the caller asked for evidence
    that cannot be produced.
    """

    if not isinstance(unity_version, str) or not unity_version.strip():
        raise Model3DEvidenceError("the evidence path requires the project UNITY_VERSION")
    path = Path(bundle_path)
    if not path.is_absolute() or not path.name:
        raise Model3DEvidenceError("the bundle path must be an absolute file path")
    pinned = read_pinned_file(path.parent, path.name)
    data = pinned.data
    try:
        validate_unityfs_header(data[:UNITYFS_HEADER_READ_BYTES], len(data))
    except DownloadIntegrityError as exc:
        raise Model3DEvidenceError(
            f"bundle bytes are not a consistent UnityFS file: {exc}"
        ) from exc
    digest = sha256_hex(data)
    try:
        loaded = load_bundle_snapshot(data, digest, unity_version, label=path.name)
    except Exception as exc:
        raise Model3DEvidenceError(f"snapshot loader refused the bundle: {exc}") from exc
    if loaded.sha256 != digest or loaded.size != len(data):
        raise Model3DEvidenceError("snapshot loader reported a different digest or size")
    record = SnapshotRecord(
        sha256=digest,
        size=len(data),
        origin=ORIGIN_EXTRACTION_READ,
        observation=pinned.observation,
        loader_name=loaded.loader_name,
        loader_version=loaded.loader_version,
        budget=loaded.budget,
        usage=loaded.usage,
        unity_version=unity_version,
    )
    # Building a collector validates the record and the entry table now, before the worker
    # writes any output, rather than in the parent process after extraction.
    EvidenceCollector(record, loaded.entries)
    return BundleSnapshot(loaded.environment, record, loaded.entries)
