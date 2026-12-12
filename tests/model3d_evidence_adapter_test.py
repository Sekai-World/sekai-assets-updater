"""The adapter's snapshot loader and TypeTree digest, against a stand-in for the binding."""

from __future__ import annotations

import hashlib
from types import SimpleNamespace

import pytest
import unity_rs

from updater import unity_rs_adapter
from updater.model3d_evidence import ENTRY_RESOURCE, ENTRY_SERIALIZED_FILE, Digest
from updater.unity_rs_adapter import UnityRsLoadError, load_bundle_snapshot

DATA = b"UnityFS-bytes"
DIGEST = hashlib.sha256(DATA).hexdigest()


def _entry(ordinal: int, kind: str, file_index: int | None, resource_index: int | None):
    return SimpleNamespace(
        entry_ordinal=ordinal,
        entry_size=10 + ordinal,
        kind=kind,
        file_index=file_index,
        resource_index=resource_index,
    )


class _FakeSnapshotType:
    calls: list[dict] = []
    entries = [
        _entry(0, ENTRY_RESOURCE, None, 0),
        _entry(1, ENTRY_SERIALIZED_FILE, 0, None),
    ]
    error: Exception | None = None

    @classmethod
    def load(cls, data, expected_sha256, *, unity_version, label):
        cls.calls.append(
            {
                "data": data,
                "expected": expected_sha256,
                "unity_version": unity_version,
                "label": label,
            }
        )
        if cls.error is not None:
            raise cls.error
        return SimpleNamespace(
            studio=SimpleNamespace(objects=lambda: []),
            sha256=bytes.fromhex(DIGEST),
            size=len(data),
            entries=cls.entries,
            budget={"maximum_total_objects": 5},
            usage={"objects": 0},
        )


@pytest.fixture
def snapshot_type(monkeypatch: pytest.MonkeyPatch) -> type[_FakeSnapshotType]:
    _FakeSnapshotType.calls = []
    _FakeSnapshotType.error = None
    _FakeSnapshotType.entries = [
        _entry(0, ENTRY_RESOURCE, None, 0),
        _entry(1, ENTRY_SERIALIZED_FILE, 0, None),
    ]
    monkeypatch.setattr(unity_rs, "UnityFsSnapshot", _FakeSnapshotType, raising=False)
    return _FakeSnapshotType


def test_snapshot_is_converted_to_plain_provenance(snapshot_type: type[_FakeSnapshotType]) -> None:
    loaded = load_bundle_snapshot(DATA, DIGEST, "2022.3.21f1", label="hero.bundle")

    assert snapshot_type.calls == [
        {
            "data": DATA,
            "expected": bytes.fromhex(DIGEST),
            "unity_version": "2022.3.21f1",
            "label": "hero.bundle",
        }
    ]
    assert loaded.sha256 == DIGEST
    assert loaded.size == len(DATA)
    assert [(e.entry_ordinal, e.kind, e.file_index, e.resource_index) for e in loaded.entries] == [
        (0, ENTRY_RESOURCE, None, 0),
        (1, ENTRY_SERIALIZED_FILE, 0, None),
    ]
    assert loaded.budget == {"maximum_total_objects": 5}
    assert loaded.usage == {"objects": 0}
    assert loaded.loader_version == unity_rs.__version__


def test_an_unknown_entry_kind_is_refused(snapshot_type: type[_FakeSnapshotType]) -> None:
    snapshot_type.entries = [_entry(0, "mystery", None, None)]
    with pytest.raises(UnityRsLoadError, match="unknown kind"):
        load_bundle_snapshot(DATA, DIGEST, "2022.3.21f1", label="x")


def test_loader_failures_are_wrapped(snapshot_type: type[_FakeSnapshotType]) -> None:
    snapshot_type.error = RuntimeError("digest mismatch")
    with pytest.raises(UnityRsLoadError, match="digest mismatch"):
        load_bundle_snapshot(DATA, DIGEST, "2022.3.21f1", label="x")


def test_a_missing_binding_is_refused_rather_than_replaced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delattr(unity_rs, "UnityFsSnapshot", raising=False)
    with pytest.raises(UnityRsLoadError, match="UnityFsSnapshot"):
        load_bundle_snapshot(DATA, DIGEST, "2022.3.21f1", label="x")


@pytest.mark.parametrize("unity_version", [None, "", "  "])
def test_a_missing_unity_version_is_refused(
    snapshot_type: type[_FakeSnapshotType], unity_version: str | None
) -> None:
    with pytest.raises(UnityRsLoadError, match="UNITY_VERSION"):
        load_bundle_snapshot(DATA, DIGEST, unity_version, label="x")
    assert snapshot_type.calls == []


def test_an_unreported_unity_rs_version_is_refused(
    snapshot_type: type[_FakeSnapshotType], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(unity_rs_adapter.unity_rs, "__version__", "", raising=False)
    with pytest.raises(UnityRsLoadError, match="version"):
        load_bundle_snapshot(DATA, DIGEST, "2022.3.21f1", label="x")
    assert snapshot_type.calls == []


class _Studio:
    def __init__(self, raw: str | bytes) -> None:
        self._raw = raw

    def objects(self) -> list:
        return []

    def read_type_tree_json(self, _file_index: int, _path_id: int):
        return self._raw


@pytest.mark.parametrize("raw", ['{"m_Name":"clip","n":"é"}', '{"m_Name":"clip","n":"é"}'.encode()])
def test_typetree_digest_covers_the_json_text_the_binding_returned(raw: str | bytes) -> None:
    environment = unity_rs_adapter.UnityRsEnvironment(_Studio(raw))  # type: ignore[arg-type]
    info = SimpleNamespace(
        file_index=0,
        object_index=0,
        path_id=7,
        class_id=74,
        name=None,
        container=None,
        source_path="x",
    )
    obj = unity_rs_adapter.UnityRsObject(environment, info)  # type: ignore[arg-type]

    tree, digest = obj.read_typetree_with_digest()

    expected = raw.encode("utf-8") if isinstance(raw, str) else raw
    assert tree == {"m_Name": "clip", "n": "é"} == obj.read_typetree()
    assert digest == Digest.of(expected)


def test_the_plain_typetree_read_never_digests(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(_data: bytes) -> Digest:
        raise AssertionError("the legacy read must not hash the native JSON")

    monkeypatch.setattr(unity_rs_adapter, "Digest", SimpleNamespace(of=fail))
    environment = unity_rs_adapter.UnityRsEnvironment(_Studio("{}"))  # type: ignore[arg-type]
    info = SimpleNamespace(
        file_index=0,
        object_index=0,
        path_id=7,
        class_id=74,
        name=None,
        container=None,
        source_path="x",
    )

    obj = unity_rs_adapter.UnityRsObject(environment, info)  # type: ignore[arg-type]

    assert obj.read_typetree() == {}
