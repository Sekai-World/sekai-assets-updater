"""Pure data-contract helpers for the model bundle manifest v1.

This module does not inspect bundles, infer Unity object types, read bucket state, or publish files.
Callers supply exactly the files and object-type classifications they know were written. The
builders sort output for stable serialization; they make no claim that supplied inputs are
historically complete.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Callable, TypeGuard

MODEL_BUNDLE_SCHEMA_VERSION = 1
MODEL_BUNDLE_INDEX_PATH = "model3d-manifest/v1/index.json"
MODEL_BUNDLE_MANIFEST_PATH = "fbx/manifest.json"
MODEL_BUNDLE_MODEL_PATH = "fbx/model.fbx"
MANIFEST_REGIONS = ("jp", "en", "tw", "kr", "cn")
UNITY_TYPETREE_FORMAT = "unity-typetree-json"

_PATH_FORBIDDEN = frozenset("\\%?#")
_TEXTURE_PATH_RE = re.compile(r"^fbx/[^/]+\.png$", re.IGNORECASE)
_UTC_TIMESTAMP_RE = re.compile(
    r"^([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})(\.[0-9]+)?Z$"
)
_MISSING = object()


class Model3DManifestError(ValueError):
    """Raised for invalid contract data or conflicting generator inputs."""

    def __init__(self, issues: str | Iterable[str]) -> None:
        self.issues = (issues,) if isinstance(issues, str) else tuple(issues)
        super().__init__("; ".join(self.issues))


def _is_record(value: object) -> TypeGuard[Mapping[str, object]]:
    return isinstance(value, Mapping) and all(isinstance(key, str) for key in value)


def _has_nonempty_utf16_length_at_most(value: str, maximum: int) -> bool:
    """Check JavaScript string length without encoding (including lone surrogates)."""

    code_units = 0
    for character in value:
        code_units += 2 if ord(character) > 0xFFFF else 1
        if code_units > maximum:
            return False
    return code_units > 0


def _is_name(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and _has_nonempty_utf16_length_at_most(value, 1024)


def _is_manifest_path(value: object) -> TypeGuard[str]:
    if not isinstance(value, str) or not _has_nonempty_utf16_length_at_most(value, 1024):
        return False
    if any(ord(char) < 0x20 or ord(char) == 0x7F or char in _PATH_FORBIDDEN for char in value):
        return False
    return all(
        segment not in ("", ".", "..")
        and segment == segment.strip()
        # JavaScript String.trim() removes BOM (FEFF); Python str.strip() does not.
        and not segment.startswith("\ufeff")
        and not segment.endswith("\ufeff")
        for segment in value.split("/")
    )


def validate_manifest_path(value: object) -> str:
    """Validate and return a safe contract path relative to its bundle or bucket.

    Paths use POSIX separators and reject traversal, empty/dot segments, whitespace at a segment
    boundary, URL-significant characters, and control characters, matching the viewer validator.
    """

    if not _is_manifest_path(value):
        raise Model3DManifestError("must be a safe relative POSIX path")
    return value


def _is_utc_timestamp(value: object) -> bool:
    if not isinstance(value, str):
        return False
    match = _UTC_TIMESTAMP_RE.fullmatch(value)
    if match is None:
        return False
    try:
        instant = datetime.strptime(match.group(1), "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return False
    canonical = (
        f"{instant.year:04d}-{instant.month:02d}-{instant.day:02d}T"
        f"{instant.hour:02d}:{instant.minute:02d}:{instant.second:02d}"
    )
    return canonical == match.group(1)


def _raise_issues(issues: list[str]) -> None:
    if issues:
        raise Model3DManifestError(issues)


def _read_strings(
    value: object,
    at: str,
    issues: list[str],
    check: Callable[[object], bool],
    expected: str,
    seen: set[str] | None = None,
) -> None:
    if not isinstance(value, list):
        issues.append(f"{at}: must be a list")
        return
    unique = seen if seen is not None else set()
    for index, entry in enumerate(value):
        entry_at = f"{at}[{index}]"
        if not check(entry):
            issues.append(f"{entry_at}: must be {expected}")
        elif entry in unique:
            issues.append(f"{entry_at}: is listed twice")
        else:
            unique.add(entry)


def _read_type_tree_files(
    value: object,
    at: str,
    issues: list[str],
    seen: set[str],
) -> None:
    if not isinstance(value, list):
        issues.append(f"{at}: must be a list")
        return
    for index, entry in enumerate(value):
        entry_at = f"{at}[{index}]"
        if not _is_record(entry):
            issues.append(f"{entry_at}: must be an object")
            continue

        path = entry.get("path")
        if not _is_manifest_path(path):
            issues.append(f"{entry_at}.path: must be a relative path")
        elif path == MODEL_BUNDLE_MODEL_PATH:
            issues.append(f"{entry_at}.path: is the model export, not a type tree file")
        elif path == MODEL_BUNDLE_MANIFEST_PATH:
            issues.append(f"{entry_at}.path: is the manifest itself")
        elif path in seen:
            issues.append(f"{entry_at}.path: is listed twice")
        else:
            seen.add(path)

        if entry.get("format") != UNITY_TYPETREE_FORMAT:
            issues.append(f'{entry_at}.format: must be "{UNITY_TYPETREE_FORMAT}"')


def _read_model_manifest(value: Mapping[str, object]) -> list[str]:
    issues: list[str] = []
    if type(value.get("schemaVersion")) is not int or value.get("schemaVersion") != 1:
        issues.append("schemaVersion: must be 1")
    if value.get("region") not in MANIFEST_REGIONS:
        issues.append("region: is not a known region")
    if not _is_manifest_path(value.get("bundlePath")):
        issues.append("bundlePath: must be a relative path")

    model = value.get("model")
    if not _is_record(model):
        issues.append("model: must be an object")
    else:
        if model.get("path") != MODEL_BUNDLE_MODEL_PATH:
            issues.append(f'model.path: must be "{MODEL_BUNDLE_MODEL_PATH}"')
        if model.get("format") != "fbx-ascii":
            issues.append('model.format: must be "fbx-ascii"')

    files: set[str] = set()
    _read_strings(
        value.get("textures"),
        "textures",
        issues,
        lambda entry: (
            _is_manifest_path(entry)
            and isinstance(entry, str)
            and _TEXTURE_PATH_RE.fullmatch(entry) is not None
        ),
        "a PNG file in fbx/",
        files,
    )
    _read_type_tree_files(value.get("avatars"), "avatars", issues, files)
    _read_type_tree_files(value.get("materials"), "materials", issues, files)
    _read_type_tree_files(value.get("prefabs"), "prefabs", issues, files)

    rig = value.get("rig", _MISSING)
    if rig is not _MISSING:
        if not _is_record(rig):
            issues.append("rig: must be an object")
        else:
            _read_strings(rig.get("boneNames"), "rig.boneNames", issues, _is_name, "a name")
            _read_strings(
                rig.get("blendShapeNames"), "rig.blendShapeNames", issues, _is_name, "a name"
            )

    source = value.get("source", _MISSING)
    if source is not _MISSING:
        if not _is_record(source):
            issues.append("source: must be an object")
        else:
            unity_version = source.get("unityVersion", _MISSING)
            if unity_version is not _MISSING and not _is_name(unity_version):
                issues.append("source.unityVersion: must be a non-empty string")
            dependencies = source.get("dependencies", _MISSING)
            if dependencies is not _MISSING:
                _read_strings(
                    dependencies,
                    "source.dependencies",
                    issues,
                    _is_manifest_path,
                    "a bundle name",
                )
    return issues


def validate_model_bundle_manifest(value: object) -> Mapping[str, object]:
    """Validate a v1 bundle manifest, returning its original mapping unchanged.

    Unknown fields are accepted and preserved, like the viewer parser. Any invalid field or file
    conflict rejects the whole manifest.
    """

    if not _is_record(value):
        raise Model3DManifestError("manifest: must be an object")
    _raise_issues(_read_model_manifest(value))
    return value


def _read_clips(value: object, at: str, issues: list[str]) -> None:
    if not isinstance(value, list) or not value:
        issues.append(f"{at}: must be a non-empty list")
        return
    seen: set[str] = set()
    for index, entry in enumerate(value):
        entry_at = f"{at}[{index}]"
        if not _is_record(entry):
            issues.append(f"{entry_at}: must be an object")
            continue
        if not _is_name(entry.get("name")):
            issues.append(f"{entry_at}.name: must be a non-empty string")
        path = entry.get("path")
        if not _is_manifest_path(path):
            issues.append(f"{entry_at}.path: must be a relative path")
        elif path in seen:
            issues.append(f"{entry_at}.path: is listed twice")
        else:
            seen.add(path)
        if entry.get("format") != UNITY_TYPETREE_FORMAT:
            issues.append(f'{entry_at}.format: must be "{UNITY_TYPETREE_FORMAT}"')


def _read_index(value: Mapping[str, object]) -> list[str]:
    issues: list[str] = []
    if type(value.get("schemaVersion")) is not int or value.get("schemaVersion") != 1:
        issues.append("schemaVersion: must be 1")
    if value.get("region") not in MANIFEST_REGIONS:
        issues.append("region: is not a known region")
    if not _is_utc_timestamp(value.get("generatedAt")):
        issues.append("generatedAt: must be an ISO 8601 UTC timestamp")

    for field in ("models", "animations"):
        entries = value.get(field)
        if not isinstance(entries, list):
            issues.append(f"{field}: must be a list")
            continue
        seen_bundles: set[str] = set()
        for index, entry in enumerate(entries):
            at = f"{field}[{index}]"
            if not _is_record(entry):
                issues.append(f"{at}: must be an object")
                continue
            bundle_path = entry.get("bundlePath")
            if not _is_manifest_path(bundle_path):
                issues.append(f"{at}.bundlePath: must be a relative path")
            elif bundle_path in seen_bundles:
                issues.append(f"{at}.bundlePath: is listed twice")
            else:
                seen_bundles.add(bundle_path)
            if field == "animations":
                _read_clips(entry.get("clips"), f"{at}.clips", issues)
    return issues


def validate_model_bundle_index(value: object) -> Mapping[str, object]:
    """Validate a v1 region index, returning its original mapping unchanged.

    Unknown fields are accepted. Duplicate bundles or invalid clips reject the entire index.
    """

    if not _is_record(value):
        raise Model3DManifestError("index: must be an object")
    _raise_issues(_read_index(value))
    return value


def _input_items(value: object, field: str) -> list[object]:
    if isinstance(value, (str, bytes, bytearray, Mapping)) or not isinstance(value, Iterable):
        raise Model3DManifestError(f"{field}: must be an iterable of entries")
    try:
        return list(value)
    except (TypeError, ValueError) as exc:
        raise Model3DManifestError(f"{field}: could not read entries") from exc


def _collect_paths(value: object, field: str, issues: list[str]) -> list[str]:
    try:
        entries = _input_items(value, field)
    except Model3DManifestError as exc:
        issues.extend(exc.issues)
        return []

    paths: list[str] = []
    for index, entry in enumerate(entries):
        if not _is_manifest_path(entry):
            issues.append(f"{field}[{index}]: must be a safe relative POSIX path")
        else:
            paths.append(entry)
    return sorted(paths)


def build_model_bundle_manifest(
    *,
    region: object,
    bundle_path: object,
    textures: Iterable[object] = (),
    avatars: Iterable[object] = (),
    materials: Iterable[object] = (),
    prefabs: Iterable[object] = (),
    rig: object | None = None,
    source: object | None = None,
) -> dict[str, object]:
    """Build a sorted v1 manifest from files explicitly reported as written.

    Pass texture paths and separate type-tree path lists. `avatars`, `materials`, and `prefabs`
    represent upstream Unity object-type classifications; this helper never guesses a category
    from a filename or extension. The model is always the contract's fixed FBX path.
    """

    issues: list[str] = []
    texture_paths = _collect_paths(textures, "textures", issues)
    avatar_paths = _collect_paths(avatars, "avatars", issues)
    material_paths = _collect_paths(materials, "materials", issues)
    prefab_paths = _collect_paths(prefabs, "prefabs", issues)
    _raise_issues(issues)

    manifest: dict[str, object] = {
        "schemaVersion": MODEL_BUNDLE_SCHEMA_VERSION,
        "region": region,
        "bundlePath": bundle_path,
        "model": {"path": MODEL_BUNDLE_MODEL_PATH, "format": "fbx-ascii"},
        "textures": texture_paths,
        "avatars": [{"path": path, "format": UNITY_TYPETREE_FORMAT} for path in avatar_paths],
        "materials": [{"path": path, "format": UNITY_TYPETREE_FORMAT} for path in material_paths],
        "prefabs": [{"path": path, "format": UNITY_TYPETREE_FORMAT} for path in prefab_paths],
    }
    if rig is not None:
        manifest["rig"] = dict(rig) if _is_record(rig) else rig
    if source is not None:
        manifest["source"] = dict(source) if _is_record(source) else source
    validate_model_bundle_manifest(manifest)
    return manifest


def build_model_bundle_index(
    *,
    region: object,
    generated_at: object,
    model_bundle_paths: Iterable[object] = (),
    animation_clips: Iterable[object] = (),
) -> dict[str, object]:
    """Group and sort supplied models and animation clips into a validated region index.

    Each clip input is a mapping with `bundlePath`, `name`, and bundle-relative `path`. Repeated
    identical clips in one bundle are collapsed by path; a repeated path with a different name is
    a conflict. Paths may repeat in different bundles. `generated_at` is supplied by the caller,
    keeping output deterministic and avoiding any claim of bucket or historical completeness.
    """

    issues: list[str] = []
    model_paths = _collect_paths(model_bundle_paths, "model_bundle_paths", issues)
    try:
        clips = _input_items(animation_clips, "animation_clips")
    except Model3DManifestError as exc:
        issues.extend(exc.issues)
        clips = []

    grouped: dict[str, dict[str, str]] = {}
    required_clip_fields = {"bundlePath", "name", "path"}
    for clip_index, clip in enumerate(clips):
        at = f"animation_clips[{clip_index}]"
        if not _is_record(clip):
            issues.append(f"{at}: must be an object")
            continue
        if set(clip) != required_clip_fields:
            issues.append(f"{at}: fields must be exactly {sorted(required_clip_fields)}")
            continue

        bundle_path = clip["bundlePath"]
        name = clip["name"]
        path = clip["path"]
        if not _is_manifest_path(bundle_path):
            issues.append(f"{at}.bundlePath: must be a safe relative POSIX path")
            continue
        if not _is_name(name):
            issues.append(f"{at}.name: must be a non-empty string")
            continue
        if not _is_manifest_path(path):
            issues.append(f"{at}.path: must be a safe relative POSIX path")
            continue

        bundle_clips = grouped.setdefault(bundle_path, {})
        previous_name = bundle_clips.get(path)
        if previous_name is not None:
            if previous_name != name:
                issues.append(f"{at}.path: conflicts with another clip at {path!r}")
            continue
        bundle_clips[path] = name

    _raise_issues(issues)

    animation_entries = [
        {
            "bundlePath": bundle_path,
            "clips": [
                {
                    "name": name,
                    "path": path,
                    "format": UNITY_TYPETREE_FORMAT,
                }
                for path, name in sorted(bundle_clips.items())
            ],
        }
        for bundle_path, bundle_clips in sorted(grouped.items())
    ]
    index: dict[str, object] = {
        "schemaVersion": MODEL_BUNDLE_SCHEMA_VERSION,
        "region": region,
        "generatedAt": generated_at,
        "models": [{"bundlePath": path} for path in model_paths],
        "animations": animation_entries,
    }
    validate_model_bundle_index(index)
    return index


def model_bundle_manifest_path(bundle_path: str) -> str:
    """Return the bucket-relative manifest path for one validated bundle path."""

    return f"{validate_manifest_path(bundle_path)}/{MODEL_BUNDLE_MANIFEST_PATH}"


def model_bundle_file_path(bundle_path: str, path: str) -> str:
    """Return a bucket-relative file path from a bundle path and validated relative file path."""

    return f"{validate_manifest_path(bundle_path)}/{validate_manifest_path(path)}"


__all__ = [
    "MANIFEST_REGIONS",
    "MODEL_BUNDLE_INDEX_PATH",
    "MODEL_BUNDLE_MANIFEST_PATH",
    "MODEL_BUNDLE_MODEL_PATH",
    "MODEL_BUNDLE_SCHEMA_VERSION",
    "Model3DManifestError",
    "build_model_bundle_index",
    "build_model_bundle_manifest",
    "model_bundle_file_path",
    "model_bundle_manifest_path",
    "validate_manifest_path",
    "validate_model_bundle_index",
    "validate_model_bundle_manifest",
]
