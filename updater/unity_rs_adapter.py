"""Small application-facing adapter for the :mod:`unity_rs` binding.

The rest of the extractor should depend on this module rather than on the
native binding's object model.  The adapter deliberately exposes only the
records and operations used by this application; it is not intended to be a
second UnityPy implementation.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterator, Sequence, cast

import orjson
import unity_rs
from PIL import Image

from updater.model3d_evidence import (
    ENTRY_RESOURCE,
    ENTRY_SERIALIZED_FILE,
    Digest,
    EntryRecord,
)

# Unity's stable built-in class IDs.  Custom MonoBehaviours all use 114 and
# are distinguished by their MonoScript class name in their TypeTree.
CLASS_ID_NAMES = {
    1: "GameObject",
    4: "Transform",
    21: "Material",
    28: "Texture2D",
    43: "Mesh",
    48: "Shader",
    49: "TextAsset",
    128: "Font",
    74: "AnimationClip",
    83: "AudioClip",
    89: "Cubemap",
    91: "AnimatorController",
    95: "AnimatorOverrideController",
    114: "MonoBehaviour",
    115: "MonoScript",
    142: "AssetBundle",
    152: "MovieTexture",
    187: "Texture2DArray",
    213: "Sprite",
    224: "RectTransform",
    329: "VideoClip",
    687078895: "SpriteAtlas",
}


class UnityRsAdapterError(RuntimeError):
    """Base class for errors raised at the application/backend boundary."""


class UnityRsLoadError(UnityRsAdapterError):
    """A bundle could not be loaded by unity-rs."""


class UnsupportedUnityObjectError(UnityRsAdapterError):
    """The application requested an object shape not covered by the adapter."""


class InvalidImageDimensions(UnsupportedUnityObjectError):
    """An image reports dimensions that cannot produce a valid output file."""


class MissingContainerError(UnityRsAdapterError):
    """An object has no resolved container path."""


class UnsupportedReferenceError(UnityRsAdapterError):
    """A reference cannot be resolved from the loaded collection."""


@dataclass(frozen=True, slots=True)
class UnityObjectEntry:
    """Stable identity and metadata for one serialized Unity object."""

    file_index: int
    object_index: int
    path_id: int
    class_id: int
    name: str | None
    container: str | None
    source_path: str


@dataclass(frozen=True, slots=True)
class CollectionFileIdentity:
    """Portable identity of one serialized file inside a loaded collection.

    ``bundle_name`` is the caller-chosen input name (the plan's bundle
    identity) and ``cab_name`` is the serialized file's own ``CAB-…`` name
    read from the binding.  Both survive reordering of the inputs, unlike
    the positional ``file_index``.
    """

    file_index: int
    bundle_name: str
    cab_name: str
    unity_version: str | None


class CollectionExternalReference:
    """Outcome of mapping one PPtr ``m_FileID`` through the real externals."""

    __slots__ = ("kind", "target_file_index", "dependency_name")

    def __init__(
        self,
        kind: str,
        target_file_index: int | None = None,
        dependency_name: str | None = None,
    ) -> None:
        self.kind = kind
        self.target_file_index = target_file_index
        self.dependency_name = dependency_name


SAME_FILE_REFERENCE = "same_file"
RESOLVED_EXTERNAL_REFERENCE = "resolved_external"
UNKNOWN_EXTERNAL_REFERENCE = "unknown_external"

_NATIVE_EXTERNAL_PAGE_SIZE = 4096
_MAX_NATIVE_EXTERNALS_PER_FILE = 65_536
_MAX_NATIVE_EXTERNALS_TOTAL = 262_144
_MAX_NATIVE_EXTERNAL_PATH_BYTES_PER_FILE = 16 * 1024 * 1024
_MAX_NATIVE_EXTERNAL_PATH_BYTES_TOTAL = 64 * 1024 * 1024


class _NativeExternalSnapshotDiscarded(Exception):
    """The complete native external snapshot must be dropped fail-closed."""


def _utf8_byte_length_within_limit(value: str, byte_limit: int) -> int | None:
    """Return exact UTF-8 bytes up to a limit, without allocating an encoded copy."""

    byte_count = 0
    for character in value:
        code_point = ord(character)
        if 0xD800 <= code_point <= 0xDFFF:
            return None
        if code_point < 0x80:
            byte_count += 1
        elif code_point < 0x800:
            byte_count += 2
        elif code_point < 0x10000:
            byte_count += 3
        else:
            byte_count += 4
        if byte_count > byte_limit:
            return None
    return byte_count


class _NativeExternalTotals:
    """Collection-wide native external budget usage, charged even by failed files."""

    __slots__ = ("count", "path_bytes")

    def __init__(self) -> None:
        self.count = 0
        self.path_bytes = 0


def _checked_native_external_page_count(
    page: Any, page_limit: int, file_count: int, totals: _NativeExternalTotals
) -> int:
    if not isinstance(page, (list, tuple)):
        raise TypeError("native external page must be a list or tuple")
    if len(page) > page_limit:
        raise ValueError("native external page exceeds its requested limit")
    if totals.count + len(page) > _MAX_NATIVE_EXTERNALS_TOTAL:
        raise _NativeExternalSnapshotDiscarded
    totals.count += len(page)
    next_file_count = file_count + len(page)
    if next_file_count > _MAX_NATIVE_EXTERNALS_PER_FILE:
        raise ValueError("native external per-file count limit exceeded")
    return next_file_count


def _append_native_external_rows(
    page: Sequence[Any],
    offset: int,
    rows: list[tuple[int, str]],
    file_path_bytes: int,
    totals: _NativeExternalTotals,
) -> int:
    for page_index, row in enumerate(page):
        expected_file_id = offset + page_index + 1
        file_id = getattr(row, "file_id", None)
        path = getattr(row, "path", None)
        if type(file_id) is not int or file_id != expected_file_id:
            raise ValueError("native external IDs are duplicate or incomplete")
        if not isinstance(path, str):
            raise TypeError("native external path must be a string")

        file_bytes_remaining = _MAX_NATIVE_EXTERNAL_PATH_BYTES_PER_FILE - file_path_bytes
        total_bytes_remaining = _MAX_NATIVE_EXTERNAL_PATH_BYTES_TOTAL - totals.path_bytes
        path_bytes = _utf8_byte_length_within_limit(
            path, min(file_bytes_remaining, total_bytes_remaining)
        )
        if path_bytes is None:
            raise _NativeExternalSnapshotDiscarded
        totals.path_bytes += path_bytes
        file_path_bytes += path_bytes

        rows.append((file_id, path))
    return file_path_bytes


def _check_native_external_table_end(
    read_page: Callable[..., Any], file_index: int, offset: int, page: Sequence[Any]
) -> None:
    if not page:
        return
    trailing_page = read_page(
        file_index,
        offset=offset,
        limit=1,
    )
    if not isinstance(trailing_page, (list, tuple)) or trailing_page:
        raise ValueError("native external table ended before its final page")


def _read_native_external_table(
    read_page: Callable[..., Any], file_index: int, totals: _NativeExternalTotals
) -> tuple[tuple[int, str], ...]:
    rows: list[tuple[int, str]] = []
    offset = 0
    file_count = 0
    file_path_bytes = 0
    while True:
        remaining_file_count = _MAX_NATIVE_EXTERNALS_PER_FILE - file_count
        remaining_total_count = _MAX_NATIVE_EXTERNALS_TOTAL - totals.count
        page_limit = min(
            _NATIVE_EXTERNAL_PAGE_SIZE,
            max(1, remaining_file_count),
            max(1, remaining_total_count),
        )
        page = read_page(
            file_index,
            offset=offset,
            limit=page_limit,
        )
        file_count = _checked_native_external_page_count(page, page_limit, file_count, totals)
        file_path_bytes = _append_native_external_rows(page, offset, rows, file_path_bytes, totals)
        offset += len(page)
        if len(page) < page_limit:
            _check_native_external_table_end(read_page, file_index, offset, page)
            break
    return tuple(rows)


class CollectionFileTable:
    """File identities and serialized external slots with explicit resolution rules.

    PPtr ``m_FileID`` values index the *source file's* external list. The
    currently pinned unity-rs API does not expose serialized
    ``m_Externals``. A future ``file_external_page`` API is read for diagnostic
    paths and slots only; paths alone never establish target identity.
    AssetBundle ``dependencies`` are not that table. Callers may also inject
    verified serialized externals; without an injected mapping, native paths
    remain unresolved.
    """

    def __init__(
        self,
        environment: UnityRsEnvironment,
        *,
        serialized_externals: Mapping[int, Sequence[str]] | None = None,
    ) -> None:
        file_meta = self._native_file_metadata(environment)
        known_file_indices = set(file_meta)
        known_file_indices.update(obj.file_index for obj in environment.objects)
        native_external_indices: set[int] = set()
        if serialized_externals is not None:
            external_snapshot = self._validated_serialized_externals(
                serialized_externals, known_file_indices
            )
        else:
            external_snapshot = self._native_serialized_externals(environment, known_file_indices)
            native_external_indices.update(external_snapshot)

        identities: list[CollectionFileIdentity] = []
        by_bundle_name: dict[str, set[int]] = {}
        by_cab: dict[str, set[int]] = {}
        externals: dict[int, tuple[tuple[int, str], ...]] = {}
        for obj in environment.objects:
            if obj.file_index in externals:
                continue
            identity = self._file_identity(obj, file_meta)
            identities.append(identity)
            by_bundle_name.setdefault(identity.bundle_name, set()).add(identity.file_index)
            by_cab.setdefault(identity.cab_name, set()).add(identity.file_index)
            externals[obj.file_index] = external_snapshot.get(obj.file_index, ())
        for file_index, rows in external_snapshot.items():
            externals.setdefault(file_index, rows)
        self.identities: tuple[CollectionFileIdentity, ...] = tuple(
            sorted(identities, key=lambda value: value.file_index)
        )
        self._by_bundle_name = {
            name: frozenset(indices) for name, indices in by_bundle_name.items()
        }
        self._by_cab = {name: frozenset(indices) for name, indices in by_cab.items()}
        self._externals = externals
        self._native_external_indices = frozenset(native_external_indices)

    @staticmethod
    def _validated_serialized_externals(
        serialized_externals: Mapping[int, Sequence[str]], known_file_indices: set[int]
    ) -> dict[int, tuple[tuple[int, str], ...]]:
        if not isinstance(serialized_externals, Mapping):
            raise TypeError("serialized_externals must be a mapping of file indices to names")
        external_snapshot: dict[int, tuple[tuple[int, str], ...]] = {}
        for file_index, entries in serialized_externals.items():
            if type(file_index) is not int:
                raise TypeError("serialized external file indices must be integers")
            if file_index not in known_file_indices:
                raise ValueError(f"serialized external file index {file_index} is not loaded")
            names = CollectionFileTable._validated_external_names(file_index, entries)
            external_snapshot[file_index] = tuple(enumerate(names, start=1))
        return external_snapshot

    @staticmethod
    def _validated_external_names(file_index: int, entries: Any) -> tuple[str, ...]:
        if isinstance(entries, (str, bytes, bytearray)) or not isinstance(entries, Sequence):
            raise TypeError(
                f"serialized externals for file {file_index} must be a sequence of names"
            )
        names = tuple(entries)
        for name in names:
            if not isinstance(name, str):
                raise TypeError("serialized external entries must be strings")
            if not name.strip():
                raise ValueError("serialized external entries must be non-empty names")
        return names

    @staticmethod
    def _file_identity(obj: UnityRsObject, file_meta: dict[int, Any]) -> CollectionFileIdentity:
        source = getattr(obj._info, "source_path", "") or ""
        cab = source.split("::", 1)[1] if "::" in source else source
        meta = file_meta.get(obj.file_index)
        bundle_name = str(getattr(meta, "path", "")).split("::", 1)[0] if meta is not None else cab
        version = getattr(meta, "unity_version", None) if meta is not None else None
        return CollectionFileIdentity(
            file_index=obj.file_index,
            bundle_name=bundle_name,
            cab_name=cab,
            unity_version=str(version) if version else None,
        )

    @staticmethod
    def _native_file_metadata(environment: UnityRsEnvironment) -> dict[int, Any]:
        files = getattr(environment.studio, "files", None)
        if not callable(files):
            return {}
        try:
            metadata: dict[int, Any] = {}
            for info in cast(Iterable[Any], files()):
                file_index = getattr(info, "index", None)
                if type(file_index) is not int or file_index < 0 or file_index in metadata:
                    return {}
                metadata[file_index] = info
            return metadata
        except Exception:  # NOSONAR - metadata is an enhancement, never required
            return {}

    @staticmethod
    def _native_serialized_externals(
        environment: UnityRsEnvironment, file_indices: set[int]
    ) -> dict[int, tuple[tuple[int, str], ...]]:
        """Read bounded native external diagnostics, omitting incomplete files.

        Budgets bound the retained snapshot. The native binding materializes each
        requested page before Python can enforce them, so they do not impose a
        strict peak-memory limit on FFI page creation.
        """

        try:
            read_page = getattr(environment.studio, "file_external_page", None)
        except Exception:  # NOSONAR - optional native metadata is fail-closed
            return {}
        if not callable(read_page):
            return {}

        externals: dict[int, tuple[tuple[int, str], ...]] = {}
        totals = _NativeExternalTotals()
        for file_index in sorted(file_indices):
            try:
                externals[file_index] = _read_native_external_table(read_page, file_index, totals)
            except _NativeExternalSnapshotDiscarded:
                return {}
            except Exception:  # NOSONAR - partial tables must never be resolved
                continue
        return externals

    def identity_for(self, file_index: int) -> CollectionFileIdentity | None:
        for identity in self.identities:
            if identity.file_index == file_index:
                return identity
        return None

    def externals_of(self, file_index: int) -> tuple[str, ...]:
        """Return serialized external paths in their original slot order."""
        return tuple(path for _file_id, path in self._externals.get(file_index, ()))

    def resolve_file_id(self, source_file_index: int, file_id: int) -> CollectionExternalReference:
        """Resolve an injected external mapping; native paths remain diagnostic only."""
        externals = self._externals.get(source_file_index, ())
        if type(file_id) is not int or file_id <= 0:
            return CollectionExternalReference(UNKNOWN_EXTERNAL_REFERENCE)
        position = file_id - 1
        if position >= len(externals):
            return CollectionExternalReference(UNKNOWN_EXTERNAL_REFERENCE)
        external_id, dependency_name = externals[position]
        if external_id != file_id:
            return CollectionExternalReference(UNKNOWN_EXTERNAL_REFERENCE)
        if source_file_index in self._native_external_indices:
            return CollectionExternalReference(UNKNOWN_EXTERNAL_REFERENCE)
        targets = self._by_bundle_name.get(dependency_name, frozenset()) | self._by_cab.get(
            dependency_name, frozenset()
        )
        if len(targets) != 1:
            return CollectionExternalReference(
                UNKNOWN_EXTERNAL_REFERENCE, dependency_name=dependency_name
            )
        target = next(iter(targets))
        return CollectionExternalReference(
            RESOLVED_EXTERNAL_REFERENCE,
            target_file_index=target,
            dependency_name=dependency_name,
        )


@dataclass(frozen=True, slots=True)
class AudioPayload:
    """One bounded payload returned for a Unity ``AudioClip``."""

    name: str
    extension: str
    payload_kind: str
    data: bytes


@dataclass(frozen=True, slots=True)
class ModelFilePayload:
    file_name: str
    data: bytes


@dataclass(frozen=True, slots=True)
class FbxPayload:
    fbx: bytes
    textures: tuple[ModelFilePayload, ...]
    skipped: tuple[str, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.fbx, bytes) or not self.fbx:
            raise UnsupportedUnityObjectError("FBX payload must be non-empty bytes")
        seen: set[str] = set()
        for texture in self.textures:
            if (
                not isinstance(texture.file_name, str)
                or not texture.file_name
                or texture.file_name in {".", ".."}
                or any(char in texture.file_name for char in "\x00/\\")
                or not isinstance(texture.data, bytes)
            ):
                raise UnsupportedUnityObjectError("invalid FBX texture payload")
            key = texture.file_name.casefold()
            if key in seen:
                raise UnsupportedUnityObjectError("duplicate FBX texture filename")
            seen.add(key)
        if any(not isinstance(item, str) for item in self.skipped):
            raise UnsupportedUnityObjectError("invalid skipped FBX texture entry")


class _TypeInfo:
    __slots__ = ("name",)

    def __init__(self, name: str) -> None:
        self.name = name


class _AttrDict(dict[str, Any]):
    """Dict preserving UnityPy-style attribute access for legacy algorithms."""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


class _PPtr(_AttrDict):
    """A dict-shaped PPtr with bounded resolution in the current environment."""

    def __init__(
        self,
        file_id: int,
        path_id: int,
        resolver: Callable[[int, int], "UnityRsObject | None"],
    ) -> None:
        super().__init__(m_FileID=file_id, m_PathID=path_id)
        self._file_id = file_id
        self._path_id = path_id
        self._resolver = resolver

    def deref(self) -> "UnityRsObject | None":
        return self._resolver(self._file_id, self._path_id)


def _convert_value(
    value: Any,
    resolver: Callable[[int, int], "UnityRsObject | None"],
) -> Any:
    if isinstance(value, dict):
        if set(value) == {"m_FileID", "m_PathID"}:
            file_id = value["m_FileID"]
            path_id = value["m_PathID"]
            if isinstance(file_id, int) and isinstance(path_id, int):
                return _PPtr(file_id, path_id, resolver)
        result = _AttrDict()
        for key, child in value.items():
            result[key] = _convert_value(child, resolver)
        return result
    if isinstance(value, list):
        return [_convert_value(child, resolver) for child in value]
    return value


def _rgba_image(value: Any) -> Image.Image:
    width = getattr(value, "width", None)
    height = getattr(value, "height", None)
    pixels = getattr(value, "rgba", None)
    if not isinstance(width, int) or not isinstance(height, int):
        raise UnsupportedUnityObjectError("unity-rs image reader did not return width and height")
    if width <= 0 or height <= 0:
        raise InvalidImageDimensions(f"unity-rs image has invalid dimensions {width}x{height}")
    if not isinstance(pixels, bytes):
        raise UnsupportedUnityObjectError(
            "unity-rs image reader did not return width, height and RGBA bytes"
        )
    expected = width * height * 4
    if len(pixels) != expected:
        raise UnsupportedUnityObjectError(
            f"unity-rs image returned {len(pixels)} bytes, expected {expected}"
        )
    return Image.frombytes("RGBA", (width, height), pixels)


@dataclass(slots=True)
class RenderedImage:
    """One decoded RGBA texture that keeps its native handle for Rust encoding.

    The native ``unity_rs.RgbaImage`` encoders (notably PNG with the ``fast``
    compression profile) are far faster than round-tripping through PIL, so the
    extraction pipeline keeps this wrapper until the moment a specific output
    format is written.  ``to_pil`` converts lazily for formats that stay on the
    PIL side (lossy WebP).
    """

    native: Any
    width: int
    height: int
    _pil: Image.Image | None = field(default=None, repr=False)

    def encode_png(self, compression: str | int = "fast") -> bytes | None:
        """Encode to PNG in Rust; ``None`` when the native encoder is missing."""
        encode = getattr(self.native, "encode", None)
        if encode is None:
            return None
        return encode("png", compression=compression)

    def to_pil(self) -> Image.Image:
        if self._pil is None:
            self._pil = _rgba_image(self.native)
        return self._pil


def _rendered_image(value: Any) -> RenderedImage:
    width = getattr(value, "width", None)
    height = getattr(value, "height", None)
    if not isinstance(width, int) or not isinstance(height, int):
        raise UnsupportedUnityObjectError("unity-rs image reader did not return width and height")
    if width <= 0 or height <= 0:
        raise InvalidImageDimensions(f"unity-rs image has invalid dimensions {width}x{height}")
    # Pixel-buffer validation is deferred: pulling ``value.rgba`` here would
    # copy the whole frame across the FFI boundary even when the image is
    # encoded natively and the bytes are never needed on the Python side.
    # ``to_pil`` still validates through ``_rgba_image``.
    return RenderedImage(native=value, width=width, height=height)


def _is_empty_image_error(exc: NotImplementedError) -> bool:
    message = str(exc).lower()
    return ("texture2d 0x0 carries no image data" in message) or (
        "sprite 0x0 carries no image data" in message
    )


def _read_native_image(reader: Callable[[], Any]) -> RenderedImage:
    try:
        return _rendered_image(reader())
    except NotImplementedError as exc:
        if _is_empty_image_error(exc):
            raise InvalidImageDimensions(str(exc)) from exc
        raise


def _texture_supersedes(texture: UnityRsObject, other: UnityRsObject) -> bool:
    """Whether a Texture2D keeps its container path against a same-path Sprite.

    A PNG imported as a Sprite is listed twice under one path: the Texture2D
    and a Sprite made from it. The Sprite renders only its tight texture rect,
    which drops the transparent margin and the image's offset in its canvas
    (``bonds_honor/character/chr_sd_*`` came out 140x110 instead of 160x136).
    RawImage consumers draw the whole texture, so export the texture.
    """
    return texture.class_id == 28 and other.class_id == 213


class UnityRsEnvironment:
    """Loaded bundle collection with the narrow interface used by extraction."""

    def __init__(self, studio: unity_rs.UnityRs) -> None:
        self._studio = studio
        native_objects = sorted(
            studio.objects(), key=lambda value: (value.file_index, value.object_index)
        )
        self.objects = [UnityRsObject(self, value) for value in native_objects]
        self._by_identity = {(obj.file_index, obj.path_id): obj for obj in self.objects}
        self.container: dict[str, UnityRsObject] = {}
        self._container_paths: dict[tuple[int, int], str] = {}

        read_asset_bundle = getattr(studio, "read_asset_bundle", None)
        if read_asset_bundle is not None:
            self._load_asset_bundle_containers(read_asset_bundle)

        # Some serialized files do not carry an AssetBundle container table.
        # Preserve the native ObjectInfo hint as a fallback for those inputs.
        if not self.container:
            self._load_object_containers()

    def _register_container_item(self, item: Any, source_file_index: int) -> None:
        if not isinstance(item, tuple) or len(item) != 4:
            return
        container_path, _preload_index, _preload_size, reference = item
        if (
            not isinstance(container_path, str)
            or not isinstance(reference, tuple)
            or len(reference) != 2
        ):
            return
        file_id, path_id = reference
        if type(file_id) is not int or type(path_id) is not int:
            return
        # unity-rs exposes the container target as the owner's PPtr
        # (file_id, path_id), not as a collection-global file identity.
        # Only same-file PPtrs can be resolved without the serialized external table.
        if file_id != 0 or path_id == 0:
            return
        identity = (source_file_index, path_id)
        target = self._by_identity.get(identity)
        if target is None:
            return
        current = self.container.get(container_path)
        if current is None or not _texture_supersedes(current, target):
            self.container[container_path] = target
        self._container_paths[identity] = container_path

    def _load_asset_bundle_containers(self, read_asset_bundle: Callable) -> None:
        for obj in self.objects:
            if obj.class_id != 142:
                continue
            for item in read_asset_bundle(obj.file_index, obj.path_id).container:
                self._register_container_item(item, obj.file_index)

    def _load_object_containers(self) -> None:
        for obj in self.objects:
            if obj.container is None:
                continue
            current = self.container.get(obj.container)
            if current is None or _texture_supersedes(obj, current):
                self.container[obj.container] = obj

    @property
    def studio(self) -> unity_rs.UnityRs:
        return self._studio

    def resolve_reference(
        self, file_id: int, path_id: int, source_file_index: int
    ) -> UnityRsObject | None:
        if file_id != 0:
            # The binding exposes cross-file identity in ObjectInfo, but does
            # not expose each serialized file's external table.  Never guess
            # the target file for a non-zero file ID. Callers must opt into a
            # collection-level resolver before dereferencing such a pointer.
            raise UnsupportedReferenceError(
                f"cannot resolve non-zero PPtr file ID {file_id} from file {source_file_index}"
            )
        return self._by_identity.get((source_file_index, path_id))

    def object_by_identity(self, file_index: int, path_id: int) -> UnityRsObject | None:
        return self._by_identity.get((file_index, path_id))


class UnityRsObject:
    """Application wrapper around one native ``ObjectInfo``."""

    __slots__ = ("_environment", "_info", "_read_cache")

    def __init__(self, environment: UnityRsEnvironment, info: Any) -> None:
        self._environment = environment
        self._info = info
        self._read_cache: Any = _UNREAD

    @property
    def file_index(self) -> int:
        return self._info.file_index

    @property
    def object_index(self) -> int:
        return self._info.object_index

    @property
    def path_id(self) -> int:
        return self._info.path_id

    @property
    def class_id(self) -> int:
        return self._info.class_id

    @property
    def name(self) -> str | None:
        return self._info.name

    @property
    def container(self) -> str | None:
        return self._environment._container_paths.get(
            (self.file_index, self.path_id), self._info.container
        )

    @property
    def source_path(self) -> str:
        return self._info.source_path

    @property
    def type(self) -> _TypeInfo:
        return _TypeInfo(CLASS_ID_NAMES.get(self.class_id, str(self.class_id)))

    @property
    def serialized_type(self) -> Any:
        # The old caller uses this only as a capability probe before asking
        # read_typetree().  unity-rs performs the actual validation there.
        return SimpleNamespace(node=True)

    def entry(self) -> UnityObjectEntry:
        return UnityObjectEntry(
            file_index=self.file_index,
            object_index=self.object_index,
            path_id=self.path_id,
            class_id=self.class_id,
            name=self.name,
            container=self.container,
            source_path=self.source_path,
        )

    def _read_typetree_json(self) -> tuple[dict[str, Any], str | bytes]:
        raw = self._environment.studio.read_type_tree_json(self.file_index, self.path_id)
        tree = orjson.loads(raw)
        if not isinstance(tree, dict):
            raise UnsupportedUnityObjectError(f"TypeTree for {self.path_id} is not an object")
        return tree, raw

    def read_typetree(self) -> dict[str, Any]:
        return self._read_typetree_json()[0]

    def read_typetree_with_digest(self) -> tuple[dict[str, Any], Digest]:
        """Read the TypeTree and digest the JSON text the binding returned.

        The digest covers the UTF-8 bytes of that text before ``orjson`` parses it, so it
        names the native JSON, not any later serialization of the parsed tree.
        """

        tree, raw = self._read_typetree_json()
        return tree, Digest.of(raw.encode("utf-8") if isinstance(raw, str) else bytes(raw))

    def read(self) -> Any:
        if self._read_cache is not _UNREAD:
            return self._read_cache

        studio = self._environment.studio
        if self.class_id == 49:
            value = _TextAsset(
                name=self.name or "",
                script=studio.read_text(self.file_index, self.path_id),
                path_id=self.path_id,
            )
        elif self.class_id == 28:
            value = _TextureAsset(
                _read_native_image(lambda: studio.read_texture(self.file_index, self.path_id))
            )
        elif self.class_id == 213:
            value = _SpriteAsset(
                _read_native_image(lambda: studio.read_sprite(self.file_index, self.path_id))
            )
        elif self.class_id == 187:
            native_images = studio.read_texture_array(self.file_index, self.path_id)
            value = _TextureArrayAsset([_rendered_image(image) for image in native_images])
        elif self.class_id == 83:
            native = studio.read_audio_clip(self.file_index, self.path_id)
            value = _AudioClipAsset(
                name=native.name,
                extension=native.extension,
                payload_kind=native.payload_kind,
                data=native.data,
            )
        else:
            value = _convert_value(
                self.read_typetree(),
                lambda file_id, path_id: self._environment.resolve_reference(
                    file_id, path_id, self.file_index
                ),
            )
        self._read_cache = value
        return value

    def read_image(self) -> RenderedImage:
        if self.class_id == 28:
            return _read_native_image(
                lambda: self._environment.studio.read_texture(self.file_index, self.path_id)
            )
        if self.class_id == 213:
            return _read_native_image(
                lambda: self._environment.studio.read_sprite(self.file_index, self.path_id)
            )
        raise UnsupportedUnityObjectError(
            f"object class {self.type.name} does not provide a single image"
        )

    def read_texture_array_images(self) -> list[RenderedImage]:
        if self.class_id != 187:
            raise UnsupportedUnityObjectError(
                f"object class {self.type.name} is not a Texture2DArray"
            )
        return [
            _rendered_image(image)
            for image in self._environment.studio.read_texture_array(self.file_index, self.path_id)
        ]

    def read_audio_payload(self) -> AudioPayload:
        if self.class_id != 83:
            raise UnsupportedUnityObjectError(f"object class {self.type.name} is not an AudioClip")
        value = self._environment.studio.read_audio_clip(self.file_index, self.path_id)
        return AudioPayload(value.name, value.extension, value.payload_kind, value.data)


class _Unread:
    pass


_UNREAD = _Unread()


@dataclass(slots=True)
class _TextAsset:
    name: str
    script: bytes
    path_id: int

    @property
    def m_Name(self) -> str:  # NOSONAR - Unity serialized field compatibility
        return self.name

    @property
    def m_Script(self) -> str:  # NOSONAR - Unity serialized field compatibility
        return self.script.decode("utf-8", "surrogateescape")


@dataclass(slots=True)
class _TextureAsset:
    image: RenderedImage


@dataclass(slots=True)
class _SpriteAsset:
    image: RenderedImage


@dataclass(slots=True)
class _TextureArrayAsset:
    images: list[RenderedImage]


@dataclass(slots=True)
class _AudioClipAsset:
    name: str
    extension: str
    payload_kind: str
    data: bytes

    @property
    def samples(self) -> dict[str, bytes]:
        extension = self.extension
        if extension and not extension.startswith("."):
            extension = f".{extension}"
        filename = self.name
        if extension and not filename.lower().endswith(extension.lower()):
            filename += extension
        return {filename: self.data}


def load_bundle(
    path_or_bytes: str | Path | bytes,
    unity_version: str | None,
) -> UnityRsEnvironment:
    """Load one Unity bundle with an explicit project Unity version."""

    if not isinstance(unity_version, str) or not unity_version.strip():
        raise UnityRsLoadError("unity-rs bundle loading requires UNITY_VERSION")
    try:
        if isinstance(path_or_bytes, bytes):
            studio = unity_rs.UnityRs.from_bytes(path_or_bytes, unity_version=unity_version)
        else:
            studio = unity_rs.UnityRs(path_or_bytes, unity_version=unity_version)
        return UnityRsEnvironment(studio)
    except Exception as exc:
        raise UnityRsLoadError(f"failed to load Unity bundle {path_or_bytes!s}: {exc}") from exc


@dataclass(frozen=True, slots=True)
class LoadedBundleSnapshot:
    """A bundle loaded from owned, digest-verified bytes, with the loader's own provenance."""

    environment: UnityRsEnvironment
    sha256: str
    size: int
    entries: tuple[EntryRecord, ...]
    loader_name: str
    loader_version: str
    budget: dict[str, int]
    usage: dict[str, int]


def _entry_record(index: int, entry: Any) -> EntryRecord:
    kind = entry.kind
    if kind not in {ENTRY_SERIALIZED_FILE, ENTRY_RESOURCE}:
        raise UnityRsLoadError(f"snapshot entry {index} has an unknown kind {kind!r}")
    return EntryRecord(
        entry_ordinal=entry.entry_ordinal,
        entry_size=entry.entry_size,
        kind=kind,
        file_index=entry.file_index,
        resource_index=entry.resource_index,
    )


def load_bundle_snapshot(
    data: bytes,
    expected_sha256: str,
    unity_version: str | None,
    *,
    label: str,
) -> LoadedBundleSnapshot:
    """Load ``data`` through unity-rs' bounded, digest-verified snapshot loader.

    This needs the ``UnityFsSnapshot`` Python binding described in
    ``docs/MODEL3D_EVIDENCE_PATH_DESIGN.md`` (slice 1). Until a unity-rs release provides it the
    function raises instead of falling back to the path loader, because a fallback would give
    extraction outputs without the evidence the caller asked for.
    """

    if not isinstance(unity_version, str) or not unity_version.strip():
        raise UnityRsLoadError("unity-rs snapshot loading requires UNITY_VERSION")
    loader_version = adapter_version()
    if not loader_version:
        raise UnityRsLoadError("the installed unity-rs does not report its version")
    snapshot_type = getattr(unity_rs, "UnityFsSnapshot", None)
    if snapshot_type is None:
        raise UnityRsLoadError(
            "the installed unity-rs has no UnityFsSnapshot binding; the model3d evidence path "
            "needs a release that provides it"
        )
    try:
        snapshot = snapshot_type.load(
            data,
            bytes.fromhex(expected_sha256),
            unity_version=unity_version,
            label=label,
        )
        return LoadedBundleSnapshot(
            environment=UnityRsEnvironment(snapshot.studio),
            sha256=bytes(snapshot.sha256).hex(),
            size=snapshot.size,
            entries=tuple(
                _entry_record(index, item) for index, item in enumerate(snapshot.entries)
            ),
            loader_name="unity-rs.UnityFsSnapshot.load",
            loader_version=loader_version,
            budget=dict(snapshot.budget),
            usage=dict(snapshot.usage),
        )
    except UnityRsAdapterError:
        raise
    except Exception as exc:
        raise UnityRsLoadError(f"failed to load Unity bundle snapshot {label}: {exc}") from exc


def load_collection(
    named_bundles: Sequence[tuple[str, bytes]],
    unity_version: str | None,
) -> UnityRsEnvironment:
    """Load named bundles as one cross-reference-capable collection.

    Inputs are sorted by name before being handed to the binding so the
    positional ``file_index`` values are deterministic for a given input set.
    Names must be non-empty and unique; they become the portable bundle
    identities exposed through :class:`CollectionFileTable`.
    """

    if not isinstance(unity_version, str) or not unity_version.strip():
        raise UnityRsLoadError("unity-rs collection loading requires UNITY_VERSION")
    prepared: list[tuple[str, bytes]] = []
    seen: set[str] = set()
    for name, payload in named_bundles:
        if not isinstance(name, str) or not name.strip():
            raise UnityRsLoadError("collection input names must be non-empty strings")
        if name in seen:
            raise UnityRsLoadError(f"duplicate collection input name: {name}")
        if not isinstance(payload, (bytes, bytearray)):
            raise UnityRsLoadError(f"collection input {name!r} must be bytes")
        seen.add(name)
        prepared.append((name, bytes(payload)))
    if not prepared:
        raise UnityRsLoadError("collection loading requires at least one input bundle")
    prepared.sort(key=lambda item: item[0])
    try:
        studio = unity_rs.UnityRs.from_memory_files(prepared, unity_version=unity_version)
    except Exception as exc:
        names = [name for name, _ in prepared]
        raise UnityRsLoadError(
            f"failed to load Unity collection from {len(names)} input(s): {exc}"
        ) from exc
    return UnityRsEnvironment(studio)


def build_collection_file_table(
    environment: UnityRsEnvironment,
    *,
    serialized_externals: Mapping[int, Sequence[str]] | None = None,
) -> CollectionFileTable:
    """Build file identities, optionally injecting verified serialized externals."""

    return CollectionFileTable(environment, serialized_externals=serialized_externals)


def adapter_version() -> str | None:
    """Version of the native unity-rs binding backing this adapter."""

    return getattr(unity_rs, "__version__", None)


def iter_container_items(
    environment: UnityRsEnvironment,
) -> Iterator[tuple[str, UnityRsObject]]:
    """Yield container entries in stable object-table order."""

    yield from environment.container.items()


def read_type_tree(entry: UnityRsObject) -> dict[str, Any]:
    return entry.read_typetree()


def read_text_bytes(entry: UnityRsObject) -> bytes:
    if entry.class_id != 49:
        raise UnsupportedUnityObjectError(f"object class {entry.type.name} is not a TextAsset")
    return entry._environment.studio.read_text(entry.file_index, entry.path_id)


def read_font_bytes(entry: UnityRsObject) -> bytes:
    """Read embedded Font bytes without consulting its serialized TypeTree."""
    if entry.class_id != 128:
        raise UnsupportedUnityObjectError(f"object class {entry.type.name} is not a Font")
    native = entry._environment.studio.read_font(entry.file_index, entry.path_id)
    data = native if isinstance(native, bytes) else getattr(native, "data", None)
    if not isinstance(data, bytes):
        raise UnsupportedUnityObjectError("unity-rs font reader did not return binary data")
    return data


def read_image(entry: UnityRsObject) -> RenderedImage:
    return entry.read_image()


def read_texture_array_images(entry: UnityRsObject) -> list[RenderedImage]:
    return entry.read_texture_array_images()


def read_audio_clip(entry: UnityRsObject) -> AudioPayload:
    return entry.read_audio_payload()


def has_mesh_scene(environment: UnityRsEnvironment) -> bool:
    """Return whether the loaded bundle contains a scene node with a mesh."""
    return any(getattr(node, "mesh", None) is not None for node in environment.studio.scene())


def read_fbx_with_textures(
    environment: UnityRsEnvironment, texture_format: str = "png"
) -> FbxPayload:
    native = environment.studio.read_fbx_with_textures(texture_format=texture_format)
    textures = tuple(ModelFilePayload(item.file_name, item.data) for item in native.textures)
    skipped = tuple(native.skipped)
    return FbxPayload(native.fbx, textures, skipped)


__all__ = [
    "AudioPayload",
    "CollectionExternalReference",
    "CollectionFileIdentity",
    "CollectionFileTable",
    "ModelFilePayload",
    "FbxPayload",
    "CLASS_ID_NAMES",
    "RESOLVED_EXTERNAL_REFERENCE",
    "SAME_FILE_REFERENCE",
    "UNKNOWN_EXTERNAL_REFERENCE",
    "InvalidImageDimensions",
    "MissingContainerError",
    "RenderedImage",
    "UnsupportedReferenceError",
    "UnsupportedUnityObjectError",
    "UnityObjectEntry",
    "UnityRsAdapterError",
    "UnityRsEnvironment",
    "UnityRsLoadError",
    "UnityRsObject",
    "adapter_version",
    "build_collection_file_table",
    "iter_container_items",
    "load_bundle",
    "load_collection",
    "has_mesh_scene",
    "read_fbx_with_textures",
    "read_audio_clip",
    "read_image",
    "read_text_bytes",
    "read_font_bytes",
    "read_texture_array_images",
    "read_type_tree",
]
