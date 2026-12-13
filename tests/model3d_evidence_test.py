from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any

import pytest

from updater.model3d_evidence import (
    BINDING_BYTES_ONLY,
    BINDING_DERIVED,
    BINDING_PAYLOAD_IDENTICAL,
    DIGEST_ORIGIN_POST_WRITE_READ,
    ENTRY_RESOURCE,
    ENTRY_SERIALIZED_FILE,
    EVIDENCE_SCHEMA,
    LIMITS,
    ORIGIN_EXTRACTION_READ,
    ROLE_DATA,
    ROLE_INDEX,
    ROLE_MANIFEST,
    Digest,
    EntryRecord,
    EvidenceCollector,
    FileObservation,
    Model3DEvidenceError,
    SnapshotRecord,
    VerifyingUpload,
    canonical_json,
    evidence_sha256,
    read_pinned_file,
    sha256_hex,
    validate_evidence_document,
)

TARGET = "c" * 64
CLIP_PATH = "models/char/hero/model3d-clips/1-7.anim"
CLIP_KEY = CLIP_PATH  # a payload_identical output is keyed by its row's path
FBX_KEY = "model3d/models/char/hero/fbx/model.fbx"
MANIFEST_KEY = "model3d/models/char/hero/fbx/manifest.json"


def _snapshot(size: int = 100) -> SnapshotRecord:
    return SnapshotRecord(
        sha256="a" * 64,
        size=size,
        origin=ORIGIN_EXTRACTION_READ,
        observation=FileObservation(size, 1, 2, 3),
        loader_name="unity-rs.load_unityfs_v8_snapshot",
        loader_version="0.8.0",
        budget={"maximum_total_objects": 250_000},
        usage={"objects": 3},
        unity_version="fixture-version",
    )


def _entries() -> list[EntryRecord]:
    # A resource first, so a serialized file's ordinal differs from its file_index.
    return [
        EntryRecord(0, 10, ENTRY_RESOURCE, resource_index=0),
        EntryRecord(1, 20, ENTRY_SERIALIZED_FILE, file_index=0),
        EntryRecord(2, 30, ENTRY_SERIALIZED_FILE, file_index=1),
    ]


def _collector() -> EvidenceCollector:
    return EvidenceCollector(_snapshot(), _entries())


def _record(
    collector: EvidenceCollector,
    *,
    path: str = CLIP_PATH,
    file_index: int = 1,
    path_id: int = 7,
    payload: bytes = b'{"m_Name": "clip"}\n',
    native_json: bytes = b'{"m_Name":"clip"}',
    class_id: int = 74,
) -> None:
    collector.record_object(
        path=path,
        file_index=file_index,
        path_id=path_id,
        class_id=class_id,
        unity_type="AnimationClip",
        native_json=native_json,
        payload=payload,
        transform_id="orjson.loads+orjson.dumps(OPT_INDENT_2)",
        transform_version="fixture",
    )


def _bind_clip(collector: EvidenceCollector, payload: bytes = b'{"m_Name": "clip"}\n') -> None:
    collector.record_output(
        key=CLIP_KEY,
        role=ROLE_DATA,
        payload=payload,
        binding=BINDING_PAYLOAD_IDENTICAL,
        source_path=CLIP_PATH,
    )


def _complete_document() -> tuple[EvidenceCollector, dict[str, Any]]:
    collector = _collector()
    clip = b'{"m_Name": "clip"}\n'
    _record(collector, payload=clip)
    _bind_clip(collector, clip)
    collector.record_output(
        key=FBX_KEY,
        role=ROLE_DATA,
        payload=b"fbx-bytes",
        binding=BINDING_BYTES_ONLY,
        digest_origin=DIGEST_ORIGIN_POST_WRITE_READ,
    )
    manifest = b'{"manifest":1}'
    collector.record_output(
        key=MANIFEST_KEY,
        role=ROLE_MANIFEST,
        payload=manifest,
        binding=BINDING_DERIVED,
        inputs=[FBX_KEY],
    )
    writes: list[tuple[str, str, bytes]] = []
    upload = VerifyingUpload(
        collector, lambda target, key, payload: writes.append((target, key, payload))
    )
    for key, payload in ((CLIP_KEY, clip), (FBX_KEY, b"fbx-bytes"), (MANIFEST_KEY, manifest)):
        upload(TARGET, key, payload)
    assert len(writes) == 3
    return collector, collector.to_document()


def _mutated(mutate: Any) -> dict[str, Any]:
    _collector_unused, document = _complete_document()
    mutated = copy.deepcopy(document)
    mutate(mutated)
    return mutated


# --- document and mapping -------------------------------------------------------------------


def test_complete_document_is_valid_canonical_and_never_claims_coverage() -> None:
    _collector_unused, document = _complete_document()

    validate_evidence_document(document)
    assert document["schema"] == EVIDENCE_SCHEMA
    assert document["coverage"] == {"proven": False}
    assert document["limits"] == list(LIMITS)
    assert json.loads(canonical_json(document)) == document
    assert evidence_sha256(document) == sha256_hex(canonical_json(document))
    assert [output["binding"] for output in document["outputs"]] == [
        BINDING_PAYLOAD_IDENTICAL,
        BINDING_BYTES_ONLY,
        BINDING_DERIVED,
    ]


def test_entry_ordinal_comes_from_the_loader_table_not_a_formula() -> None:
    collector = _collector()
    _record(collector, file_index=1, path_id=7)
    document = collector.to_document()

    row = document["objects"][0]
    assert row["file_index"] == 1
    assert row["entry_ordinal"] == 2
    assert row["entry_ordinal"] != row["file_index"]


@pytest.mark.parametrize("file_index", [2, 5, -1])
def test_object_rows_must_map_to_a_serialized_file_entry(file_index: int) -> None:
    collector = _collector()

    with pytest.raises(Model3DEvidenceError):
        _record(collector, file_index=file_index)


def test_resources_are_never_an_object_source() -> None:
    # The only resource has resource_index 0 and ordinal 0; neither is a serialized file_index
    # that maps to ordinal 0, so a row cannot be attributed to the resource entry.
    collector = _collector()
    _record(collector, file_index=0, path_id=1, path="a/0-1.json")

    assert collector.to_document()["objects"][0]["entry_ordinal"] == 1


def test_identical_payloads_stay_separate_rows() -> None:
    collector = _collector()
    payload = b"same-bytes"
    for path_id, path in ((1, "a/1-1.json"), (2, "a/1-2.json")):
        _record(collector, path=path, path_id=path_id, payload=payload)
        collector.record_output(
            key=path,
            role=ROLE_DATA,
            payload=payload,
            binding=BINDING_PAYLOAD_IDENTICAL,
            source_path=path,
        )
    document = collector.to_document()

    assert [row["row"] for row in document["objects"]] == [0, 1]
    assert [output["sources"] for output in document["outputs"]] == [[0], [1]]


def test_one_object_identity_cannot_back_two_paths() -> None:
    collector = _collector()
    _record(collector, path="a/one.json", file_index=1, path_id=9)

    with pytest.raises(Model3DEvidenceError, match="already recorded"):
        _record(collector, path="a/two.json", file_index=1, path_id=9)


def test_later_writer_supersedes_the_earlier_row_for_a_path() -> None:
    collector = _collector()
    _record(collector, path_id=7, payload=b"first")
    _record(collector, path_id=8, payload=b"second")
    document = collector.to_document()

    assert len(document["objects"]) == 1
    assert document["objects"][0]["path_id"] == 8
    assert document["objects"][0]["payload"]["sha256"] == sha256_hex(b"second")


def test_failed_supersede_keeps_the_earlier_row() -> None:
    collector = _collector()
    _record(collector, path_id=7, payload=b"first")

    with pytest.raises(Model3DEvidenceError):
        _record(collector, path_id=8, payload=b"second", class_id=-1)

    assert collector.to_document()["objects"][0]["payload"]["sha256"] == sha256_hex(b"first")


def test_a_row_bound_to_an_output_cannot_be_superseded() -> None:
    collector = _collector()
    _record(collector)
    _bind_clip(collector)

    with pytest.raises(Model3DEvidenceError, match="already bound"):
        _record(collector, path_id=8, payload=b"other")


# --- outputs --------------------------------------------------------------------------------


def test_payload_identical_output_must_carry_the_recorded_bytes() -> None:
    collector = _collector()
    _record(collector, payload=b"abcdef")
    flipped = b"abcdeF"

    with pytest.raises(Model3DEvidenceError, match="differ from the recorded object payload"):
        collector.record_output(
            key=CLIP_KEY,
            role=ROLE_DATA,
            payload=flipped,
            binding=BINDING_PAYLOAD_IDENTICAL,
            source_path=CLIP_PATH,
        )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"binding": BINDING_PAYLOAD_IDENTICAL},
        {"binding": BINDING_PAYLOAD_IDENTICAL, "source_path": "missing/path.json"},
        {"binding": BINDING_BYTES_ONLY},
        {"binding": BINDING_BYTES_ONLY, "digest_origin": "extraction_read"},
        {"binding": BINDING_DERIVED, "inputs": ["never-recorded"]},
        {"binding": BINDING_DERIVED, "digest_origin": DIGEST_ORIGIN_POST_WRITE_READ},
        {"binding": "guessed"},
    ],
)
def test_output_bindings_are_strict(kwargs: dict[str, Any]) -> None:
    collector = _collector()

    with pytest.raises(Model3DEvidenceError):
        collector.record_output(key=FBX_KEY, role=ROLE_DATA, payload=b"x", **kwargs)


def test_output_keys_collide_case_insensitively() -> None:
    collector = _collector()
    collector.record_output(
        key="a/Model.fbx",
        role=ROLE_DATA,
        payload=b"1",
        binding=BINDING_BYTES_ONLY,
        digest_origin=DIGEST_ORIGIN_POST_WRITE_READ,
    )

    with pytest.raises(Model3DEvidenceError, match="collides"):
        collector.record_output(
            key="a/model.FBX",
            role=ROLE_DATA,
            payload=b"2",
            binding=BINDING_BYTES_ONLY,
            digest_origin=DIGEST_ORIGIN_POST_WRITE_READ,
        )


# --- writer boundary ------------------------------------------------------------------------


def test_verifying_upload_forwards_the_same_object_and_records_a_receipt() -> None:
    collector = _collector()
    _record(collector)
    payload = b'{"m_Name": "clip"}\n'
    _bind_clip(collector, payload)
    seen: list[bytes] = []
    VerifyingUpload(collector, lambda _target, _key, data: seen.append(data))(
        TARGET, CLIP_KEY, payload
    )
    document = collector.to_document()

    assert seen[0] is payload
    assert document["writes"] == [
        {
            "order": 0,
            "target_digest": TARGET,
            "key": CLIP_KEY,
            "sha256": sha256_hex(payload),
            "size": len(payload),
            "outcome": "returned",
        }
    ]


@pytest.mark.parametrize(
    ("key", "payload", "target"),
    [
        (CLIP_KEY, b'{"m_Name": "clip"}\x00', TARGET),
        (CLIP_KEY, b"", TARGET),
        ("model3d/unknown.json", b'{"m_Name": "clip"}\n', TARGET),
        (CLIP_KEY, bytearray(b'{"m_Name": "clip"}\n'), TARGET),
        (CLIP_KEY, b'{"m_Name": "clip"}\n', "not-a-digest"),
    ],
)
def test_verifying_upload_refuses_before_calling_the_writer(
    key: str, payload: bytes, target: str
) -> None:
    collector = _collector()
    _record(collector)
    _bind_clip(collector)
    calls: list[str] = []
    upload = VerifyingUpload(collector, lambda _target, written, _data: calls.append(written))

    with pytest.raises(Model3DEvidenceError):
        upload(target, key, payload)

    assert calls == []
    assert collector.to_document()["writes"] == []


def test_a_raising_writer_leaves_a_raised_receipt_and_propagates() -> None:
    collector = _collector()
    _record(collector)
    _bind_clip(collector)

    def fail(_target: str, _key: str, _payload: bytes) -> None:
        raise OSError("remote refused")

    upload = VerifyingUpload(collector, fail)

    with pytest.raises(OSError, match="remote refused"):
        upload(TARGET, CLIP_KEY, b'{"m_Name": "clip"}\n')

    assert [write["outcome"] for write in collector.to_document()["writes"]] == ["raised"]


# --- validator ------------------------------------------------------------------------------


def _set(path: tuple[Any, ...], value: Any):
    def mutate(document: dict[str, Any]) -> None:
        target: Any = document
        for step in path[:-1]:
            target = target[step]
        target[path[-1]] = value

    return mutate


def _add_field(document: dict[str, Any]) -> None:
    document["extra"] = 1


def _drop_writes(document: dict[str, Any]) -> None:
    del document["writes"]


@pytest.mark.parametrize(
    "mutate",
    [
        _set(("coverage", "proven"), True),
        _set(("coverage",), {"proven": False, "complete": True}),
        _set(("limits",), ["nothing is claimed"]),
        _set(("schema",), "sekai.model3d.evidence/2"),
        _set(("snapshot", "origin"), "download_stream"),
        _set(("snapshot", "size"), True),
        _set(("snapshot", "sha256"), "A" * 64),
        _set(("snapshot", "observed", "st_size"), 1),
        _set(("objects", 0, "entry_ordinal"), 1),
        _set(("objects", 0, "file_index"), 0),
        _set(("objects", 0, "path"), "/abs/clip.json"),
        _set(("objects", 0, "path"), "a/../clip.json"),
        _set(("objects", 0, "row"), 3),
        _set(("objects", 0, "native_json"), {"sha256": "z" * 64, "size": 1}),
        _set(("outputs", 0, "sha256"), "d" * 64),
        _set(("outputs", 0, "sources"), []),
        _set(("outputs", 0, "sources"), [5]),
        _set(("outputs", 1, "digest_origin"), "extraction_read"),
        _set(("outputs", 2, "inputs"), ["unknown/key"]),
        _set(("outputs", 2, "inputs"), [MANIFEST_KEY]),
        _set(("outputs", 1, "key"), CLIP_KEY.upper()),
        _set(("writes", 0, "sha256"), "d" * 64),
        _set(("writes", 0, "key"), "not/an/output"),
        _set(("writes", 0, "outcome"), "durable"),
        _set(("writes", 1, "order"), 5),
        _set(("entries", 2, "file_index"), 0),
        _set(("entries", 0, "resource_index"), None),
        _set(("entries", 0, "file_index"), 5),
        _set(("entries", 1, "resource_index"), 0),
        _set(("entries", 0, "kind"), "mystery"),
        _set(("objects", 0, "class_id"), 1),
        _set(("objects", 0, "unity_type"), "Texture2D"),
        _set(("outputs", 0, "role"), ROLE_MANIFEST),
        _set(("outputs", 1, "role"), ROLE_MANIFEST),
        _set(("outputs", 2, "role"), ROLE_DATA),
        _add_field,
        _drop_writes,
    ],
)
def test_validator_rejects_tampered_or_overreaching_documents(mutate: Any) -> None:
    document = _mutated(mutate)

    with pytest.raises(Model3DEvidenceError):
        validate_evidence_document(document)


def test_validator_rejects_non_objects() -> None:
    with pytest.raises(Model3DEvidenceError):
        validate_evidence_document([])


# --- pinned reads ---------------------------------------------------------------------------


def _file(root: Path, relative: str, data: bytes = b"hello world") -> Path:
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return target


def test_pinned_read_returns_bytes_digest_and_observation(tmp_path: Path) -> None:
    _file(tmp_path, "a/b/c.bin", b"payload")

    result = read_pinned_file(tmp_path, "a/b/c.bin", expected_sha256=sha256_hex(b"payload"))

    assert result.data == b"payload"
    assert result.sha256 == sha256_hex(b"payload")
    assert result.observation.st_size == 7


def test_pinned_read_fails_when_the_content_was_replaced(tmp_path: Path) -> None:
    target = _file(tmp_path, "clip.json", b"original")
    recorded = sha256_hex(b"original")
    target.write_bytes(b"original!")

    with pytest.raises(Model3DEvidenceError, match="recorded digest"):
        read_pinned_file(tmp_path, "clip.json", expected_sha256=recorded)


def test_pinned_read_fails_when_one_byte_was_flipped_in_place(tmp_path: Path) -> None:
    target = _file(tmp_path, "clip.json", b"original")
    recorded = sha256_hex(b"original")
    target.write_bytes(b"originaL")

    with pytest.raises(Model3DEvidenceError, match="recorded digest"):
        read_pinned_file(tmp_path, "clip.json", expected_sha256=recorded, expected_size=8)


def test_pinned_read_checks_the_expected_size(tmp_path: Path) -> None:
    _file(tmp_path, "clip.json", b"12345")

    with pytest.raises(Model3DEvidenceError, match="expected 4"):
        read_pinned_file(tmp_path, "clip.json", expected_size=4)


def test_pinned_read_accepts_identical_replacement(tmp_path: Path) -> None:
    target = _file(tmp_path, "clip.json", b"same")
    target.unlink()
    _file(tmp_path, "clip.json", b"same")

    assert read_pinned_file(tmp_path, "clip.json", expected_sha256=sha256_hex(b"same")).data


def test_pinned_read_refuses_symlinks(tmp_path: Path) -> None:
    _file(tmp_path, "real/target.bin")
    (tmp_path / "link.bin").symlink_to(tmp_path / "real" / "target.bin")
    (tmp_path / "linkdir").symlink_to(tmp_path / "real", target_is_directory=True)
    link_root = tmp_path / "linkroot"
    link_root.symlink_to(tmp_path / "real", target_is_directory=True)

    for root, relative in (
        (tmp_path, "link.bin"),
        (tmp_path, "linkdir/target.bin"),
        (link_root, "target.bin"),
    ):
        with pytest.raises(Model3DEvidenceError):
            read_pinned_file(root, relative)


def test_pinned_read_refuses_non_regular_files(tmp_path: Path) -> None:
    (tmp_path / "dir").mkdir()
    os.mkfifo(tmp_path / "fifo")

    for relative in ("dir", "fifo", "missing"):
        with pytest.raises(Model3DEvidenceError):
            read_pinned_file(tmp_path, relative)


@pytest.mark.parametrize("relative", ["", "/abs", "a/../b", "a//b", "./a", "a\\b", "a/\x00"])
def test_pinned_read_refuses_unsafe_relative_paths(tmp_path: Path, relative: str) -> None:
    with pytest.raises(Model3DEvidenceError):
        read_pinned_file(tmp_path, relative)


def test_pinned_read_requires_an_absolute_root_and_honours_the_size_limit(tmp_path: Path) -> None:
    _file(tmp_path, "big.bin", b"0123456789")

    with pytest.raises(Model3DEvidenceError, match="absolute"):
        read_pinned_file("relative/root", "big.bin")
    with pytest.raises(Model3DEvidenceError, match="limit"):
        read_pinned_file(tmp_path, "big.bin", maximum_bytes=9)
    assert read_pinned_file(tmp_path, "big.bin", maximum_bytes=10).data == b"0123456789"


def test_pinned_read_detects_growth_shrinkage_and_stat_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = _file(tmp_path, "data.bin", b"12345")
    real_read = os.read

    def grows(descriptor: int, length: int) -> bytes:
        return b"x" if length == 1 else real_read(descriptor, length)

    def shrinks(descriptor: int, length: int) -> bytes:
        return b"" if length > 1 else real_read(descriptor, length)

    def touches(descriptor: int, length: int) -> bytes:
        if length == 1:
            os.utime(target, ns=(1_000_000_000, 1_000_000_000))
        return real_read(descriptor, length)

    for fake, message in ((grows, "grew"), (shrinks, "shrank"), (touches, "changed")):
        monkeypatch.setattr(os, "read", fake)
        with pytest.raises(Model3DEvidenceError, match=message):
            read_pinned_file(tmp_path, "data.bin")
        monkeypatch.setattr(os, "read", real_read)
        os.utime(target, None)

    assert read_pinned_file(tmp_path, "data.bin").data == b"12345"


# --- index role, digests and capture values ----------------------------------------------------

INDEX_KEY = "model3d-manifest/v1/index.json"


def test_index_output_must_be_derived_and_unique() -> None:
    collector = _collector()
    with pytest.raises(Model3DEvidenceError, match="index"):
        collector.record_output(
            key=INDEX_KEY,
            role=ROLE_INDEX,
            payload=b"{}",
            binding=BINDING_BYTES_ONLY,
            digest_origin=DIGEST_ORIGIN_POST_WRITE_READ,
        )
    collector.record_output(key=INDEX_KEY, role=ROLE_INDEX, payload=b"{}", binding=BINDING_DERIVED)
    with pytest.raises(Model3DEvidenceError, match="index"):
        collector.record_output(
            key="model3d-manifest/v1/other.json",
            role=ROLE_INDEX,
            payload=b"{}",
            binding=BINDING_DERIVED,
        )


def test_index_output_round_trips_through_the_verifying_writer() -> None:
    collector, _document = _complete_document()
    collector.record_output(
        key=INDEX_KEY, role=ROLE_INDEX, payload=b'{"index":1}', binding=BINDING_DERIVED
    )
    writes: list[str] = []
    VerifyingUpload(collector, lambda _target, key, _payload: writes.append(key))(
        TARGET, INDEX_KEY, b'{"index":1}'
    )
    assert writes == [INDEX_KEY]
    outputs = {output["key"]: output for output in collector.to_document()["outputs"]}
    assert outputs[INDEX_KEY]["role"] == ROLE_INDEX
    assert outputs[INDEX_KEY]["binding"] == BINDING_DERIVED


def _two_indexes(document: dict[str, Any]) -> None:
    document["outputs"][-1]["role"] = ROLE_INDEX
    extra = copy.deepcopy(document["outputs"][-1])
    extra["key"] = "model3d-manifest/v1/second-index.json"
    document["outputs"].append(extra)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda document: document["outputs"][0].update(role=ROLE_INDEX),
        _two_indexes,
    ],
    ids=["non-derived-index", "two-indexes"],
)
def test_validator_rejects_a_misplaced_index(mutate: Any) -> None:
    document = _mutated(mutate)
    with pytest.raises(Model3DEvidenceError):
        validate_evidence_document(document)


def test_digest_is_taken_from_bytes_and_validated() -> None:
    assert Digest.of(b"abc") == Digest(sha256_hex(b"abc"), 3)
    for bad in (("A" * 64, 1), ("a" * 63, 1), ("a" * 64, -1), ("a" * 64, True)):
        with pytest.raises(Model3DEvidenceError):
            Digest(*bad)
    with pytest.raises(Model3DEvidenceError):
        Digest.of("text")  # type: ignore[arg-type]


def test_record_object_accepts_digests_and_matches_the_byte_form() -> None:
    payload, native = b'{"m_Name": "clip"}\n', b'{"m_Name":"clip"}'
    by_bytes, by_digest = _collector(), _collector()
    _record(by_bytes, payload=payload, native_json=native)
    by_digest.record_object(
        path=CLIP_PATH,
        file_index=1,
        path_id=7,
        class_id=74,
        unity_type="AnimationClip",
        native_json=Digest.of(native),
        payload=Digest.of(payload),
        transform_id="orjson.loads+orjson.dumps(OPT_INDENT_2)",
        transform_version="fixture",
    )
    assert by_bytes.to_document()["objects"] == by_digest.to_document()["objects"]
    assert by_digest.object_payload(CLIP_PATH) == Digest.of(payload)
    assert by_digest.object_payload("models/other") is None


def test_record_object_refuses_other_value_types() -> None:
    collector = _collector()

    with pytest.raises(Model3DEvidenceError, match="bytes or a Digest"):
        _record(collector, payload="text")  # type: ignore[arg-type]


# --- a bound output must be the object's own path --------------------------------------------


def test_identical_payloads_cannot_have_their_sources_swapped_or_be_rekeyed() -> None:
    payload = b'{"m_Name": "clip"}\n'
    collector = _collector()
    second_path = "models/char/hero/model3d-clips/1-8.anim"
    _record(collector, payload=payload)
    _record(collector, path=second_path, path_id=8, payload=payload)
    for path in (CLIP_PATH, second_path):
        collector.record_output(
            key=path,
            role=ROLE_DATA,
            payload=payload,
            binding=BINDING_PAYLOAD_IDENTICAL,
            source_path=path,
        )
    document = collector.to_document()
    validate_evidence_document(document)

    swapped = copy.deepcopy(document)
    swapped["outputs"][0]["sources"], swapped["outputs"][1]["sources"] = (
        swapped["outputs"][1]["sources"],
        swapped["outputs"][0]["sources"],
    )
    with pytest.raises(Model3DEvidenceError, match="path of its source"):
        validate_evidence_document(swapped)

    rekeyed = copy.deepcopy(document)
    rekeyed["outputs"][0]["key"] = "unrelated/path.anim"
    with pytest.raises(Model3DEvidenceError, match="path of its source"):
        validate_evidence_document(rekeyed)


def test_the_collector_refuses_a_payload_identical_output_under_another_key() -> None:
    collector = _collector()
    _record(collector)
    with pytest.raises(Model3DEvidenceError, match="keyed by its source"):
        collector.record_output(
            key="model3d/other.anim",
            role=ROLE_DATA,
            payload=b'{"m_Name": "clip"}\n',
            binding=BINDING_PAYLOAD_IDENTICAL,
            source_path=CLIP_PATH,
        )


@pytest.mark.parametrize(
    ("class_id", "unity_type"),
    [(1, "AnimationClip"), (74, "Texture2D"), (28, "Texture2D"), (74, "Avatar")],
)
def test_object_rows_are_limited_to_evidence_eligible_class_and_type_pairs(
    class_id: int, unity_type: str
) -> None:
    collector = _collector()

    with pytest.raises(Model3DEvidenceError, match="evidence-eligible"):
        collector.record_object(
            path=CLIP_PATH,
            file_index=1,
            path_id=7,
            class_id=class_id,
            unity_type=unity_type,
            native_json=b"{}",
            payload=b"{}",
            transform_id="fixture",
            transform_version="0",
        )


@pytest.mark.parametrize(
    ("role", "binding"),
    [(ROLE_MANIFEST, BINDING_BYTES_ONLY), (ROLE_DATA, BINDING_DERIVED)],
)
def test_the_collector_refuses_a_role_that_does_not_fit_the_binding(
    role: str, binding: str
) -> None:
    collector = _collector()
    origin = DIGEST_ORIGIN_POST_WRITE_READ if binding == BINDING_BYTES_ONLY else None

    with pytest.raises(Model3DEvidenceError, match="does not fit"):
        collector.record_output(
            key="model3d/x.json",
            role=role,
            payload=b"{}",
            binding=binding,
            digest_origin=origin,
        )


def test_superseding_a_row_frees_its_old_identity() -> None:
    collector = _collector()
    _record(collector, path_id=7)
    _record(collector, path_id=8, payload=b"second")
    # (1, 7) belonged to the superseded row, so another path may now take it.
    _record(collector, path="models/char/hero/model3d-clips/other.anim", path_id=7)


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        pytest.param({"inputs": ["not/recorded.json"]}, "already recorded", id="unrecorded-input"),
        pytest.param({"inputs": [CLIP_KEY, CLIP_KEY]}, "distinct", id="repeated-input"),
        pytest.param({"source_path": CLIP_PATH}, "no object source", id="object-source"),
        pytest.param(
            {"digest_origin": DIGEST_ORIGIN_POST_WRITE_READ}, "no object source", id="digest-origin"
        ),
    ],
)
def test_the_collector_refuses_a_malformed_derived_output(
    kwargs: dict[str, Any], message: str
) -> None:
    collector = _collector()
    _record(collector)
    _bind_clip(collector)

    with pytest.raises(Model3DEvidenceError, match=message):
        collector.record_output(
            key="model3d/manifest.json",
            role=ROLE_MANIFEST,
            payload=b"{}",
            binding=BINDING_DERIVED,
            **kwargs,
        )
