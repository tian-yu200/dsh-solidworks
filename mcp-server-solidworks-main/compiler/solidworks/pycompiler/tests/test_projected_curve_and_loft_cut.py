"""Phase 1 tests: projected_curve (3D space curve) + loft(operation='cut') + 3D guide wiring."""
import json
import math
import os
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_COMPILER_ROOT = os.path.dirname(os.path.dirname(_HERE))
_ADAPTERS_DSH = os.path.join(os.path.dirname(os.path.dirname(_COMPILER_ROOT)), "adapters", "dsh")
for _p in (_COMPILER_ROOT, _ADAPTERS_DSH):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from pycompiler import compiler, geometry_solver, ir_schema, lowering  # noqa: E402
import feature_equivalence  # noqa: E402
import visual_critic  # noqa: E402


class _FakePort:
    """Minimal recording ExecutionPort for pure offline compile_and_run tests."""

    def __init__(self, *, faces=None):
        self.sv = 1
        self.calls = []
        self.sketch_counter = 0
        self.feature_counter = 0
        self.plane_frames = {
            "Front Plane": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]},
            "Top Plane": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 0.0, -1.0]},
            "Right Plane": {"origin": [0.0, 0.0, 0.0], "xdir": [0.0, 0.0, -1.0], "ydir": [0.0, 1.0, 0.0]},
        }
        self.faces = faces or [
            {"i": 0, "planar": True, "point": [0.0, 0.01, 0.0], "normal": [0.0, 1.0, 0.0]},
            {"i": 1, "planar": False, "point": [0.02, 0.0, 0.01], "origin": [0.0, 0.0, 0.0], "axis": [0.0, 0.0, 1.0], "radius": 0.02},
        ]

    def get_state(self):
        return self.sv

    def execute(self, tool, params, state_version):
        self.calls.append((tool, params))
        if tool == "analyze_model":
            return {
                "status": "COMPLETED",
                "stateVersion": self.sv,
                "cadState": {"stateVersion": self.sv, "features": [json.dumps({"faces": self.faces})]},
            }
        self.sv += 1
        if tool == "add_sketch_entity":
            return {
                "status": "COMPLETED",
                "stateVersion": self.sv,
                "cadState": {"stateVersion": self.sv, "features": []},
                "result_geometry": {},
            }
        if tool == "add_reference_geometry":
            self.feature_counter += 1
            pname = "Plane%d" % self.feature_counter
            ref_name = params.get("ref_plane_name", "Top Plane")
            off = float(params.get("offset") or 0.0)
            base = self.plane_frames[ref_name]
            x, y = base["xdir"], base["ydir"]
            n = [x[1]*y[2]-x[2]*y[1], x[2]*y[0]-x[0]*y[2], x[0]*y[1]-x[1]*y[0]]
            self.plane_frames[pname] = {
                "origin": [base["origin"][i] + off * n[i] for i in range(3)],
                "xdir": list(x),
                "ydir": list(y),
            }
            return {
                "status": "COMPLETED",
                "stateVersion": self.sv,
                "cadState": {"stateVersion": self.sv, "features": [pname]},
                "result_geometry": {},
            }
        if tool == "create_sketch":
            self.sketch_counter += 1
            sk_name = "Sketch%d" % self.sketch_counter
            frame = self.plane_frames.get(params.get("plane", "Top Plane"), self.plane_frames["Top Plane"])
            return {
                "status": "COMPLETED",
                "stateVersion": self.sv,
                "cadState": {"stateVersion": self.sv, "activeSketch": sk_name, "features": []},
                "result_geometry": {"frame": frame},
            }
        if tool == "create_projected_curve":
            self.feature_counter += 1
            fname = "Curve%d" % self.feature_counter
            return {
                "status": "COMPLETED",
                "stateVersion": self.sv,
                "cadState": {"stateVersion": self.sv, "features": [fname]},
                "result_geometry": {"projected_curve": fname},
            }
        if tool == "extrude_feature":
            self.feature_counter += 1
            ft = params.get("feature_type", "boss")
            fname = "%s%d" % ("Cut-Loft" if (ft == "loft" and params.get("is_cut")) else ft.title(), self.feature_counter)
            return {
                "status": "COMPLETED",
                "stateVersion": self.sv,
                "cadState": {"stateVersion": self.sv, "features": [fname]},
                "result_geometry": {},
            }
        self.feature_counter += 1
        return {
            "status": "COMPLETED",
            "stateVersion": self.sv,
            "cadState": {"stateVersion": self.sv, "features": ["Feat%d" % self.feature_counter]},
            "result_geometry": {},
        }


def _s_tube_graph():
    """Front + Top orthogonal projections -> 3D projected_curve -> circular sweep boss + cut."""
    return {
        "schema_version": "0.8.0-draft",
        "units": "meters",
        "nodes": [
            {
                "id": "sk_front",
                "type": "sketch",
                "ref": {"datum": "front"},
                "profile": [
                    {"kind": "spline", "points": [0.0, 0.0, 0.04, 0.015, 0.08, 0.03]},
                ],
            },
            {
                "id": "sk_top",
                "type": "sketch",
                "ref": {"datum": "top"},
                "profile": [
                    {"kind": "spline", "points": [0.0, 0.0, 0.04, -0.02, 0.08, 0.0]},
                ],
            },
            {
                "id": "cl_3d",
                "type": "projected_curve",
                "mode": "sketch_on_sketch",
                "sketches": ["sk_front", "sk_top"],
            },
            {
                "id": "tube_boss",
                "type": "sweep",
                "path": "cl_3d",
                "circular_profile_diameter": 0.02,
            },
            {
                "id": "tube_bore",
                "type": "sweep",
                "operation": "cut",
                "path": "cl_3d",
                "circular_profile_diameter": 0.014,
            },
        ],
    }


def test_projected_curve_sketch_on_sketch_validates_and_compiles():
    graph = _s_tube_graph()
    assert ir_schema.validate(graph) == []

    port = _FakePort()
    res = compiler.compile_and_run(port, graph)
    assert res.status == "COMPLETED", res.error

    proj_calls = [(t, p) for t, p in port.calls if t == "create_projected_curve"]
    assert len(proj_calls) == 1
    assert proj_calls[0][1] == {"mode": "sketch_on_sketch", "sketches": ["Sketch1", "Sketch2"]}

    sweep_calls = [(t, p) for t, p in port.calls if t == "extrude_feature" and p.get("feature_type") == "sweep"]
    assert len(sweep_calls) == 2
    assert sweep_calls[0][1]["path_sketch"] == "Curve1"
    assert sweep_calls[0][1].get("is_cut") is None
    assert sweep_calls[1][1]["path_sketch"] == "Curve1"
    assert sweep_calls[1][1]["is_cut"] is True


def test_projected_curve_rejects_parallel_planes_and_non_overlapping_projections():
    # 1. Parallel planes (both on front, offset 0 and 0.02)
    parallel_graph = {
        "schema_version": "0.8.0-draft",
        "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
             "profile": [{"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.05, "y2": 0.02}]},
            {"id": "s2", "type": "sketch", "ref": {"datum": "front", "offset": 0.02},
             "profile": [{"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.05, "y2": -0.02}]},
            {"id": "pc", "type": "projected_curve", "sketches": ["s1", "s2"]},
        ],
    }
    errs = ir_schema.validate(parallel_graph)
    assert any("parallel planes" in e for e in errs), errs

    # 2. Orthogonal planes (front + top, intersection axis X) with disjoint X ranges [0, 20mm] vs [35, 60mm]
    disjoint_graph = {
        "schema_version": "0.8.0-draft",
        "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
             "profile": [{"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.02, "y2": 0.01}]},
            {"id": "s2", "type": "sketch", "ref": {"datum": "top"},
             "profile": [{"kind": "line", "x1": 0.035, "y1": 0.0, "x2": 0.06, "y2": 0.01}]},
            {"id": "pc", "type": "projected_curve", "sketches": ["s1", "s2"]},
        ],
    }
    errs2 = ir_schema.validate(disjoint_graph)
    assert any("do not overlap" in e and "15.00 mm" in e for e in errs2), errs2


def test_projected_curve_sketch_on_face_compiles_with_face_anchor():
    graph = {
        "schema_version": "0.8.0-draft",
        "units": "meters",
        "nodes": [
            {"id": "b1", "type": "box", "width": 0.06, "depth": 0.06, "height": 0.02},
            {"id": "sk_p", "type": "sketch", "ref": {"datum": "top", "offset": 0.03},
             "profile": [{"kind": "line", "x1": -0.01, "y1": 0.0, "x2": 0.01, "y2": 0.0}]},
            {
                "id": "pc_face",
                "type": "projected_curve",
                "mode": "sketch_on_face",
                "sketch": "sk_p",
                "faces": [{"near": [0.0, 0.01, 0.0], "hint": "top face"}],
                "reverse": True,
            },
        ],
    }
    assert ir_schema.validate(graph) == []
    port = _FakePort()
    res = compiler.compile_and_run(port, graph)
    assert res.status == "COMPLETED", res.error
    proj = [p for t, p in port.calls if t == "create_projected_curve"][0]
    assert proj == {"mode": "sketch_on_face", "sketch": "Sketch2", "face_indices": [0], "reverse": True}


def test_projected_curve_3d_sampler_and_loft_guide_intersection_check():
    # Two circles in front (Z=0, R=20mm) and front+40mm (Z=40mm, R=10mm).
    # Projected 3D guide curve runs from (20mm, 0, 0) to (10mm, 0, 40mm) with a lateral Y sway of +5mm in the middle.
    # On top (Y=0): sketch x=+X, y=-Z -> (0.02, 0) to (0.01, -0.04)  (X linearly 20->10 as Z 0->40).
    # On right (X=0): sketch x=-Z, y=+Y -> (0, 0) -> (-0.02, 0.005) -> (-0.04, 0).
    # Intersection axis of top (n=+Y) and right (n=+X) is Z!
    good_graph = {
        "schema_version": "0.8.0-draft",
        "units": "meters",
        "nodes": [
            {"id": "p1", "type": "sketch", "ref": {"datum": "front", "offset": 0.0},
             "profile": [{"kind": "circle", "diameter": 0.04}]},
            {"id": "p2", "type": "sketch", "ref": {"datum": "front", "offset": 0.04},
             "profile": [{"kind": "circle", "diameter": 0.02}]},
            {"id": "g_top", "type": "sketch", "ref": {"datum": "top"},
             "profile": [{"kind": "line", "x1": 0.02, "y1": 0.0, "x2": 0.01, "y2": -0.04}]},
            {"id": "g_right", "type": "sketch", "ref": {"datum": "right"},
             "profile": [{"kind": "spline", "points": [0.0, 0.0, -0.02, 0.005, -0.04, 0.0]}]},
            {"id": "g3d", "type": "projected_curve", "sketches": ["g_top", "g_right"]},
            {"id": "body", "type": "loft", "profiles": ["p1", "p2"], "guides": ["g3d"]},
        ],
    }
    assert ir_schema.validate(good_graph) == []

    # Now offset g_top endpoint at Z=40mm by +4mm in X (0.014 instead of 0.010) -> misses p2 circle by 4mm!
    bad_graph = json.loads(json.dumps(good_graph))
    bad_graph["nodes"][2]["profile"][0]["x2"] = 0.014
    errs = ir_schema.validate(bad_graph)
    assert any("3D projected_curve guide 'g3d' misses profile sketch 'p2'" in e for e in errs), errs


def test_loft_cut_validation_lowering_and_dry_run():
    graph = {
        "schema_version": "0.8.0-draft",
        "units": "meters",
        "expect": {"bbox_mm": [60, 60, 40]},
        "nodes": [
            {"id": "outer_1", "type": "sketch", "ref": {"datum": "front", "offset": 0.0},
             "profile": [{"kind": "rectangle", "width": 0.06, "height": 0.06}]},
            {"id": "outer_2", "type": "sketch", "ref": {"datum": "front", "offset": 0.04},
             "profile": [{"kind": "circle", "diameter": 0.04}]},
            {"id": "shell_boss", "type": "loft", "profiles": ["outer_1", "outer_2"]},
            {"id": "inner_1", "type": "sketch", "ref": {"datum": "front", "offset": 0.0},
             "profile": [{"kind": "rectangle", "width": 0.048, "height": 0.048}]},
            {"id": "inner_2", "type": "sketch", "ref": {"datum": "front", "offset": 0.04},
             "profile": [{"kind": "circle", "diameter": 0.032}]},
            {"id": "cavity_cut", "type": "loft", "operation": "cut", "profiles": ["inner_1", "inner_2"],
             "start_tangency": "normal_to_profile"},
        ],
    }
    assert ir_schema.validate(graph) == []

    # Dry-run should keep boss envelope 60x60x40 and NOT warn floating cut
    dr = geometry_solver.check_graph_dry_run(graph)
    assert dr["envelope_mm"]["extents_mm"] == [60.0, 60.0, 40.0]
    assert dr["warnings"] == []

    # Compile & verify emitted params: cut loft sets is_cut=True and does NOT emit guide_influence
    port = _FakePort()
    res = compiler.compile_and_run(port, graph)
    assert res.status == "COMPLETED", res.error
    loft_calls = [p for t, p in port.calls if t == "extrude_feature" and p.get("feature_type") == "loft"]
    assert len(loft_calls) == 2
    assert loft_calls[0].get("is_cut") is None
    assert loft_calls[1]["is_cut"] is True
    assert "guide_influence" not in loft_calls[1]
    assert loft_calls[1]["start_tangency"] == "normal_to_profile"

    # C5 rejection: loft cut forbids start_tangent_length, end_tangent_length, guide_influence
    bad_cut = json.loads(json.dumps(graph))
    bad_cut["nodes"][-1]["start_tangent_length"] = 1.5
    bad_cut["nodes"][-1]["guide_influence"] = "global"
    errs = ir_schema.validate(bad_cut)
    assert any("start_tangent_length" in e for e in errs), errs
    assert any("guide_influence" in e for e in errs), errs

    # Floating loft cut triggers DRY_RUN_FLOATING_CUT
    float_cut = json.loads(json.dumps(graph))
    float_cut["nodes"][3]["ref"]["offset"] = 0.08
    float_cut["nodes"][4]["ref"]["offset"] = 0.10
    dr_float = geometry_solver.check_graph_dry_run(float_cut)
    assert any(w["code"] == "DRY_RUN_FLOATING_CUT" for w in dr_float["warnings"]), dr_float


def test_prefix_salvage_and_visual_critic_recognize_projected_curve_and_loft_cut():
    graph = _s_tube_graph()
    # Failure at tube_bore should keep sk_front, sk_top, cl_3d, tube_boss
    fake_result = {
        "status": "FAILED",
        "nodes_completed": 4,
        "node_log": [
            {"id": "sk_front", "type": "sketch", "status": "COMPLETED"},
            {"id": "sk_top", "type": "sketch", "status": "COMPLETED"},
            {"id": "cl_3d", "type": "projected_curve", "status": "COMPLETED"},
            {"id": "tube_boss", "type": "sweep", "status": "COMPLETED"},
            {"id": "tube_bore", "type": "sweep", "status": "FAILED"},
        ],
        "error": {"code": "SWEEP_CUT_FAILED", "node_id": "tube_bore", "node_type": "sweep", "message": "failed"},
    }
    salvage = feature_equivalence.build_prefix_salvage(graph, fake_result)
    assert salvage is not None
    assert "cl_3d" in salvage["completed_prefix_ids"]
    assert set(feature_equivalence._node_dependencies(graph["nodes"][2])) == {"sk_front", "sk_top"}

    checks = visual_critic.build_adversarial_view_checklist(graph=graph)
    joined = "\n".join(checks)
    assert "放样" in joined or "扫描" in joined
    assert "切除" in joined or "内腔" in joined
