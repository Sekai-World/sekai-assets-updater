"""GLB Phase 5 tests: skeleton extraction and skin-weight providers (#39)."""

from __future__ import annotations

import struct
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.glb_export_test import (
    ROOT_IDENTITY,
    STAGE_BUNDLE,
    _environment,
    _extraction,
)
from updater import unity_rs_adapter
from updater.extract.glb import (
    DIAG_MISSING_TARGET,
    DIAG_SKIN_WEIGHTS_UNAVAILABLE,
    export_root_glb,
    validate_glb_bytes,
)
from updater.extract.glb.math3d import IDENTITY4, compose_trs, invert_mat4, multiply_mat4
from updater.extract.glb.skin import (
    BindingSkinWeightsProvider,
    Skeleton,
    SkinDiagnostic,
    SkinJoint,
    SkinWeights,
    _decode_skin_streams,
    _SingularJointMatrixError,
    build_skeleton,
)

STAGE_SOURCE = f"{STAGE_BUNDLE}::CAB-a"


def _transform_typetree(
    *, position, rotation=(0.0, 0.0, 0.0, 1.0), scale=(1.0, 1.0, 1.0), father=0, game_object
):
    return {
        "m_LocalPosition": {"x": position[0], "y": position[1], "z": position[2]},
        "m_LocalRotation": {"x": rotation[0], "y": rotation[1], "z": rotation[2], "w": rotation[3]},
        "m_LocalScale": {"x": scale[0], "y": scale[1], "z": scale[2]},
        "m_Father": {"m_FileID": 0, "m_PathID": father},
        "m_GameObject": {"m_FileID": 0, "m_PathID": game_object},
    }


class _SkinStudio:
    """Two transforms (hip -> knee) with GameObjects, plus a renderer node."""

    def __init__(self) -> None:
        self._files = [SimpleNamespace(index=0, path=STAGE_SOURCE, unity_version="2022.3.21f1")]
        self._dependencies = {0: []}
        self._meshes = {}
        self._objects = [
            SimpleNamespace(
                file_index=0,
                object_index=0,
                path_id=1,
                class_id=142,
                name=STAGE_BUNDLE,
                container=None,
                source_path=STAGE_SOURCE,
            ),
            SimpleNamespace(
                file_index=0,
                object_index=1,
                path_id=90,
                class_id=4,
                name=None,
                container=None,
                source_path=STAGE_SOURCE,
            ),
            SimpleNamespace(
                file_index=0,
                object_index=2,
                path_id=91,
                class_id=4,
                name=None,
                container=None,
                source_path=STAGE_SOURCE,
            ),
            SimpleNamespace(
                file_index=0,
                object_index=3,
                path_id=10,
                class_id=1,
                name="Hip",
                container=None,
                source_path=STAGE_SOURCE,
            ),
            SimpleNamespace(
                file_index=0,
                object_index=4,
                path_id=11,
                class_id=1,
                name="Knee",
                container=None,
                source_path=STAGE_SOURCE,
            ),
        ]
        self._typetrees = {
            (0, 1): {"m_Name": STAGE_BUNDLE},
            (0, 90): _transform_typetree(position=(1.0, 0.0, 0.0), game_object=10),
            (0, 10): {"m_Name": "Hip"},
            (0, 91): _transform_typetree(position=(0.0, 2.0, 0.0), father=90, game_object=11),
            (0, 11): {"m_Name": "Knee"},
        }

    def files(self):
        return list(self._files)

    def objects(self):
        return iter(self._objects)

    def scene(self, *, limits=None):
        return []

    def read_asset_bundle(self, _file_index: int, _path_id: int):
        return SimpleNamespace(container=[], dependencies=self._dependencies.get(_file_index, []))

    def read_mesh(self, file_index: int, path_id: int):
        return self._meshes[(file_index, path_id)]

    def read_type_tree_json(self, file_index: int, path_id: int):
        import orjson

        return orjson.dumps(self._typetrees[(file_index, path_id)])


class _CrossFileSkinStudio(_SkinStudio):
    """Two files with colliding Transform path IDs and file-relative parents."""

    def __init__(self) -> None:
        super().__init__()
        other_source = "OTHER::CAB-b"
        self._files.append(SimpleNamespace(index=1, path=other_source, unity_version="2022.3.21f1"))
        self._dependencies = {0: ["OTHER"], 1: ["CAB-a"]}
        self._objects.extend(
            [
                SimpleNamespace(
                    file_index=1,
                    object_index=0,
                    path_id=1,
                    class_id=142,
                    name="OTHER",
                    container=None,
                    source_path=other_source,
                ),
                SimpleNamespace(
                    file_index=1,
                    object_index=1,
                    path_id=90,
                    class_id=4,
                    name=None,
                    container=None,
                    source_path=other_source,
                ),
                SimpleNamespace(
                    file_index=1,
                    object_index=2,
                    path_id=20,
                    class_id=1,
                    name="OtherHip",
                    container=None,
                    source_path=other_source,
                ),
            ]
        )
        other_transform = _transform_typetree(position=(0.0, 0.0, 3.0), father=91, game_object=20)
        other_transform["m_Father"]["m_FileID"] = 1
        self._typetrees[(1, 90)] = other_transform
        self._typetrees[(1, 20)] = {"m_Name": "OtherHip"}


def _renderer(bones: list[tuple[int, int]], *, mesh=None):
    return SimpleNamespace(name="Body", file_index=0, path_id=50, bones=bones, mesh=mesh)


def _native_mesh(
    *,
    vertex_count=1,
    weights=None,
    indices=None,
    bind_poses=None,
):
    if weights is None:
        weights = struct.pack("<4f", 0.5, 0.5, 0.0, 0.0) * vertex_count
    if indices is None:
        indices = struct.pack("<4I", 0, 1, 0, 0) * vertex_count
    if bind_poses is None:
        bind_poses = struct.pack("<16f", *IDENTITY4) * 2
    return SimpleNamespace(
        vertex_count=vertex_count,
        skin_weights=weights,
        skin_bone_indices=indices,
        bind_poses=bind_poses,
    )


def _provider_with_mesh(mesh, *, bones=None):
    studio = _SkinStudio()
    studio._meshes[(0, 60)] = mesh
    environment = unity_rs_adapter.UnityRsEnvironment(studio)
    table = _table(environment)
    renderer = _renderer(bones or [(0, 90), (0, 91)], mesh=(0, 60))
    return BindingSkinWeightsProvider(environment, table), renderer


def _table(environment, *, serialized_externals=None):
    if serialized_externals is None:
        serialized_externals = {0: ()}
    return unity_rs_adapter.build_collection_file_table(
        environment, serialized_externals=serialized_externals
    )


def _skin_environment():
    return unity_rs_adapter.UnityRsEnvironment(_SkinStudio())


def test_build_skeleton_maps_bones_to_game_objects_and_composes_worlds() -> None:
    environment = _skin_environment()
    table = _table(environment)

    skeleton = build_skeleton(_renderer([(0, 90), (0, 91)]), [], environment, table)

    assert [joint.name for joint in skeleton.joints] == ["Hip", "Knee"]
    # Joint identities are GameObject identities (the exported scene nodes).
    assert [joint.identity for joint in skeleton.joints] == [(0, 10), (0, 11)]
    hip, knee = skeleton.joints
    # X-mirrored translations.
    assert hip.world_matrix[12:15] == (-1.0, 0.0, 0.0)
    assert knee.world_matrix[12:15] == (-1.0, 2.0, 0.0)
    # Child world = parent world * local.
    local = compose_trs((0.0, 2.0, 0.0), (0.0, 0.0, 0.0, 1.0), (1.0, 1.0, 1.0))
    expected = multiply_mat4(hip.world_matrix, local)
    for got, want in zip(knee.world_matrix, expected, strict=True):
        assert abs(got - want) < 1e-9
    # Inverse binds invert the world matrices.
    for joint in skeleton.joints:
        product = multiply_mat4(joint.world_matrix, joint.inverse_bind_matrix)
        for got, want in zip(product, IDENTITY4, strict=True):
            assert abs(got - want) < 1e-9
    assert skeleton.diagnostics == ()


def test_build_skeleton_reports_unresolvable_bones() -> None:
    environment = _skin_environment()
    table = _table(environment)

    skeleton = build_skeleton(_renderer([(0, 90), (0, 999)]), [], environment, table)

    assert [joint.name for joint in skeleton.joints] == ["Hip"]
    assert [diagnostic.code for diagnostic in skeleton.diagnostics] == [DIAG_MISSING_TARGET]


@pytest.mark.parametrize("father", [91, 999])
def test_build_skeleton_rejects_cycles_and_unresolved_nonempty_fathers(father) -> None:
    studio = _SkinStudio()
    studio._typetrees[(0, 90)] = _transform_typetree(
        position=(1.0, 0.0, 0.0), father=father, game_object=10
    )
    environment = unity_rs_adapter.UnityRsEnvironment(studio)
    table = _table(environment)

    skeleton = build_skeleton(_renderer([(0, 90)]), [], environment, table)

    assert skeleton.joints == ()
    assert [diagnostic.code for diagnostic in skeleton.diagnostics] == [DIAG_MISSING_TARGET]
    assert "unresolvable parent chain" in skeleton.diagnostics[0].message


def test_build_skeleton_raises_on_singular_joint() -> None:
    studio = _SkinStudio()
    studio._objects.append(
        SimpleNamespace(
            file_index=0,
            object_index=9,
            path_id=92,
            class_id=4,
            name=None,
            container=None,
            source_path=STAGE_SOURCE,
        )
    )
    studio._objects.append(
        SimpleNamespace(
            file_index=0,
            object_index=10,
            path_id=12,
            class_id=1,
            name="Collapsed",
            container=None,
            source_path=STAGE_SOURCE,
        )
    )
    studio._typetrees[(0, 92)] = _transform_typetree(
        position=(0.0, 0.0, 0.0), scale=(0.0, 0.0, 0.0), game_object=12
    )
    studio._typetrees[(0, 12)] = {"m_Name": "Collapsed"}
    environment = unity_rs_adapter.UnityRsEnvironment(studio)
    table = _table(environment)

    with pytest.raises(_SingularJointMatrixError, match="singular"):
        build_skeleton(_renderer([(0, 92)]), [], environment, table)


def test_binding_provider_resolves_skeleton_but_marks_weights_unavailable() -> None:
    environment = _skin_environment()
    table = _table(environment)

    weights = BindingSkinWeightsProvider(environment, table).skin_weights(
        _renderer([(0, 90), (0, 91)]), []
    )

    assert isinstance(weights, SkinWeights)
    assert not weights.weights_available
    assert weights.vertex_joints is None and weights.vertex_weights is None
    assert [d.code for d in weights.diagnostics] == [DIAG_SKIN_WEIGHTS_UNAVAILABLE]
    assert weights.diagnostics[0].severity == "error"
    assert "mesh identity" in weights.diagnostics[0].message
    assert len(weights.skeleton.joints) == 2


def test_binding_provider_keeps_boneless_renderer_unavailability_optional() -> None:
    environment = _skin_environment()
    table = _table(environment)

    weights = BindingSkinWeightsProvider(environment, table).skin_weights(_renderer([]), [])

    assert not weights.weights_available
    assert len(weights.diagnostics) == 1
    assert weights.diagnostics[0].code == DIAG_SKIN_WEIGHTS_UNAVAILABLE
    assert weights.diagnostics[0].severity == "warning"


def test_binding_provider_reads_native_weights_and_mirrors_bind_poses() -> None:
    native_pose = compose_trs((3.0, 4.0, 5.0), (0.0, 0.0, 0.0, 1.0), (2.0, 1.0, 1.0))
    mesh = _native_mesh(
        vertex_count=1,
        weights=struct.pack("<4f", 0.50025, 0.50025, 0.0, 0.0),
        indices=struct.pack("<4I", 1, 0, 0xFFFFFFFF, 0xFFFFFFFE),
        bind_poses=struct.pack("<16f", *native_pose) + struct.pack("<16f", *IDENTITY4),
    )
    provider, renderer = _provider_with_mesh(mesh)

    result = provider.skin_weights(renderer, [])

    assert result.weights_available
    assert result.vertex_joints == ((1, 0, 0, 0),)
    assert result.vertex_weights is not None
    assert sum(result.vertex_weights[0]) == pytest.approx(1.0)
    assert result.vertex_weights[0][0] == pytest.approx(0.5)
    assert result.skeleton.joints[0].inverse_bind_matrix[12] == pytest.approx(-3.0)
    assert result.skeleton.joints[0].inverse_bind_matrix[13:15] == pytest.approx((4.0, 5.0))
    assert result.skeleton.joints[0].inverse_bind_matrix[0] == pytest.approx(2.0)
    assert result.skeleton.joints[1].inverse_bind_matrix == IDENTITY4
    assert result.diagnostics == ()


@pytest.mark.parametrize(
    ("mesh", "message"),
    [
        (_native_mesh(weights=b"\x00" * 15), "skin_weights has"),
        (_native_mesh(indices=b"\x00" * 15), "skin_bone_indices has"),
        (_native_mesh(weights=struct.pack("<4f", float("nan"), 1.0, 0.0, 0.0)), "non-finite"),
        (_native_mesh(weights=struct.pack("<4f", -0.1, 1.1, 0.0, 0.0)), "negative weights"),
        (_native_mesh(weights=struct.pack("<4f", 0.0, 0.0, 0.0, 0.0)), "zero total weight"),
        (
            _native_mesh(weights=struct.pack("<4f", 0.5, 0.0, 0.0, 0.0)),
            "outside normalization tolerance",
        ),
        (_native_mesh(indices=struct.pack("<4I", 2, 0, 0, 0)), "outside 2 renderer bones"),
        (_native_mesh(bind_poses=b"\x00" * 127), "bind_poses has"),
        (
            _native_mesh(bind_poses=struct.pack("<16f", float("nan"), *IDENTITY4[1:]) * 2),
            "contains non-finite",
        ),
        (_native_mesh(bind_poses=struct.pack("<16f", *([0.0] * 16)) * 2), "is singular"),
        (
            SimpleNamespace(
                vertex_count=1,
                skin_weights=None,
                skin_bone_indices=struct.pack("<4I", 0, 1, 0, 0),
                bind_poses=struct.pack("<16f", *IDENTITY4) * 2,
            ),
            "skin_bone_indices or skin_weights is None",
        ),
        (
            SimpleNamespace(
                vertex_count=1,
                skin_weights=struct.pack("<4f", 0.5, 0.5, 0.0, 0.0),
                skin_bone_indices=struct.pack("<4I", 0, 1, 0, 0),
                bind_poses=None,
            ),
            "bind_poses is None",
        ),
    ],
)
def test_binding_provider_rejects_invalid_native_skin_data(mesh, message) -> None:
    provider, renderer = _provider_with_mesh(mesh)

    result = provider.skin_weights(renderer, [])

    assert not result.weights_available
    assert result.vertex_joints is None and result.vertex_weights is None
    assert result.diagnostics[0].code == DIAG_SKIN_WEIGHTS_UNAVAILABLE
    assert result.diagnostics[0].severity == "error"
    assert message in result.diagnostics[0].message


def test_binding_provider_reports_missing_bones_without_compressing_skin_indices() -> None:
    provider, renderer = _provider_with_mesh(_native_mesh(), bones=[(0, 90), (0, 999)])

    result = provider.skin_weights(renderer, [])

    assert not result.weights_available
    assert [diagnostic.code for diagnostic in result.diagnostics] == [
        DIAG_SKIN_WEIGHTS_UNAVAILABLE,
        DIAG_MISSING_TARGET,
    ]


def test_binding_provider_rejects_missing_native_mesh_api() -> None:
    provider, renderer = _provider_with_mesh(_native_mesh())
    provider.environment.studio.read_mesh = None

    result = provider.skin_weights(renderer, [])

    assert not result.weights_available
    assert result.diagnostics[0].code == DIAG_SKIN_WEIGHTS_UNAVAILABLE
    assert result.diagnostics[0].severity == "error"
    assert "does not expose read_mesh" in result.diagnostics[0].message


def test_binding_provider_rejects_positive_joint_indices_above_uint16() -> None:
    with pytest.raises(ValueError, match="exceeds uint16"):
        _decode_skin_streams(
            1,
            65_537,
            struct.pack("<4I", 65_536, 0, 0, 0),
            struct.pack("<4f", 1.0, 0.0, 0.0, 0.0),
        )


def test_decode_skin_streams_normalizes_unused_slots_including_negative_zero() -> None:
    joints, weights = _decode_skin_streams(
        1,
        2,
        struct.pack("<4I", 1, 0xFFFFFFFF, 0xFFFFFFFE, 0xFFFFFFFD),
        struct.pack("<4f", 1.0, 0.0, -0.0, 0.0),
    )

    assert joints == ((1, 0, 0, 0),)
    assert weights == ((1.0, 0.0, 0.0, 0.0),)


def test_skeleton_resolves_cross_file_fathers_and_caches_full_identity() -> None:
    environment = unity_rs_adapter.UnityRsEnvironment(_CrossFileSkinStudio())
    table = _table(environment, serialized_externals={0: ("OTHER",), 1: ("CAB-a",)})

    skeleton = build_skeleton(_renderer([(0, 90), (1, 90)]), [], environment, table)

    assert [joint.identity for joint in skeleton.joints] == [(0, 10), (1, 20)]
    assert skeleton.joints[0].world_matrix[12:15] == (-1.0, 0.0, 0.0)
    assert skeleton.joints[1].world_matrix[12:15] == (-1.0, 2.0, 3.0)


class _WeightedProvider:
    """Test provider supplying valid per-vertex weights."""

    def __init__(self, environment, table, *, vertex_count: int = 4) -> None:
        self.environment = environment
        self.table = table
        self.vertex_count = vertex_count

    def skin_weights(self, node, scene_nodes):
        skeleton = build_skeleton(node, scene_nodes, self.environment, self.table)
        return SkinWeights(
            skeleton=skeleton,
            vertex_joints=tuple((0, 0, 0, 0) for _ in range(self.vertex_count)),
            vertex_weights=tuple((1.0, 0.0, 0.0, 0.0) for _ in range(self.vertex_count)),
        )


def test_export_attaches_skin_from_provider() -> None:
    environment = _environment()
    studio = environment.studio
    # child_a (mesh node) becomes skinned through the stage's Transform,
    # whose GameObject is the exported root_a.
    studio._scene[1].bones = [(0, 120)]
    extraction, table = _extraction(environment)
    provider = _WeightedProvider(environment, table, vertex_count=4)

    export = export_root_glb(
        environment,
        table,
        extraction,
        ROOT_IDENTITY,
        skin_weights_provider=provider,
    )

    document = validate_glb_bytes(export.glb_bytes)
    skin = document["skins"][0]
    primitive = document["meshes"][0]["primitives"][0]
    assert document["nodes"][1]["skin"] == 0
    assert skin["joints"] == [0]  # root_a is glTF node 0
    ibm_view = document["accessors"][skin["inverseBindMatrices"]]
    assert ibm_view["type"] == "MAT4" and ibm_view["count"] == 1
    assert primitive["attributes"]["JOINTS_0"] >= 0
    assert primitive["attributes"]["WEIGHTS_0"] >= 0
    mapping = export.manifest["mappings"]["skins"]
    assert mapping == [
        {
            "bundle_name": STAGE_BUNDLE,
            "file_index": 0,
            "path_id": 101,
            "gltf_node": 1,
            "gltf_mesh": 0,
            "joints": 1,
            "weights_available": True,
            "skin_attached": True,
        }
    ]
    assert len(export.manifest["diagnostics"]) == 1
    assert export.manifest["diagnostics"][0]["code"] == DIAG_MISSING_TARGET
    assert "no material slot" in export.manifest["diagnostics"][0]["message"]


def test_export_default_provider_keeps_skeleton_and_records_diagnostic() -> None:
    environment = _environment()
    environment.studio._scene[1].bones = [(0, 120)]
    extraction, table = _extraction(environment)

    with pytest.raises(ValueError, match="required skin errors"):
        export_root_glb(environment, table, extraction, ROOT_IDENTITY)

    export = export_root_glb(environment, table, extraction, ROOT_IDENTITY, allow_incomplete=True)

    document = validate_glb_bytes(export.glb_bytes)
    assert "skins" not in document  # no weights -> no skin attached
    assert "JOINTS_0" not in document["meshes"][0]["primitives"][0]["attributes"]
    assert export.manifest["mappings"]["skins"][0]["weights_available"] is False
    assert export.manifest["mappings"]["skins"][0]["joints"] == 1
    codes = [d["code"] for d in export.manifest["diagnostics"]]
    assert DIAG_SKIN_WEIGHTS_UNAVAILABLE in codes
    assert any(
        diagnostic["code"] == DIAG_SKIN_WEIGHTS_UNAVAILABLE and diagnostic["severity"] == "error"
        for diagnostic in export.manifest["diagnostics"]
    )


def test_export_rejects_provider_weights_that_do_not_fit_the_mesh() -> None:
    environment = _environment()
    environment.studio._scene[1].bones = [(0, 120)]
    extraction, table = _extraction(environment)
    provider = _WeightedProvider(environment, table, vertex_count=3)

    export = export_root_glb(
        environment,
        table,
        extraction,
        ROOT_IDENTITY,
        skin_weights_provider=provider,
        allow_incomplete=True,
    )

    document = validate_glb_bytes(export.glb_bytes)
    assert "skins" not in document
    assert any("weight count" in d["message"] for d in export.manifest["diagnostics"])


def test_exporter_fails_closed_on_corrupt_required_skin_weight_bytes() -> None:
    environment = _environment()
    environment.studio._scene[1].bones = [(0, 120)]
    extraction, table = _extraction(environment)
    native_mesh = SimpleNamespace(
        vertex_count=4,
        positions=SimpleNamespace(
            dimension=3,
            data=struct.pack("<12f", 0, 0, 0, 1, 0, 0, 1, 1, 0, 0, 1, 0),
        ),
        normals=SimpleNamespace(dimension=3, data=struct.pack("<12f", *([0, 0, 1] * 4))),
        uvs=[
            SimpleNamespace(
                dimension=2,
                data=struct.pack("<8f", *([0, 0, 1, 0, 1, 1, 0, 1])),
            )
        ],
        sub_meshes=[SimpleNamespace(index_count=6, indices=struct.pack("<6I", 0, 1, 2, 0, 2, 3))],
        skin_weights=b"\x00" * 63,
        skin_bone_indices=struct.pack("<4I", 0, 0, 0, 0) * 4,
        bind_poses=struct.pack("<16f", *IDENTITY4),
    )
    environment.studio.read_mesh = lambda _file_index, _path_id: native_mesh

    with pytest.raises(ValueError, match="required skin errors.*skin_weights has 63 bytes"):
        export_root_glb(environment, table, extraction, ROOT_IDENTITY)

    diagnostic_export = export_root_glb(
        environment, table, extraction, ROOT_IDENTITY, allow_incomplete=True
    )
    assert diagnostic_export.manifest["mappings"]["skins"][0]["weights_available"] is False
    assert any(
        diagnostic["code"] == DIAG_SKIN_WEIGHTS_UNAVAILABLE
        and diagnostic["severity"] == "error"
        and "skin_weights has 63 bytes" in diagnostic["message"]
        for diagnostic in diagnostic_export.manifest["diagnostics"]
    )


def test_provider_inverse_binds_match_skeleton_world() -> None:
    """The IBM bytes written into a GLB invert the joint's mirrored world."""

    environment = _environment()
    studio = environment.studio
    studio._scene[1].bones = [(0, 120)]
    extraction, table = _extraction(environment)
    export = export_root_glb(
        environment,
        table,
        extraction,
        ROOT_IDENTITY,
        skin_weights_provider=_WeightedProvider(environment, table),
    )
    document = validate_glb_bytes(export.glb_bytes)

    skeleton = build_skeleton(studio._scene[1], [], environment, table)
    expected = invert_mat4(skeleton.joints[0].world_matrix)
    skin = document["skins"][0]
    accessor = document["accessors"][skin["inverseBindMatrices"]]
    assert accessor["componentType"] == 5126 and accessor["type"] == "MAT4"
    view = document["bufferViews"][accessor["bufferView"]]
    json_length, _magic = struct.unpack_from("<II", export.glb_bytes, 12)
    bin_start = 12 + 8 + json_length + 8
    values = struct.unpack_from("<16f", export.glb_bytes, bin_start + view["byteOffset"])
    for got, want in zip(values, expected, strict=True):
        assert abs(got - want) < 1e-6


def test_real_character_skeleton_resolves_when_env_set() -> None:
    """Integration: a real skinned character (SEKAI_GLB_SKIN=bundle=path).

    The binding's bones reference Transforms while the scene graph is
    GameObject keyed; every bone must resolve to a joint whose inverse bind
    matrix inverts its glTF-space world matrix.
    """

    import os

    spec = os.environ.get("SEKAI_GLB_SKIN", "")
    if not spec:
        pytest.skip("SEKAI_GLB_SKIN not set or sample bundle missing")
    name, _, raw_path = spec.partition("=")
    bundle = Path(raw_path)
    if not bundle.is_file():
        pytest.skip("SEKAI_GLB_SKIN sample bundle missing")

    environment = unity_rs_adapter.load_collection([(name, bundle.read_bytes())], "2022.3.21f1")
    table = unity_rs_adapter.build_collection_file_table(environment)
    scene = environment.studio.scene()
    skinned = [node for node in scene if getattr(node, "bones", None)]
    assert skinned, "expected at least one skinned node"

    for node in skinned:
        skeleton = build_skeleton(node, scene, environment, table)
        assert len(skeleton.joints) == len(node.bones)
        for joint in skeleton.joints:
            product = multiply_mat4(joint.world_matrix, joint.inverse_bind_matrix)
            for got, want in zip(product, IDENTITY4, strict=True):
                assert abs(got - want) < 1e-6


class _RecordingSkinScene:
    """Records the GlbScene skin calls made by ``_attach_skins``."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def add_inverse_bind_matrices(self, matrices):
        self.calls.append(("ibm", matrices))
        return 70

    def add_skin(self, joints, inverse_binds):
        self.calls.append(("skin", joints, inverse_binds))
        return 71

    def add_vertex_skin_data(self, joints, weights):
        self.calls.append(("vertex", joints, weights))
        return 72, 73

    def attach_skin_to_node(self, *args):
        self.calls.append(("attach", *args))


class _FixedSkinProvider:
    def __init__(self, result) -> None:
        self.result = result

    def skin_weights(self, node, scene_nodes):
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def _attach_skins_case(result, *, joints=None, source_indices=(0,), source_count=1):
    from updater.extract.glb.export import _attach_skins, _NodeRef

    if joints is None:
        joints = (SkinJoint((0, 1), "hip", IDENTITY4, IDENTITY4),)
    if not isinstance(result, Exception) and result.skeleton is None:
        result = SkinWeights(
            skeleton=Skeleton(joints=joints),
            vertex_joints=result.vertex_joints,
            vertex_weights=result.vertex_weights,
            diagnostics=result.diagnostics,
        )
    identity = _NodeRef(0, 5)
    node_index = {_NodeRef(0, 1): 0, identity: 1}
    scene = _RecordingSkinScene()
    mappings, diagnostics = _attach_skins(
        scene,
        _FixedSkinProvider(result),
        [],
        [(object(), identity, 3, list(source_indices), source_count)],
        node_index,
        {0: "bundle-a"},
    )
    return identity, scene, mappings, diagnostics


def _skin_result(vertex_joints=None, vertex_weights=None, diagnostics=()):
    return SimpleNamespace(
        skeleton=None,
        vertex_joints=vertex_joints,
        vertex_weights=vertex_weights,
        diagnostics=diagnostics,
    )


_SKIN_SOURCE = {"bundle_name": "bundle-a", "file_index": 0, "path_id": 5}


def _skin_mapping(*, joints=1, weights_available=True, skin_attached=False):
    return {
        "bundle_name": "bundle-a",
        "file_index": 0,
        "path_id": 5,
        "gltf_node": 1,
        "gltf_mesh": 3,
        "joints": joints,
        "weights_available": weights_available,
        "skin_attached": skin_attached,
    }


def test_attach_skins_records_provider_failure_without_mapping() -> None:
    identity, scene, mappings, diagnostics = _attach_skins_case(ValueError("boom"))

    assert mappings == []
    assert diagnostics == [
        {
            "code": DIAG_MISSING_TARGET,
            "message": f"renderer {identity} skeleton failed: boom",
            "severity": "error",
            "source": _SKIN_SOURCE,
        }
    ]
    assert scene.calls == []


def test_attach_skins_adds_unavailable_error_only_without_provider_error() -> None:
    warning = SkinDiagnostic("warn-code", "just a warning", "warning")
    identity, scene, mappings, diagnostics = _attach_skins_case(
        _skin_result(diagnostics=(warning,))
    )

    assert mappings == [_skin_mapping(weights_available=False)]
    assert diagnostics == [
        {
            "code": "warn-code",
            "message": "just a warning",
            "severity": "warning",
            "source": _SKIN_SOURCE,
        },
        {
            "code": DIAG_SKIN_WEIGHTS_UNAVAILABLE,
            "message": (
                f"renderer {identity} has bone references but the provider returned "
                "no required skin weights"
            ),
            "severity": "error",
            "source": _SKIN_SOURCE,
        },
    ]
    assert scene.calls == []

    error = SkinDiagnostic("err-code", "provider error", "error")
    _identity, scene, mappings, diagnostics = _attach_skins_case(_skin_result(diagnostics=(error,)))

    assert mappings == [_skin_mapping(weights_available=False)]
    assert diagnostics == [
        {
            "code": "err-code",
            "message": "provider error",
            "severity": "error",
            "source": _SKIN_SOURCE,
        }
    ]
    assert scene.calls == []


_ONE_ROW = (((0, 0, 0, 0),), ((1.0, 0.0, 0.0, 0.0),))


@pytest.mark.parametrize(
    ("rows", "kwargs", "message"),
    [
        (
            _ONE_ROW,
            {"joints": (SkinJoint((9, 9), "outside", IDENTITY4, IDENTITY4),)},
            "{identity}: 1 joints outside the exported subtree; no skin attached",
        ),
        (
            _ONE_ROW,
            {"source_count": 2},
            "{identity}: weight count does not match the native mesh's 2 vertices; "
            "no skin attached",
        ),
        (
            (((0, 0, 0, 0),), ()),
            {},
            "{identity}: weight count does not match the native mesh's 1 vertices; "
            "no skin attached",
        ),
        (_ONE_ROW, {"joints": ()}, "{identity}: skeleton has no joints; no skin attached"),
        (
            _ONE_ROW,
            {"source_indices": (0, 1)},
            "{identity}: mesh vertex remap is out of range; no skin attached",
        ),
        (
            _ONE_ROW,
            {"source_indices": (-1,)},
            "{identity}: mesh vertex remap is out of range; no skin attached",
        ),
        *[
            (
                (joints_rows, weights_rows),
                {},
                "{identity}: invalid vertex joint/weight values; no skin attached",
            )
            for joints_rows, weights_rows in [
                (((0, 0, 0, 0),), (("x", 0.0, 0.0, 0.0),)),
                (((0, 0, 0, 0),), ((None, 0.0, 0.0, 0.0),)),
                (((0, 0, 0),), ((1.0, 0.0, 0.0, 0.0),)),
                (((1, 0, 0, 0),), ((1.0, 0.0, 0.0, 0.0),)),
                (((-1, 0, 0, 0),), ((1.0, 0.0, 0.0, 0.0),)),
                (((0.0, 0, 0, 0),), ((1.0, 0.0, 0.0, 0.0),)),
                (((0, 0, 0, 0),), ((1.0, 0.0, 0.0),)),
                (((0, 0, 0, 0),), ((float("nan"), 0.0, 0.0, 0.0),)),
                (((0, 0, 0, 0),), ((1.0, -0.5, 0.0, 0.0),)),
            ]
        ],
    ],
)
def test_attach_skins_rejects_unattachable_weights(rows, kwargs, message) -> None:
    identity, scene, mappings, diagnostics = _attach_skins_case(
        _skin_result(vertex_joints=rows[0], vertex_weights=rows[1]), **kwargs
    )

    joints = kwargs.get("joints")
    assert mappings == [_skin_mapping(joints=1 if joints is None else len(joints))]
    assert diagnostics == [
        {
            "code": DIAG_MISSING_TARGET,
            "message": "renderer " + message.format(identity=identity),
            "severity": "error",
            "source": _SKIN_SOURCE,
        }
    ]
    assert scene.calls == []


def test_attach_skins_remaps_rows_and_attaches_skin() -> None:
    joints = (
        SkinJoint((0, 1), "hip", IDENTITY4, IDENTITY4),
        SkinJoint((0, 5), "self", IDENTITY4, tuple(2.0 * value for value in IDENTITY4)),
    )
    _identity, scene, mappings, diagnostics = _attach_skins_case(
        _skin_result(
            vertex_joints=((0, 1, 0, 0), (1, 0, 0, 0)),
            vertex_weights=((0.25, 0.75, 0.0, 0.0), (1, 0, 0, 0)),
        ),
        joints=joints,
        source_indices=(1, 0, 1),
        source_count=2,
    )

    assert diagnostics == []
    assert mappings == [_skin_mapping(joints=2, skin_attached=True)]
    assert scene.calls == [
        ("ibm", [IDENTITY4, tuple(2.0 * value for value in IDENTITY4)]),
        ("skin", [0, 1], 70),
        (
            "vertex",
            [(1, 0, 0, 0), (0, 1, 0, 0), (1, 0, 0, 0)],
            [(1.0, 0.0, 0.0, 0.0), (0.25, 0.75, 0.0, 0.0), (1.0, 0.0, 0.0, 0.0)],
        ),
        ("attach", 1, 3, 71, 72, 73),
    ]
    assert all(type(value) is float for row in scene.calls[2][2] for value in row)
