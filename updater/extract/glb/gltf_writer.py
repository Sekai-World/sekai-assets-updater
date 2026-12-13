"""Minimal deterministic glTF 2.0 / GLB writer for streaming Live GLB export.

Controlled-writer strategy (roadmap Phase 4, #38): the exporter builds the
whole glTF document and binary buffer in memory with fixed ordering and
fixed encodings, then serializes once.  No third-party glTF library is
involved, so identical inputs always produce byte-identical output.

Encodings (fixed by contract):
- positions: FLOAT32 VEC3, normals: FLOAT32 VEC3, texcoords: FLOAT32 VEC2
- indices: UNSIGNED_INT SCALAR
- JOINTS_0: UNSIGNED_SHORT VEC4, WEIGHTS_0: FLOAT VEC4
- JSON: orjson with sorted keys, padded with 0x20 to 4 bytes
- BIN: zero-padded to 4 bytes
"""

from __future__ import annotations

import hashlib
import struct
from typing import Any

import orjson

GLB_MAGIC = 0x46546C67  # 'glTF'
GLB_VERSION = 2
JSON_CHUNK_MAGIC = 0x4E4F534A  # 'JSON'
BIN_CHUNK_MAGIC = 0x004E4942  # 'BIN'

COMPONENT_FLOAT = 5126
COMPONENT_UNSIGNED_INT = 5125

TARGET_ARRAY_BUFFER = 34962
TARGET_ELEMENT_ARRAY_BUFFER = 34963

TYPE_VEC2 = "VEC2"
TYPE_VEC3 = "VEC3"
TYPE_VEC4 = "VEC4"
TYPE_SCALAR = "SCALAR"

# Byte widths per glTF component type (only the two used here).
_COMPONENT_SIZES = {COMPONENT_FLOAT: 4, COMPONENT_UNSIGNED_INT: 4, 5123: 2}
_TYPE_COMPONENT_COUNTS = {TYPE_VEC2: 2, TYPE_VEC3: 3, TYPE_VEC4: 4, TYPE_SCALAR: 1, "MAT4": 16}


def _pad4(size: int) -> int:
    return (4 - size % 4) % 4


class GlbScene:
    """In-memory glTF scene assembled with deterministic identities."""

    def __init__(self) -> None:
        self._bin = bytearray()
        self._accessors: list[dict[str, Any]] = []
        self._buffer_views: list[dict[str, Any]] = []
        self._meshes: list[dict[str, Any]] = []
        self._nodes: list[dict[str, Any]] = []
        self._materials: list[dict[str, Any]] = []
        self._images: list[dict[str, Any]] = []
        self._textures: list[dict[str, Any]] = []
        self._samplers: list[dict[str, Any]] = []
        self._skins: list[dict[str, Any]] = []
        self._default_material_index: int | None = None

    # -- buffer plumbing ---------------------------------------------------

    def _add_accessor(
        self,
        elements: list[tuple],
        component_type: int,
        accessor_type: str,
        *,
        bounds: bool = False,
    ) -> int:
        stride = _COMPONENT_SIZES[component_type] * _TYPE_COMPONENT_COUNTS[accessor_type]
        target = (
            TARGET_ELEMENT_ARRAY_BUFFER if accessor_type == TYPE_SCALAR else TARGET_ARRAY_BUFFER
        )
        offset = self._append_bin(b"".join(self._pack_elements(elements, component_type, stride)))
        view = {
            "buffer": 0,
            "byteOffset": offset,
            "byteLength": stride * len(elements),
            "target": target,
        }
        self._buffer_views.append(view)
        accessor: dict[str, Any] = {
            "bufferView": len(self._buffer_views) - 1,
            "componentType": component_type,
            "count": len(elements),
            "type": accessor_type,
        }
        if bounds and elements:
            accessor["min"] = [
                min(element[index] for element in elements) for index in range(len(elements[0]))
            ]
            accessor["max"] = [
                max(element[index] for element in elements) for index in range(len(elements[0]))
            ]
        self._accessors.append(accessor)
        return len(self._accessors) - 1

    def _pack_elements(self, elements, component_type: int, stride: int):
        if component_type == COMPONENT_FLOAT:
            fmt = "<" + "f" * (stride // 4)
            return [struct.pack(fmt, *element) for element in elements]
        return [struct.pack("<I", element[0]) for element in elements]

    def _append_bin(self, payload: bytes) -> int:
        self._bin.extend(b"\x00" * _pad4(len(self._bin)))
        offset = len(self._bin)
        self._bin.extend(payload)
        return offset

    def add_positions(self, positions: list[tuple[float, float, float]]) -> int:
        return self._add_accessor(positions, COMPONENT_FLOAT, TYPE_VEC3, bounds=True)

    def add_normals(self, normals: list[tuple[float, float, float]]) -> int:
        return self._add_accessor(normals, COMPONENT_FLOAT, TYPE_VEC3)

    def add_texcoords(self, uvs: list[tuple[float, float]]) -> int:
        return self._add_accessor(uvs, COMPONENT_FLOAT, TYPE_VEC2)

    def add_indices(self, indices: list[int]) -> int:
        return self._add_accessor(
            [(index,) for index in indices], COMPONENT_UNSIGNED_INT, TYPE_SCALAR
        )

    def add_default_material(self, name: str = "stage_default") -> int:
        """Phase 4 placeholder PBR material (converted materials join in #39)."""
        if self._default_material_index is None:
            self._materials.append(
                {
                    "name": name,
                    "pbrMetallicRoughness": {
                        "baseColorFactor": [0.8, 0.8, 0.8, 1.0],
                        "metallicFactor": 0.0,
                        "roughnessFactor": 1.0,
                    },
                }
            )
            self._default_material_index = len(self._materials) - 1
        return self._default_material_index

    # -- textures and skins ------------------------------------------------

    def add_image(self, png_bytes: bytes) -> int:
        """Embed one PNG payload; returns the glTF image index."""

        offset = self._append_bin(png_bytes)
        self._buffer_views.append({"buffer": 0, "byteOffset": offset, "byteLength": len(png_bytes)})
        self._images.append({"bufferView": len(self._buffer_views) - 1, "mimeType": "image/png"})
        return len(self._images) - 1

    def add_sampler(self, sampler: dict[str, Any] | None = None) -> int:
        self._samplers.append(sampler or {"wrapS": 10497, "wrapT": 10497})
        return len(self._samplers) - 1

    def add_texture(self, image_index: int, sampler_index: int = 0) -> int:
        if not self._samplers:
            self.add_sampler()  # sampler 0 is the implicit default
        self._textures.append({"sampler": sampler_index, "source": image_index})
        return len(self._textures) - 1

    def bind_material_texture(self, material_index: int, slot: str, texture_index: int) -> None:
        """Bind a converted material's placeholder slot to a real texture."""

        material = self._materials[material_index]
        if slot in material:
            material[slot]["index"] = texture_index
        else:
            pbr = material.get("pbrMetallicRoughness")
            if isinstance(pbr, dict) and slot in pbr:
                pbr[slot]["index"] = texture_index

    def add_material(self, gltf_material: dict[str, Any]) -> int:
        self._materials.append(gltf_material)
        return len(self._materials) - 1

    def add_inverse_bind_matrices(self, matrices: list[tuple[float, ...]]) -> int:
        """Add one float32 MAT4 accessor with per-joint inverse binds."""

        offset = self._append_bin(b"".join(struct.pack("<16f", *matrix) for matrix in matrices))
        self._buffer_views.append(
            {"buffer": 0, "byteOffset": offset, "byteLength": 64 * len(matrices)}
        )
        self._accessors.append(
            {
                "bufferView": len(self._buffer_views) - 1,
                "componentType": COMPONENT_FLOAT,
                "count": len(matrices),
                "type": "MAT4",
            }
        )
        return len(self._accessors) - 1

    def add_skin(self, joints: list[int], inverse_bind_accessor: int) -> int:
        self._skins.append({"joints": list(joints), "inverseBindMatrices": inverse_bind_accessor})
        return len(self._skins) - 1

    def add_vertex_skin_data(
        self,
        joint_indices: list[tuple[int, int, int, int]],
        weights: list[tuple[float, float, float, float]],
    ) -> tuple[int, int]:
        """Add JOINTS_0 (ushort) and WEIGHTS_0 (float) accessors for one mesh."""

        offset = self._append_bin(b"".join(struct.pack("<4H", *joints) for joints in joint_indices))
        self._buffer_views.append(
            {
                "buffer": 0,
                "byteOffset": offset,
                "byteLength": 8 * len(joint_indices),
                "target": TARGET_ARRAY_BUFFER,
            }
        )
        self._accessors.append(
            {
                "bufferView": len(self._buffer_views) - 1,
                "componentType": 5123,
                "count": len(joint_indices),
                "type": TYPE_VEC4,
            }
        )
        joints_accessor = len(self._accessors) - 1

        offset = self._append_bin(b"".join(struct.pack("<4f", *w) for w in weights))
        self._buffer_views.append(
            {
                "buffer": 0,
                "byteOffset": offset,
                "byteLength": 16 * len(weights),
                "target": TARGET_ARRAY_BUFFER,
            }
        )
        self._accessors.append(
            {
                "bufferView": len(self._buffer_views) - 1,
                "componentType": COMPONENT_FLOAT,
                "count": len(weights),
                "type": TYPE_VEC4,
            }
        )
        weights_accessor = len(self._accessors) - 1
        return joints_accessor, weights_accessor

    def attach_skin_to_node(
        self,
        node_index: int,
        mesh_index: int,
        skin_index: int,
        joints_accessor: int,
        weights_accessor: int,
    ) -> None:
        """Attach skin attributes to every mesh primitive and skin to its node."""

        node = self._nodes[node_index]
        if node.get("mesh") != mesh_index:
            raise ValueError("skinned node does not own the specified mesh")
        node["skin"] = skin_index
        for primitive in self._meshes[mesh_index]["primitives"]:
            primitive["attributes"]["JOINTS_0"] = joints_accessor
            primitive["attributes"]["WEIGHTS_0"] = weights_accessor

    # -- scene assembly ----------------------------------------------------

    @staticmethod
    def _validate_primitive_specs(
        primitive_specs: list[dict[str, Any]],
        positions: list[tuple[float, float, float]],
    ) -> None:
        for primitive_spec in primitive_specs:
            primitive_indices = primitive_spec.get("indices")
            primitive_material = primitive_spec.get("material_index")
            if not isinstance(primitive_indices, list):
                raise ValueError("primitive indices must be a list")
            if not isinstance(primitive_material, int) or primitive_material < 0:
                raise ValueError("primitive material_index must be a non-negative integer")
            if any(
                not isinstance(index, int) or index < 0 or index >= len(positions)
                for index in primitive_indices
            ):
                raise ValueError("primitive index is outside the mesh vertex range")

    def add_mesh(
        self,
        *,
        name: str,
        positions: list[tuple[float, float, float]],
        normals: list[tuple[float, float, float]],
        texcoords: list[tuple[float, float]],
        indices: list[int] | None = None,
        material_index: int | None = None,
        primitives: list[dict[str, Any]] | None = None,
    ) -> int:
        if len(normals) != len(positions) or len(texcoords) != len(positions):
            raise ValueError("mesh POSITION, NORMAL, and TEXCOORD_0 counts must match")
        if primitives is None:
            if indices is None or material_index is None:
                raise ValueError("add_mesh requires indices/material_index or primitives")
            primitive_specs = [{"indices": indices, "material_index": material_index}]
        else:
            if indices is not None or material_index is not None:
                raise ValueError("add_mesh cannot combine primitives with indices/material_index")
            primitive_specs = primitives
        if not primitive_specs:
            raise ValueError("mesh must contain at least one primitive")
        self._validate_primitive_specs(primitive_specs, positions)

        attributes = {
            "POSITION": self.add_positions(positions),
            "NORMAL": self.add_normals(normals),
            "TEXCOORD_0": self.add_texcoords(texcoords),
        }
        gltf_primitives = [
            {
                "attributes": dict(attributes),
                "indices": self.add_indices(spec["indices"]),
                "material": spec["material_index"],
                "mode": 4,
            }
            for spec in primitive_specs
        ]
        self._meshes.append({"name": name, "primitives": gltf_primitives})
        return len(self._meshes) - 1

    def add_node(self, node: dict[str, Any]) -> int:
        self._nodes.append(node)
        return len(self._nodes) - 1

    def attach_children(self, node_index: int, children: list[int]) -> None:
        """Set a node's child indices (ascending order enforced)."""

        self._nodes[node_index]["children"] = sorted(children)

    @property
    def node_count(self) -> int:
        return len(self._nodes)

    # -- serialization -----------------------------------------------------

    def document(self, *, root_nodes: list[int], generator: str) -> dict[str, Any]:
        doc: dict[str, Any] = {
            "asset": {"version": "2.0", "generator": generator},
            "scene": 0,
            "scenes": [{"nodes": list(root_nodes)}],
            "nodes": self._nodes,
            "accessors": self._accessors,
            "bufferViews": self._buffer_views,
            "buffers": [{"byteLength": len(self._bin)}],
        }
        if self._meshes:
            doc["meshes"] = self._meshes
        if self._materials:
            doc["materials"] = self._materials
        if self._textures:
            doc["textures"] = self._textures
        if self._images:
            doc["images"] = self._images
        if self._samplers:
            doc["samplers"] = self._samplers
        if self._skins:
            doc["skins"] = self._skins
        extensions_used = self._extensions_used()
        if extensions_used:
            doc["extensionsUsed"] = extensions_used
        return doc

    def _extensions_used(self) -> list[str]:
        """Collect extension names used by materials and their texture slots."""

        texture_slots = ("baseColorTexture", "normalTexture", "emissiveTexture")
        names: set[str] = set()
        for material in self._materials:
            names.update(material.get("extensions") or {})
            containers = [material, material.get("pbrMetallicRoughness")]
            for container in containers:
                if not isinstance(container, dict):
                    continue
                for slot in texture_slots:
                    holder = container.get(slot)
                    if isinstance(holder, dict):
                        names.update(holder.get("extensions") or {})
        return sorted(names)

    def encode(self, *, root_nodes: list[int], generator: str) -> bytes:
        """Serialize the document and binary chunk into GLB bytes."""

        self._bin.extend(b"\x00" * _pad4(len(self._bin)))
        json_bytes = orjson.dumps(
            self.document(root_nodes=root_nodes, generator=generator),
            option=orjson.OPT_SORT_KEYS,
        )
        json_padding = _pad4(len(json_bytes))
        json_bytes += b" " * json_padding

        total = 12 + 8 + len(json_bytes) + 8 + len(self._bin)
        header = struct.pack("<III", GLB_MAGIC, GLB_VERSION, total)
        json_header = struct.pack("<II", len(json_bytes), JSON_CHUNK_MAGIC)
        bin_header = struct.pack("<II", len(self._bin), BIN_CHUNK_MAGIC)
        return header + json_header + json_bytes + bin_header + bytes(self._bin)


def validate_glb_bytes(data: bytes) -> dict[str, Any]:
    """Structurally validate GLB bytes and return the parsed document.

    Enforces the reference-integrity rules an offline glTF validator applies
    to the subset this writer emits: chunk layout, accessor/bufferView bounds,
    mesh/material/node/skin references, matching vertex accessor counts, and
    POSITION min/max requirements.
    """

    if len(data) < 20:
        raise ValueError("GLB too short for header")
    magic, version, total = struct.unpack_from("<III", data, 0)
    if magic != GLB_MAGIC:
        raise ValueError("not a GLB container")
    if version != GLB_VERSION:
        raise ValueError(f"unsupported GLB version {version}")
    if total != len(data):
        raise ValueError(f"GLB length {len(data)} does not match header {total}")
    json_length, json_magic = struct.unpack_from("<II", data, 12)
    if json_magic != JSON_CHUNK_MAGIC:
        raise ValueError("first chunk is not JSON")
    if 20 + json_length > len(data):
        raise ValueError("JSON chunk exceeds container")
    document = orjson.loads(data[20 : 20 + json_length])
    if not isinstance(document, dict) or document.get("asset", {}).get("version") != "2.0":
        raise ValueError("glTF document must declare asset version 2.0")
    bin_offset = 20 + json_length
    bin_length, bin_magic = struct.unpack_from("<II", data, bin_offset)
    if bin_magic != BIN_CHUNK_MAGIC:
        raise ValueError("second chunk is not BIN")
    if bin_offset + 8 + bin_length != len(data):
        raise ValueError("BIN chunk length does not match container")
    buffers = document.get("buffers", [])
    if not buffers or buffers[0]["byteLength"] > bin_length:
        raise ValueError("buffer byteLength exceeds BIN chunk")

    views = document.get("bufferViews", [])
    accessors = document.get("accessors", [])
    position_accessors = {
        primitive["attributes"]["POSITION"]
        for mesh in document.get("meshes", [])
        for primitive in mesh["primitives"]
        if "POSITION" in primitive["attributes"]
    }
    for view in views:
        start = view["byteOffset"]
        end = start + view["byteLength"]
        if end > bin_length or start % 4:
            raise ValueError(f"bufferView out of bounds or unaligned: {view}")
    for accessor_position, accessor in enumerate(accessors):
        view = views[accessor["bufferView"]]
        stride = (
            _COMPONENT_SIZES[accessor["componentType"]] * _TYPE_COMPONENT_COUNTS[accessor["type"]]
        )
        if view["byteLength"] < stride * accessor["count"]:
            raise ValueError(f"accessor exceeds bufferView: {accessor}")
        if accessor_position in position_accessors and (
            "min" not in accessor or "max" not in accessor
        ):
            raise ValueError("POSITION accessor missing min/max")
    node_ids = set(range(len(document.get("nodes", []))))
    for node in document.get("nodes", []):
        for child in node.get("children", []):
            if child not in node_ids:
                raise ValueError(f"node references unknown child {child}")
    mesh_ids = set(range(len(document.get("meshes", []))))
    material_ids = set(range(len(document.get("materials", []))))
    for node in document.get("nodes", []):
        if "mesh" in node and node["mesh"] not in mesh_ids:
            raise ValueError(f"node references unknown mesh {node['mesh']}")
    for mesh in document.get("meshes", []):
        for primitive in mesh["primitives"]:
            if "skin" in primitive:
                raise ValueError("skin references belong on nodes, not primitives")
            if primitive["indices"] >= len(accessors):
                raise ValueError("primitive references unknown index accessor")
            for attribute, accessor_index in primitive["attributes"].items():
                if accessor_index >= len(accessors):
                    raise ValueError(f"attribute {attribute} references unknown accessor")
            attributes = primitive["attributes"]
            if "POSITION" not in attributes:
                raise ValueError("primitive is missing POSITION")
            position_count = accessors[attributes["POSITION"]]["count"]
            if any(accessors[index]["count"] != position_count for index in attributes.values()):
                raise ValueError("primitive attribute accessor counts do not match POSITION")
            has_joints = "JOINTS_0" in attributes
            has_weights = "WEIGHTS_0" in attributes
            if has_joints != has_weights:
                raise ValueError("primitive must provide both JOINTS_0 and WEIGHTS_0")
            if "material" in primitive and primitive["material"] not in material_ids:
                raise ValueError("primitive references unknown material")
    skin_ids = set(range(len(document.get("skins", []))))
    for node in document.get("nodes", []):
        if "skin" not in node:
            continue
        skin_index = node["skin"]
        if skin_index not in skin_ids:
            raise ValueError(f"node references unknown skin {skin_index}")
        if "mesh" not in node:
            raise ValueError("node with skin must reference a mesh")
        skin = document["skins"][skin_index]
        joints = skin.get("joints", [])
        if not joints or any(joint not in node_ids for joint in joints):
            raise ValueError("skin joints must reference existing nodes")
        inverse_bind = skin.get("inverseBindMatrices")
        if inverse_bind is not None:
            if inverse_bind >= len(accessors):
                raise ValueError("skin references unknown inverse bind accessor")
            accessor = accessors[inverse_bind]
            if accessor["type"] != "MAT4" or accessor["count"] != len(joints):
                raise ValueError("inverse bind accessor count must match skin joints")
        for primitive in document["meshes"][node["mesh"]]["primitives"]:
            attributes = primitive["attributes"]
            if "JOINTS_0" not in attributes or "WEIGHTS_0" not in attributes:
                raise ValueError("skinned mesh primitives must provide JOINTS_0 and WEIGHTS_0")
    skinned_mesh_ids = {node["mesh"] for node in document.get("nodes", []) if "skin" in node}
    for mesh_index, mesh in enumerate(document.get("meshes", [])):
        for primitive in mesh["primitives"]:
            attributes = primitive["attributes"]
            if "JOINTS_0" in attributes and mesh_index not in skinned_mesh_ids:
                raise ValueError("primitive skin attributes require a skinned node")
    return document


def content_hash(data: bytes) -> str:
    """SHA-256 content hash used in export manifests."""

    return hashlib.sha256(data).hexdigest()
