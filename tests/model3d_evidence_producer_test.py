"""The producer seam: one pinned, digest-checked read per file, and output rows for what it read."""

from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path

import pytest

import updater.model3d_producer as producer_module
from updater.extract.sync_worker import FbxExportFact, Model3DExtractionFacts
from updater.extract.unity_objects import AnimationClipCoverage, UnityObjectFact
from updater.model3d_evidence import (
    BINDING_BYTES_ONLY,
    BINDING_PAYLOAD_IDENTICAL,
    ENTRY_SERIALIZED_FILE,
    ORIGIN_EXTRACTION_READ,
    EntryRecord,
    EvidenceCollector,
    ExtractionCapture,
    FileObservation,
    Model3DEvidenceError,
    SnapshotRecord,
)
from updater.model3d_producer import produce_bundle_publication_candidate

BUNDLE = "models/char/hero"
AVATAR_PATH = f"{BUNDLE}/fbx/avatar.json"
MODEL_PATH = f"{BUNDLE}/fbx/model.fbx"
TEXTURE_PATH = f"{BUNDLE}/fbx/albedo.png"
NESTED_TEXTURE_PATH = f"{BUNDLE}/fbx/nested/ignored.png"
CLIP_PATH = f"{BUNDLE}/model3d-clips/0-2.anim"
PAYLOADS = {
    AVATAR_PATH: b'{"m_Name": "avatar"}\n',
    MODEL_PATH: b"fbx bytes",
    TEXTURE_PATH: b"png bytes",
    NESTED_TEXTURE_PATH: b"nested png bytes",
    CLIP_PATH: b'{"m_Name": "idle"}\n',
}


def _snapshot() -> SnapshotRecord:
    return SnapshotRecord(
        sha256="a" * 64,
        size=10,
        origin=ORIGIN_EXTRACTION_READ,
        observation=FileObservation(10, 1, 2, 3),
        loader_name="unity-rs.load_unityfs_v8_snapshot",
        loader_version="0.8.0",
        budget={"maximum_total_objects": 1},
        usage={"objects": 2},
        unity_version="fixture-version",
    )


def _collector(*, rows: tuple[str, ...] = (AVATAR_PATH, CLIP_PATH)) -> EvidenceCollector:
    collector = EvidenceCollector(
        _snapshot(), [EntryRecord(0, 5, ENTRY_SERIALIZED_FILE, file_index=0)]
    )
    types = {AVATAR_PATH: ("Avatar", 90, 1), CLIP_PATH: ("AnimationClip", 74, 2)}
    for path in rows:
        unity_type, class_id, path_id = types[path]
        collector.record_object(
            path=path,
            file_index=0,
            path_id=path_id,
            class_id=class_id,
            unity_type=unity_type,
            native_json=PAYLOADS[path],
            payload=PAYLOADS[path],
            transform_id="fixture",
            transform_version="0",
        )
    return collector


def _facts(evidence: EvidenceCollector | None) -> Model3DExtractionFacts:
    return Model3DExtractionFacts(
        object_records=(
            UnityObjectFact(AVATAR_PATH, "Avatar", (BUNDLE, 0, 1)),
            UnityObjectFact(CLIP_PATH, "AnimationClip", (BUNDLE, 0, 2), "idle"),
        ),
        animation_clip_coverage=AnimationClipCoverage(
            scope="container_entries_only",
            container_animation_clip_count=1,
            non_container_animation_clip_count=0,
            complete=False,
            diagnostic="fixture coverage report",
        ),
        fbx_exports=(
            FbxExportFact(
                BUNDLE,
                "written",
                model_path=MODEL_PATH,
                texture_paths=(TEXTURE_PATH, NESTED_TEXTURE_PATH),
            ),
        ),
        evidence=evidence,
    )


def _root(tmp_path: Path) -> tuple[Path, list[Path]]:
    root = tmp_path / "extracted"
    outputs: list[Path] = []
    for relative, payload in PAYLOADS.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        outputs.append(path)
    return root, outputs


def _produce(root: Path, outputs: list[Path], facts: Model3DExtractionFacts):
    return produce_bundle_publication_candidate(
        extracted_root=root,
        bundle_name=BUNDLE,
        region="jp",
        facts=facts,
        final_upload_paths=outputs,
    )


def test_every_published_file_becomes_an_output_row_bound_to_what_was_read(
    tmp_path: Path,
) -> None:
    root, outputs = _root(tmp_path)
    evidence = _collector()

    result = _produce(root, outputs, _facts(evidence))

    assert result.candidate is not None
    assert evidence.output_keys() == {AVATAR_PATH, CLIP_PATH, MODEL_PATH, TEXTURE_PATH}
    rows = {row["key"]: row for row in _outputs(evidence)}
    assert rows[CLIP_PATH]["binding"] == BINDING_PAYLOAD_IDENTICAL
    assert rows[AVATAR_PATH]["binding"] == BINDING_PAYLOAD_IDENTICAL
    assert rows[MODEL_PATH]["binding"] == BINDING_BYTES_ONLY
    assert rows[TEXTURE_PATH]["binding"] == BINDING_BYTES_ONLY
    for key, row in rows.items():
        relative = key.removeprefix(f"{BUNDLE}/")
        assert result.candidate.files[relative] == PAYLOADS[key]
        assert row["size"] == len(PAYLOADS[key])


def _outputs(evidence: EvidenceCollector) -> list[dict]:
    # ``to_document`` validates the whole document, so it also checks the bindings.
    return evidence.to_document()["outputs"]


@pytest.mark.parametrize(
    "tamper",
    [
        pytest.param(lambda data: data[:-1] + b"X", id="same-size-different-bytes"),
        pytest.param(lambda data: data + b"!", id="longer"),
        pytest.param(lambda data: data[:-2], id="shorter"),
    ],
)
def test_a_file_that_changed_after_extraction_is_refused_and_nothing_is_recorded(
    tmp_path: Path, tamper
) -> None:
    root, outputs = _root(tmp_path)
    clip = root / CLIP_PATH
    clip.write_bytes(tamper(clip.read_bytes()))
    evidence = _collector()
    facts = _facts(evidence)

    with pytest.raises(Model3DEvidenceError):
        _produce(root, outputs, facts)

    assert evidence.output_keys() == frozenset()


def test_a_replacement_with_identical_bytes_is_harmless(tmp_path: Path) -> None:
    root, outputs = _root(tmp_path)
    clip = root / CLIP_PATH
    original = clip.read_bytes()
    clip.unlink()
    clip.write_bytes(original)

    assert _produce(root, outputs, _facts(_collector())).candidate is not None


def test_swapping_a_file_between_validation_and_open_is_caught_with_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The window the legacy reread leaves open: validate, then open by path a second time."""

    real = producer_module.validate_contained_file

    def swap_after_validation(base, relative):
        checked = real(base, relative)
        if relative == CLIP_PATH:
            replacement = checked.with_name("replacement")
            replacement.write_bytes(PAYLOADS[CLIP_PATH][:-1] + b"X")
            os.replace(replacement, checked)
        return checked

    monkeypatch.setattr(producer_module, "validate_contained_file", swap_after_validation)

    root, outputs = _root(tmp_path)
    facts = _facts(_collector())
    with pytest.raises(Model3DEvidenceError, match="recorded digest"):
        _produce(root, outputs, facts)

    # Without evidence the producer silently reads the swapped bytes: the race this closes.
    root2, outputs2 = _root(tmp_path / "legacy")
    result = _produce(root2, outputs2, _facts(None))
    assert result.candidate is not None
    clip_relative = CLIP_PATH.removeprefix(f"{BUNDLE}/")
    assert result.candidate.files[clip_relative] != PAYLOADS[CLIP_PATH]


def test_a_fact_without_an_object_row_is_refused(tmp_path: Path) -> None:
    root, outputs = _root(tmp_path)
    facts = _facts(_collector(rows=(AVATAR_PATH,)))

    with pytest.raises(Model3DEvidenceError, match="no object evidence"):
        _produce(root, outputs, facts)


def test_an_unfinalized_capture_is_refused(tmp_path: Path) -> None:
    root, outputs = _root(tmp_path)
    capture = ExtractionCapture(
        snapshot=_snapshot(),
        entries=(EntryRecord(0, 5, ENTRY_SERIALIZED_FILE, file_index=0),),
        objects={},
    )

    facts = replace(_facts(None), capture=capture)

    with pytest.raises(Model3DEvidenceError, match="not finalized"):
        _produce(root, outputs, facts)


def test_facts_without_evidence_produce_the_same_candidate_as_before(tmp_path: Path) -> None:
    root, outputs = _root(tmp_path)
    plain = _produce(root, outputs, _facts(None))
    root2, outputs2 = _root(tmp_path / "other")
    evidenced = _produce(root2, outputs2, _facts(_collector()))
    assert plain.candidate == evidenced.candidate
