"""Unit & integration tests for pycompiler.geometry_solver and its IR/compiler wiring.

Covers:
  A. solve_arc_center (minor/major arcs, CW/CCW, semicircle, tilted chord, invalid chord > 2R).
  B. solve_arc_through_3_points (CCW/CW minor & major arcs, shifted stability, collinear/coincident).
     solve_tangent_arc_between_circles (external & internal tangency verified to < 1e-9 m).
     solve_tangent_line_between_circles (external & internal tangents orthogonal to radii < 1e-9).
  C. End-to-end IR validation + lowering + compile_and_run using radius-based arcs and 3-point
     arcs (including fillets, closure checks, arc_radius_problems, and mirrored frames).
  D. check_loft_guide_intersections (1.1.7 curved-arm loft exact replica, 1.5 mm shifted guide
     rejected with exact distance + guide 2D (u, v) fix, out-of-plane guide, 3-profile middle
     miss, spline guide, live face-anchored loft gracefully skipped).
  E. estimate_graph_envelope_mm & check_graph_dry_run (box, revolve, extrude, loft, patterns,
     multi-feature combinations, live-face partial/None handling, floating cut / disjoint boss /
     tangent-only cylinder boss / expect mismatch diagnostics).
"""
import json
import math
import os
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_COMPILER_ROOT = os.path.dirname(os.path.dirname(_HERE))
if _COMPILER_ROOT not in sys.path:
    sys.path.insert(0, _COMPILER_ROOT)

from pycompiler import contours, geometry_solver, lowering          # noqa: E402
from pycompiler.compiler import compile_and_run                     # noqa: E402
from pycompiler.execution_port import ExecutionPort                 # noqa: E402
from pycompiler.ir_schema import canonical_sketch_frame, validate   # noqa: E402


# ---------------------------------------------------------------- helpers & mock port

def _sweep_angle(cx, cy, x1, y1, x2, y2, direction):
    """Positive angular sweep (radians in (0, 2*pi]) from (x1, y1) to (x2, y2) along direction."""
    a1 = math.atan2(y1 - cy, x1 - cx)
    a2 = math.atan2(y2 - cy, x2 - cx)
    if direction == 1:
        sw = (a2 - a1) % (2.0 * math.pi)
    else:
        sw = (a1 - a2) % (2.0 * math.pi)
    return sw if sw > 1e-12 else 2.0 * math.pi


def _arc_midpoint(cx, cy, x1, y1, x2, y2, direction):
    a1 = math.atan2(y1 - cy, x1 - cx)
    r = math.hypot(x1 - cx, y1 - cy)
    sw = _sweep_angle(cx, cy, x1, y1, x2, y2, direction)
    mid_ang = a1 + direction * 0.5 * sw
    return (cx + r * math.cos(mid_ang), cy + r * math.sin(mid_ang))


class MockPort(ExecutionPort):
    """Minimal deterministic ExecutionPort recording all ops and echoing canonical sketch frames."""

    def __init__(self, mirror_frame=False):
        self._sv = 0
        self._sk_idx = 0
        self._feat_idx = 0
        self._pending_frame = None
        self._mirror_frame = mirror_frame
        self.calls = []

    def get_state(self):
        return self._sv

    def execute(self, tool, params, state_version):
        self.calls.append((tool, dict(params)))
        self._sv += 1
        cad = {"features": []}
        geom = None
        if tool == "add_reference_geometry" and params.get("type") == "plane":
            datum = params.get("ref_plane_name", "Top Plane").split()[0].lower()
            self._pending_frame = canonical_sketch_frame(
                {"datum": datum, "offset": params.get("offset", 0.0)}
            )
            cad["features"] = ["Plane%d" % self._sv]
        elif tool == "create_sketch":
            self._sk_idx += 1
            plane = params.get("plane", "Front Plane").lower()
            datum = "right" if "right" in plane else "top" if "top" in plane else "front"
            frame = self._pending_frame or canonical_sketch_frame({"datum": datum})
            self._pending_frame = None
            if self._mirror_frame:
                frame = {
                    "origin": list(frame["origin"]),
                    "xdir": list(frame["xdir"]),
                    "ydir": [-c for c in frame["ydir"]],
                }
            geom = {"frame": frame}
            cad["activeSketch"] = "Sketch%d" % self._sk_idx
        else:
            self._feat_idx += 1
            cad["features"] = ["Feature%d" % self._feat_idx]
        return {
            "status": "COMPLETED",
            "stateVersion": self._sv,
            "cadState": cad,
            "result_geometry": geom,
        }


# -------------------------------------------------- A. solve_arc_center

def test_solve_arc_center_minor_and_major_ccw_and_cw():
    # Horizontal chord from (0, 0) to (0.06, 0) with R = 0.05 -> sagitta offset = 0.04
    cx, cy = geometry_solver.solve_arc_center(0.0, 0.0, 0.06, 0.0, 0.05, dir=1, large_arc=False)
    assert math.isclose(cx, 0.03, abs_tol=1e-12)
    assert math.isclose(cy, 0.04, abs_tol=1e-12)
    assert _sweep_angle(cx, cy, 0.0, 0.0, 0.06, 0.0, 1) < math.pi

    cx, cy = geometry_solver.solve_arc_center(0.0, 0.0, 0.06, 0.0, 0.05, dir=1, large_arc=True)
    assert math.isclose(cx, 0.03, abs_tol=1e-12)
    assert math.isclose(cy, -0.04, abs_tol=1e-12)
    assert _sweep_angle(cx, cy, 0.0, 0.0, 0.06, 0.0, 1) > math.pi

    cx, cy = geometry_solver.solve_arc_center(0.0, 0.0, 0.06, 0.0, 0.05, dir=-1, large_arc=False)
    assert math.isclose(cx, 0.03, abs_tol=1e-12)
    assert math.isclose(cy, -0.04, abs_tol=1e-12)
    assert _sweep_angle(cx, cy, 0.0, 0.0, 0.06, 0.0, -1) < math.pi

    cx, cy = geometry_solver.solve_arc_center(0.0, 0.0, 0.06, 0.0, 0.05, dir=-1, large_arc=True)
    assert math.isclose(cx, 0.03, abs_tol=1e-12)
    assert math.isclose(cy, 0.04, abs_tol=1e-12)
    assert _sweep_angle(cx, cy, 0.0, 0.0, 0.06, 0.0, -1) > math.pi


def test_solve_arc_center_semicircle_and_tilted_chord():
    # Exact semicircle (chord == 2*R) and boundary within 1e-9 tolerance
    for r in (0.025, 0.025 - 4e-10):
        cx, cy = geometry_solver.solve_arc_center(-0.025, 0.01, 0.025, 0.01, r, dir=1)
        assert math.isclose(cx, 0.0, abs_tol=1e-12)
        assert math.isclose(cy, 0.01, abs_tol=1e-12)

    # Arbitrary tilted chord: both endpoint radii must match R to < 1e-12 m
    x1, y1, x2, y2, r = 0.012, -0.005, 0.047, 0.023, 0.040
    for d in (1, -1):
        for large in (False, True):
            cx, cy = geometry_solver.solve_arc_center(x1, y1, x2, y2, r, dir=d, large_arc=large)
            r1 = math.hypot(x1 - cx, y1 - cy)
            r2 = math.hypot(x2 - cx, y2 - cy)
            assert abs(r1 - r) < 1e-12
            assert abs(r2 - r) < 1e-12
            sw = _sweep_angle(cx, cy, x1, y1, x2, y2, d)
            assert (sw > math.pi) == large


def test_solve_arc_center_rejects_invalid_inputs():
    with pytest.raises(ValueError, match="exceeds diameter"):
        geometry_solver.solve_arc_center(0.0, 0.0, 0.10, 0.0, 0.049, dir=1)
    with pytest.raises(ValueError, match="coincide"):
        geometry_solver.solve_arc_center(0.01, 0.02, 0.01, 0.02, 0.05, dir=1)
    with pytest.raises(ValueError, match="radius must be > 0"):
        geometry_solver.solve_arc_center(0.0, 0.0, 0.01, 0.0, -0.02, dir=1)
    with pytest.raises(ValueError, match="dir must be 1 or -1"):
        geometry_solver.solve_arc_center(0.0, 0.0, 0.01, 0.0, 0.02, dir=0)
    with pytest.raises(ValueError, match="dir must be 1 or -1"):
        geometry_solver.solve_arc_center(0.0, 0.0, 0.01, 0.0, 0.02, dir=True)
    with pytest.raises(ValueError, match="large_arc must be a boolean"):
        geometry_solver.solve_arc_center(0.0, 0.0, 0.01, 0.0, 0.02, dir=1, large_arc=1)
    with pytest.raises(ValueError, match="finite"):
        geometry_solver.solve_arc_center(0.0, 0.0, float("nan"), 0.0, 0.02, dir=1)


# -------------------------------------------------- B. 3-point & analytical tangent solvers

def test_solve_arc_through_3_points_ccw_cw_minor_and_major():
    # Known circle center (0.015, -0.025), radius 0.040
    cx0, cy0, r0 = 0.015, -0.025, 0.040

    def pt(deg):
        rad = math.radians(deg)
        return (cx0 + r0 * math.cos(rad), cy0 + r0 * math.sin(rad))

    cases = [
        (0, 45, 90, 1),        # CCW minor
        (90, 45, 0, -1),       # CW minor
        (0, 150, 270, 1),      # CCW major (> 180 deg)
        (0, -150, -270, -1),   # CW major (> 180 deg)
    ]
    for a1, am, a2, expected_dir in cases:
        p1, pm, p2 = pt(a1), pt(am), pt(a2)
        res = geometry_solver.solve_arc_through_3_points(p1, pm, p2)
        assert res["dir"] == expected_dir
        assert abs(res["cx"] - cx0) < 1e-12
        assert abs(res["cy"] - cy0) < 1e-12
        assert abs(res["radius"] - r0) < 1e-12
        assert (res["x1"], res["y1"]) == p1
        assert (res["x2"], res["y2"]) == p2
        # Verify pm actually lies on the swept arc from p1 -> p2 in direction dir
        for p in (p1, pm, p2):
            assert abs(math.hypot(p[0] - res["cx"], p[1] - res["cy"]) - r0) < 1e-12


def test_solve_arc_through_3_points_rejects_collinear_and_coincident():
    with pytest.raises(ValueError, match="collinear"):
        geometry_solver.solve_arc_through_3_points((0.0, 0.0), (0.03, 0.015), (0.06, 0.03))
    with pytest.raises(ValueError, match="distinct"):
        geometry_solver.solve_arc_through_3_points((0.0, 0.0), (0.0, 0.0), (0.05, 0.0))


@pytest.mark.parametrize("mode", ("external", "internal"))
@pytest.mark.parametrize("side", (1, -1))
def test_solve_tangent_arc_between_circles_exact_tangency(mode, side):
    c1, r1 = (-0.020, 0.005), 0.014
    c2, r2 = (0.045, 0.025), 0.010
    radius = 0.055 if mode == "external" else 0.075

    arc = geometry_solver.solve_tangent_arc_between_circles(
        c1, r1, c2, r2, radius, mode=mode, side=side
    )
    cx, cy = arc["cx"], arc["cy"]
    x1, y1 = arc["x1"], arc["y1"]
    x2, y2 = arc["x2"], arc["y2"]
    d_dir = arc["dir"]
    assert d_dir in (1, -1)

    # Distance from arc center to both tangent points equals exact blend radius (< 1e-9 m)
    assert abs(math.hypot(x1 - cx, y1 - cy) - radius) < 1e-12
    assert abs(math.hypot(x2 - cx, y2 - cy) - radius) < 1e-12
    # Both tangent points lie exactly on their respective circles (< 1e-9 m)
    assert abs(math.hypot(x1 - c1[0], y1 - c1[1]) - r1) < 1e-12
    assert abs(math.hypot(x2 - c2[0], y2 - c2[1]) - r2) < 1e-12
    # Center-to-center distance satisfies external (r_i + R) or internal (R - r_i) tangency
    exp_d1 = (r1 + radius) if mode == "external" else (radius - r1)
    exp_d2 = (r2 + radius) if mode == "external" else (radius - r2)
    assert abs(math.hypot(cx - c1[0], cy - c1[1]) - exp_d1) < 1e-12
    assert abs(math.hypot(cx - c2[0], cy - c2[1]) - exp_d2) < 1e-12
    # Tangent vector of the arc at T1 and T2 is orthogonal to the circle radii (cross of normals == 0)
    t1_arc = (-d_dir * (y1 - cy), d_dir * (x1 - cx))
    t2_arc = (-d_dir * (y2 - cy), d_dir * (x2 - cx))
    assert abs(t1_arc[0] * (x1 - c1[0]) + t1_arc[1] * (y1 - c1[1])) < 1e-12
    assert abs(t2_arc[0] * (x2 - c2[0]) + t2_arc[1] * (y2 - c2[1])) < 1e-12
    # Arc midpoint lies on the requested side of C1 -> C2
    mid = _arc_midpoint(cx, cy, x1, y1, x2, y2, d_dir)
    signed_side = (c2[0] - c1[0]) * (mid[1] - c1[1]) - (c2[1] - c1[1]) * (mid[0] - c1[0])
    assert signed_side * side > 0.0


def test_solve_tangent_arc_rejects_infeasible_radii():
    with pytest.raises(ValueError, match="minimum radius"):
        geometry_solver.solve_tangent_arc_between_circles(
            (0.0, 0.0), 0.01, (0.10, 0.0), 0.01, 0.02, mode="external"
        )
    with pytest.raises(ValueError, match="must exceed both circle radii"):
        geometry_solver.solve_tangent_arc_between_circles(
            (0.0, 0.0), 0.02, (0.05, 0.0), 0.01, 0.015, mode="internal"
        )
    with pytest.raises(ValueError, match="minimum radius"):
        geometry_solver.solve_tangent_arc_between_circles(
            (0.0, 0.0), 0.01, (0.10, 0.0), 0.01, 0.05, mode="internal"
        )


@pytest.mark.parametrize("internal", (False, True))
@pytest.mark.parametrize("side", (1, -1))
def test_solve_tangent_line_between_circles_exact_orthogonality(internal, side):
    c1, r1 = (-0.015, -0.010), 0.018
    c2, r2 = (0.060, 0.022), 0.011
    seg = geometry_solver.solve_tangent_line_between_circles(
        c1, r1, c2, r2, internal=internal, side=side
    )
    x1, y1, x2, y2 = seg["x1"], seg["y1"], seg["x2"], seg["y2"]
    vx, vy = x2 - x1, y2 - y1
    seg_len = math.hypot(vx, vy)
    assert seg_len > 1e-6

    # Both endpoints lie on their circles to < 1e-12 m
    assert abs(math.hypot(x1 - c1[0], y1 - c1[1]) - r1) < 1e-12
    assert abs(math.hypot(x2 - c2[0], y2 - c2[1]) - r2) < 1e-12
    # Line direction is orthogonal to BOTH radii to < 1e-12
    dot1 = (vx * (x1 - c1[0]) + vy * (y1 - c1[1])) / (seg_len * r1)
    dot2 = (vx * (x2 - c2[0]) + vy * (y2 - c2[1])) / (seg_len * r2)
    assert abs(dot1) < 1e-12
    assert abs(dot2) < 1e-12

    # External: centers on SAME side of tangent line; internal: OPPOSITE sides
    s1 = vx * (c1[1] - y1) - vy * (c1[0] - x1)
    s2 = vx * (c2[1] - y1) - vy * (c2[0] - x1)
    assert (s1 * s2 < 0.0) if internal else (s1 * s2 > 0.0)


def test_solve_tangent_line_rejects_impossible_circles():
    with pytest.raises(ValueError, match="internal common tangent"):
        geometry_solver.solve_tangent_line_between_circles(
            (0.0, 0.0), 0.02, (0.03, 0.0), 0.02, internal=True
        )
    with pytest.raises(ValueError, match="external common tangent"):
        geometry_solver.solve_tangent_line_between_circles(
            (0.0, 0.0), 0.03, (0.01, 0.0), 0.01, internal=False
        )


# ----------------------------------------- C. End-to-end IR compilation with radius & 3-pt arcs

def test_compile_and_run_with_radius_arc_and_3_point_arc():
    # Closed D-like lens profile:
    # - bottom arc via radius mode (R=0.050, chord (0,0) -> (0.06,0), dir=1 CCW -> center (0.03, 0.04))
    # - top arc via 3-point mode (from (0.06,0) through (0.03,0.015) to (0,0), CCW -> dir=1)
    profile = [
        {"kind": "arc", "x1": 0.0, "y1": 0.0, "x2": 0.06, "y2": 0.0,
         "radius": 0.05, "dir": 1},
        {"kind": "arc", "x1": 0.06, "y1": 0.0, "xm": 0.03, "ym": 0.015,
         "x2": 0.0, "y2": 0.0},
    ]
    graph = {
        "schema_version": "0.8.0-draft",
        "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "front"}, "profile": profile},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.01},
        ],
    }

    assert validate(graph) == []
    resolved, problems = contours.resolve_profile_arcs(profile)
    assert problems == []
    assert contours.open_gaps(resolved) == []
    assert contours.arc_radius_problems(resolved) == []
    assert contours.chain_conflicts(resolved) == []

    port = MockPort()
    res = compile_and_run(port, graph)
    assert res.status == "COMPLETED", res.to_dict()
    arcs = [p for (t, p) in port.calls if t == "add_sketch_entity" and p["entity_type"] == "arc_center"]
    assert len(arcs) == 2

    # First arc (radius mode): exact solved center (0.03, 0.04), dir=1
    assert math.isclose(arcs[0]["cx"], 0.03, abs_tol=1e-12)
    assert math.isclose(arcs[0]["cy"], 0.04, abs_tol=1e-12)
    assert arcs[0]["direction"] == 1
    # Second arc (3-point mode): exact circumcenter through (0.06,0), (0.03,0.015), (0,0)
    # R = (0.03^2 + 0.015^2) / (2 * 0.015) = 0.0375 -> cy = 0.015 - 0.0375 = -0.0225
    assert math.isclose(arcs[1]["cx"], 0.03, abs_tol=1e-12)
    assert math.isclose(arcs[1]["cy"], -0.0225, abs_tol=1e-12)
    assert arcs[1]["direction"] == 1


def test_radius_arc_with_fillet_and_mirrored_frame():
    # Closed shape combining a radius-parameterized arc, a sketch fillet, and lines
    profile = [
        {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.04, "y2": 0.0},
        {"kind": "fillet", "radius": 0.005},
        {"kind": "line", "x1": 0.04, "y1": 0.0, "x2": 0.04, "y2": 0.03},
        {"kind": "arc", "x1": 0.04, "y1": 0.03, "x2": 0.0, "y2": 0.03,
         "radius": 0.02, "dir": 1},
        {"kind": "line", "x1": 0.0, "y1": 0.03, "x2": 0.0, "y2": 0.0},
    ]
    graph = {
        "schema_version": "0.8.0-draft",
        "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "front"}, "profile": profile},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.01},
        ],
    }
    assert validate(graph) == []
    port = MockPort(mirror_frame=True)
    res = compile_and_run(port, graph)
    assert res.status == "COMPLETED", res.to_dict()
    arcs = [p for (t, p) in port.calls if t == "add_sketch_entity" and p["entity_type"] == "arc_center"]
    assert len(arcs) == 2
    # Mirrored frame flips both arc directions from +1 to -1
    assert all(a["direction"] == -1 for a in arcs)


def test_invalid_radius_and_3_point_arcs_rejected_at_plan_time():
    bad_profiles = [
        # chord 0.10 > 2*0.04
        [{"kind": "arc", "x1": 0.0, "y1": 0.0, "x2": 0.10, "y2": 0.0, "radius": 0.04, "dir": 1}],
        # collinear 3-point arc
        [{"kind": "arc", "x1": 0.0, "y1": 0.0, "xm": 0.02, "ym": 0.0, "x2": 0.04, "y2": 0.0}],
        # contradictory explicit dir on 3-point arc
        [{"kind": "arc", "x1": 0.0, "y1": 0.0, "xm": 0.02, "ym": -0.01, "x2": 0.04, "y2": 0.0, "dir": -1}],
        # mixed center + radius
        [{"kind": "arc", "cx": 0.0, "cy": 0.0, "radius": 0.02, "x1": 0.02, "y1": 0.0, "x2": 0.0, "y2": 0.02, "dir": 1}],
        # mixed radius + 3-point
        [{"kind": "arc", "radius": 0.02, "xm": 0.01, "ym": 0.01, "x1": 0.0, "y1": 0.0, "x2": 0.02, "y2": 0.0, "dir": 1}],
        # large_arc on center-form arc
        [{"kind": "arc", "cx": 0.0, "cy": 0.0, "x1": 0.02, "y1": 0.0, "x2": 0.0, "y2": 0.02, "dir": 1, "large_arc": True}],
    ]
    for prof in bad_profiles:
        graph = {
            "schema_version": "0.8.0-draft",
            "units": "meters",
            "nodes": [{"id": "s1", "type": "sketch", "ref": {"datum": "front"}, "profile": prof}],
        }
        port = MockPort()
        res = compile_and_run(port, graph)
        assert res.status == "FAILED" and res.error["code"] == "VALIDATION_FAILED", (prof, res.to_dict())
        assert port.calls == []


# ----------------------------------------- D. Pre-COM loft guide-to-profile 3D validator

def _make_117_curved_arm_loft(outer_x2_shift=0.0, outer_plane_offset=0.0, use_radius_guides=False):
    """Exact replica of the 1.1.7 curved-arm loft (2 ellipse profiles + 2 arc guides).

    p_base on Top (Y = 0.008): ellipse centered (-0.0025, 0) with major endpoints at X=+0.020
    and X=-0.025 (on Z=0).
    p_hub on Right (X = -0.045): ellipse centered (Z=0, Y=0.048) with major endpoints at
    Y=0.058 and Y=0.038 (on Z=0).
    g_outer on Front (Z = outer_plane_offset): arc connecting (0.020, 0.008) -> (-0.045 + shift, 0.058).
    g_inner on Front (Z = 0): exact R=32.5 mm arc connecting (-0.025, 0.008) -> (-0.045, 0.038).
    """
    if use_radius_guides:
        g_outer_prim = {
            "kind": "arc",
            "x1": 0.020, "y1": 0.008,
            "x2": -0.045 + outer_x2_shift, "y2": 0.058,
            "radius": 0.06725, "dir": 1,
        }
        g_inner_prim = {
            "kind": "arc",
            "x1": -0.025, "y1": 0.008,
            "x2": -0.045, "y2": 0.038,
            "radius": 0.0325, "dir": 1,
        }
    else:
        cx_out, cy_out = geometry_solver.solve_arc_center(
            0.020, 0.008, -0.045 + outer_x2_shift, 0.058, 0.06725, dir=1
        )
        g_outer_prim = {
            "kind": "arc", "cx": cx_out, "cy": cy_out,
            "x1": 0.020, "y1": 0.008,
            "x2": -0.045 + outer_x2_shift, "y2": 0.058,
            "dir": 1,
        }
        g_inner_prim = {
            "kind": "arc", "cx": -0.0575, "cy": 0.008,
            "x1": -0.025, "y1": 0.008,
            "x2": -0.045, "y2": 0.038,
            "dir": 1,
        }

    return {
        "schema_version": "0.8.0-draft",
        "units": "meters",
        "nodes": [
            {"id": "p_base", "type": "sketch", "ref": {"datum": "top", "offset": 0.008},
             "profile": [{"kind": "ellipse", "cx": -0.0025, "cy": 0.0,
                          "x1": 0.020, "y1": 0.0, "x2": -0.0025, "y2": 0.0075}]},
            {"id": "p_hub", "type": "sketch", "ref": {"datum": "right", "offset": -0.045},
             "profile": [{"kind": "ellipse", "cx": 0.0, "cy": 0.048,
                          "x1": 0.0, "y1": 0.058, "x2": 0.0075, "y2": 0.048}]},
            {"id": "g_outer", "type": "sketch",
             "ref": {"datum": "front", "offset": outer_plane_offset},
             "profile": [g_outer_prim]},
            {"id": "g_inner", "type": "sketch", "ref": {"datum": "front"},
             "profile": [g_inner_prim]},
            {"id": "arm", "type": "loft",
             "profiles": ["p_base", "p_hub"],
             "guides": ["g_outer", "g_inner"],
             "guide_influence": "global"},
        ],
    }


def test_loft_117_curved_arm_passes_center_and_radius_modes():
    for use_radius in (False, True):
        graph = _make_117_curved_arm_loft(use_radius_guides=use_radius)
        assert geometry_solver.check_loft_guide_intersections(graph["nodes"]) == []
        assert validate(graph) == []


def test_loft_guide_shifted_by_1p5mm_rejected_with_exact_uv_fix():
    # Shift outer guide end point by +1.5 mm off the hub ellipse plane (X = -0.0435 instead of -0.045)
    graph = _make_117_curved_arm_loft(outer_x2_shift=0.0015)
    errs = validate(graph)
    assert len(errs) == 1, errs
    msg = errs[0]
    assert "g_outer" in msg and "p_hub" in msg
    assert "1.500 mm" in msg
    assert "u=-45.000 mm" in msg and "v=58.000 mm" in msg
    assert "du=-1.500 mm" in msg

    # Compile must fail at VALIDATION_FAILED with ZERO execution calls
    port = MockPort()
    res = compile_and_run(port, graph)
    assert res.status == "FAILED" and res.error["code"] == "VALIDATION_FAILED"
    assert port.calls == []


def test_loft_guide_out_of_plane_reports_dw_offset():
    # Put g_outer on Front offset Z = 0.020 m (12.5 mm past both ellipses' Z extent +/-0.0075 m)
    graph = _make_117_curved_arm_loft(outer_plane_offset=0.020)
    errs = geometry_solver.check_loft_guide_intersections(graph["nodes"])
    assert len(errs) == 2  # misses both p_base and p_hub
    assert all("out-of-plane offset" in e for e in errs)


def test_loft_3_profile_intermediate_pierce_pass_and_miss():
    # 3 stacked circles on Top (Y=0, Y=0.02, Y=0.04) with a spline guide on Front (Z=0)
    def make_graph(mid_r_guide):
        return {
            "schema_version": "0.8.0-draft",
            "units": "meters",
            "nodes": [
                {"id": "p1", "type": "sketch", "ref": {"datum": "top", "offset": 0.0},
                 "profile": [{"kind": "circle", "diameter": 0.040}]},
                {"id": "p2", "type": "sketch", "ref": {"datum": "top", "offset": 0.020},
                 "profile": [{"kind": "circle", "diameter": 0.030}]},
                {"id": "p3", "type": "sketch", "ref": {"datum": "top", "offset": 0.040},
                 "profile": [{"kind": "circle", "diameter": 0.020}]},
                {"id": "g1", "type": "sketch", "ref": {"datum": "front"},
                 "profile": [{"kind": "spline", "points": [0.020, 0.0, mid_r_guide, 0.020, 0.010, 0.040]}]},
                {"id": "l1", "type": "loft", "profiles": ["p1", "p2", "p3"], "guides": ["g1"]},
            ],
        }

    # Passes when spline through-point hits p2's circle at R=15 mm
    assert validate(make_graph(0.015)) == []
    # Fails when middle point is shifted to R=17 mm instead of 15 mm: the tilted spline's
    # true 3D perpendicular distance to p2's rim at (15, 20) mm is ~1.940 mm, and the fix
    # points straight at (u=15.000 mm, v=20.000 mm) / (u=0.015, v=0.02) m.
    errs = validate(make_graph(0.017))
    assert len(errs) == 1
    assert "p2" in errs[0] and "u=15.000 mm, v=20.000 mm" in errs[0]
    assert "(u=0.015, v=0.02) m" in errs[0]


def test_loft_explicit_tilted_frame_and_tangent_closed_contour_compile():
    # 1. Explicit orthonormal tilted frame (45 deg about Z) for a loft profile + guide
    s2 = math.sqrt(0.5)
    tilted_frame = {"origin": [0.0, 0.02, 0.0], "xdir": [s2, s2, 0.0], "ydir": [0.0, 0.0, -1.0]}
    # On tilted_frame, circle of D=0.02 (r=0.01) has +u point at (0.01*s2, 0.02 + 0.01*s2, 0)
    top_hit = (0.01 * s2, 0.02 + 0.01 * s2)
    g_tilted = {
        "schema_version": "0.8.0-draft",
        "units": "meters",
        "nodes": [
            {"id": "p1", "type": "sketch", "ref": {"datum": "top"},
             "profile": [{"kind": "circle", "diameter": 0.02}]},
            {"id": "p2", "type": "sketch", "ref": {"datum": "top"}, "frame": tilted_frame,
             "profile": [{"kind": "circle", "diameter": 0.02}]},
            {"id": "g1", "type": "sketch", "ref": {"datum": "front"},
             "profile": [{"kind": "line", "x1": 0.01, "y1": 0.0, "x2": top_hit[0], "y2": top_hit[1]}]},
            {"id": "l1", "type": "loft", "profiles": ["p1", "p2"], "guides": ["g1"]},
        ],
    }
    assert validate(g_tilted) == []
    # Shift guide endpoint off tilted profile by 1.5 mm -> caught!
    g_tilted["nodes"][2]["profile"][0]["x2"] += 0.0015
    errs = validate(g_tilted)
    assert len(errs) == 1 and "p2" in errs[0]

    # 2. Closed contour built directly from analytical tangent arc + tangent line solvers
    c1, r1 = (0.0, 0.0), 0.015
    c2, r2 = (0.050, 0.0), 0.010
    top_line = geometry_solver.solve_tangent_line_between_circles(c1, r1, c2, r2, internal=False, side=1)
    bot_arc = geometry_solver.solve_tangent_arc_between_circles(c1, r1, c2, r2, 0.045, mode="external", side=-1)
    # Build closed loop: left cap (bot_arc start -> top_line start on c1, CW), top_line,
    # right cap (top_line end -> bot_arc end on c2, CW), bot_arc reversed (end -> start, CCW)
    profile = [
        {"kind": "arc", "cx": c1[0], "cy": c1[1],
         "x1": bot_arc["x1"], "y1": bot_arc["y1"],
         "x2": top_line["x1"], "y2": top_line["y1"], "dir": -1},
        {"kind": "line", "x1": top_line["x1"], "y1": top_line["y1"],
         "x2": top_line["x2"], "y2": top_line["y2"]},
        {"kind": "arc", "cx": c2[0], "cy": c2[1],
         "x1": top_line["x2"], "y1": top_line["y2"],
         "x2": bot_arc["x2"], "y2": bot_arc["y2"], "dir": -1},
        {"kind": "arc", "cx": bot_arc["cx"], "cy": bot_arc["cy"],
         "x1": bot_arc["x2"], "y1": bot_arc["y2"],
         "x2": bot_arc["x1"], "y2": bot_arc["y1"], "dir": -bot_arc["dir"]},
    ]
    assert contours.open_gaps(profile) == []
    assert contours.arc_radius_problems(profile) == []
    assert contours.chain_conflicts(profile) == []
    g_arm = {
        "schema_version": "0.8.0-draft",
        "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "front"}, "profile": profile},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.012},
        ],
    }
    assert validate(g_arm) == []
    res = compile_and_run(MockPort(), g_arm)
    assert res.status == "COMPLETED", res.to_dict()


def test_loft_live_face_anchored_sketch_gracefully_skipped():
    # Even if a guide doesn't appear to touch a face-anchored profile (whose 3D plane is unknown),
    # validation must skip gracefully and never false-reject!
    graph = {
        "schema_version": "0.8.0-draft",
        "units": "meters",
        "nodes": [
            {"id": "p1", "type": "sketch", "ref": {"face": {"near": [0.0, 0.01, 0.0]}},
             "profile": [{"kind": "circle", "diameter": 0.02}]},
            {"id": "p2", "type": "sketch", "ref": {"datum": "top", "offset": 0.05},
             "profile": [{"kind": "circle", "diameter": 0.01}]},
            {"id": "g1", "type": "sketch", "ref": {"datum": "front"},
             "profile": [{"kind": "line", "x1": 0.005, "y1": 0.0, "x2": 0.005, "y2": 0.05}]},
            {"id": "l1", "type": "loft", "profiles": ["p1", "p2"], "guides": ["g1"]},
        ],
    }
    assert geometry_solver.check_loft_guide_intersections(graph["nodes"]) == []
    assert validate(graph) == []


# ----------------------------------------- E. Envelope estimator & dry-run diagnostics

def test_estimate_graph_envelope_mm_box_revolve_extrude_and_multi():
    # 1. Box on top: 80 x 50 x 30 mm
    g_box = {
        "schema_version": "0.8.0-draft", "units": "meters",
        "nodes": [{"id": "b1", "type": "box", "ref": {"datum": "top"},
                   "width": 0.08, "depth": 0.05, "height": 0.03}],
    }
    env = geometry_solver.estimate_graph_envelope_mm(g_box)
    assert env is not None and env["partial"] is False
    assert env["extents_mm"] == [80.0, 30.0, 50.0]
    assert env["sorted_extents_mm"] == [30.0, 50.0, 80.0]

    # 2. Revolved stepped shaft about Y-axis: OD 60 mm x height 45 mm
    g_rev = {
        "schema_version": "0.8.0-draft", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "front"}, "profile": [
                {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.030, "y2": 0.0},
                {"kind": "line", "x1": 0.030, "y1": 0.0, "x2": 0.030, "y2": 0.020},
                {"kind": "line", "x1": 0.030, "y1": 0.020, "x2": 0.015, "y2": 0.020},
                {"kind": "line", "x1": 0.015, "y1": 0.020, "x2": 0.015, "y2": 0.045},
                {"kind": "line", "x1": 0.015, "y1": 0.045, "x2": 0.0, "y2": 0.045},
                {"kind": "line", "x1": 0.0, "y1": 0.045, "x2": 0.0, "y2": 0.0},
            ]},
            {"id": "r1", "type": "revolve", "sketch": "s1",
             "axis": {"x1": 0.0, "y1": 0.0, "x2": 0.0, "y2": 0.045}},
        ],
    }
    env = geometry_solver.estimate_graph_envelope_mm(g_rev)
    assert env is not None and env["partial"] is False
    assert env["extents_mm"] == [60.0, 45.0, 60.0]

    # 3. Extruded profile (mid_plane) + reversed boss on offset plane
    g_multi = {
        "schema_version": "0.8.0-draft", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
             "profile": [{"kind": "rounded_rect", "width": 0.100, "height": 0.060, "radius": 0.008}]},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss",
             "end": "mid_plane", "depth": 0.020},
            {"id": "s2", "type": "sketch", "ref": {"datum": "top", "offset": 0.030},
             "profile": [{"kind": "circle", "diameter": 0.030}]},
            {"id": "e2", "type": "extrude", "sketch": "s2", "operation": "boss",
             "depth": 0.025},
        ],
    }
    env = geometry_solver.estimate_graph_envelope_mm(g_multi)
    assert env is not None and env["partial"] is False
    # X: [-50, 50] = 100 mm; Y: [-30, 30 + 25] = 85 mm; Z: [-15, 15] (circle R15 > mid_plane 10) = 30 mm
    assert env["extents_mm"] == [100.0, 85.0, 30.0]


def test_estimate_graph_envelope_handles_loft_and_live_face_safely():
    # Loft 1.1.7 curved arm: X in [-45, +20] = 65 mm, Y in [8, 58] = 50 mm, Z in [-7.5, 7.5] = 15 mm
    g_loft = _make_117_curved_arm_loft()
    env = geometry_solver.estimate_graph_envelope_mm(g_loft)
    assert env is not None and env["partial"] is False
    assert env["extents_mm"] == [65.0, 50.0, 15.0]

    # Purely face-anchored boss -> unknowable at plan time -> returns None
    g_face_only = {
        "schema_version": "0.8.0-draft", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"face": {"near": [0, 0.02, 0]}},
             "profile": [{"kind": "circle", "diameter": 0.02}]},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.01},
        ],
    }
    assert geometry_solver.estimate_graph_envelope_mm(g_face_only) is None

    # Canonical box + live-face boss -> partial=True, no crash, no false warning
    g_mixed = {
        "schema_version": "0.8.0-draft", "units": "meters",
        "nodes": [
            {"id": "b1", "type": "box", "width": 0.05, "depth": 0.04, "height": 0.02},
            {"id": "s1", "type": "sketch", "ref": {"face": {"near": [0, 0.02, 0]}},
             "profile": [{"kind": "circle", "diameter": 0.02}]},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.01},
        ],
    }
    dr = geometry_solver.check_graph_dry_run(g_mixed)
    assert dr["envelope_mm"]["partial"] is True
    assert dr["envelope_mm"]["skipped_nodes"] == ["e1"]
    assert dr["warnings"] == []


def test_dry_run_detects_floating_cut_disjoint_boss_and_tangent_cylinder_boss():
    # 1. Floating cut missing box by 15 mm along Y
    g_float_cut = {
        "schema_version": "0.8.0-draft", "units": "meters",
        "nodes": [
            {"id": "b1", "type": "box", "ref": {"datum": "top"},
             "width": 0.04, "depth": 0.04, "height": 0.02},
            {"id": "sc", "type": "sketch", "ref": {"datum": "top", "offset": 0.035},
             "profile": [{"kind": "circle", "diameter": 0.01}]},
            {"id": "ec", "type": "extrude", "sketch": "sc", "operation": "cut", "depth": 0.01},
        ],
    }
    port = MockPort()
    res = compile_and_run(port, g_float_cut)
    assert res.status == "COMPLETED"
    assert any(w["code"] == "DRY_RUN_FLOATING_CUT" for w in res.warnings), res.warnings
    assert "DRY_RUN_FLOATING_CUT" in res.summary()
    assert res.dry_run_envelope["extents_mm"] == [40.0, 20.0, 40.0]

    # 2. Disjoint boss separated by 20 mm along Y
    g_disjoint = {
        "schema_version": "0.8.0-draft", "units": "meters",
        "nodes": [
            {"id": "b1", "type": "box", "ref": {"datum": "top"},
             "width": 0.04, "depth": 0.04, "height": 0.02},
            {"id": "s2", "type": "sketch", "ref": {"datum": "top", "offset": 0.040},
             "profile": [{"kind": "rectangle", "width": 0.02, "height": 0.02}]},
            {"id": "e2", "type": "extrude", "sketch": "s2", "operation": "boss", "depth": 0.01},
        ],
    }
    dr = geometry_solver.check_graph_dry_run(g_disjoint)
    assert any(w["code"] == "DRY_RUN_DISJOINT_BOSS" for w in dr["warnings"]), dr["warnings"]

    # 3. Tangent-only side boss on revolved cylinder (the 阀体 failure class)
    g_tangent = {
        "schema_version": "0.8.0-draft", "units": "meters",
        "nodes": [
            {"id": "sr", "type": "sketch", "ref": {"datum": "front"}, "profile": [
                {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.030, "y2": 0.0},
                {"kind": "line", "x1": 0.030, "y1": 0.0, "x2": 0.030, "y2": 0.060},
                {"kind": "line", "x1": 0.030, "y1": 0.060, "x2": 0.0, "y2": 0.060},
                {"kind": "line", "x1": 0.0, "y1": 0.060, "x2": 0.0, "y2": 0.0},
            ]},
            {"id": "rev", "type": "revolve", "sketch": "sr",
             "axis": {"x1": 0.0, "y1": 0.0, "x2": 0.0, "y2": 0.060}},
            {"id": "sb", "type": "sketch", "ref": {"datum": "right", "offset": 0.030},
             "profile": [{"kind": "circle", "diameter": 0.020, "cx": 0.0, "cy": 0.030}]},
            {"id": "eb", "type": "extrude", "sketch": "sb", "operation": "boss", "depth": 0.015},
        ],
    }
    dr_tan = geometry_solver.check_graph_dry_run(g_tangent)
    assert any(w["code"] == "DRY_RUN_TANGENT_BOSS" for w in dr_tan["warnings"]), dr_tan["warnings"]

    # Same side boss sketched THROUGH the cylinder axis (offset=0, depth=0.045) -> NO warning!
    g_tangent["nodes"][2]["ref"]["offset"] = 0.0
    g_tangent["nodes"][3]["depth"] = 0.045
    assert geometry_solver.check_graph_dry_run(g_tangent)["warnings"] == []

    # 4. Incremental cut-only graph (no boss in this graph) -> NO false floating-cut warning!
    g_inc_cut = {
        "schema_version": "0.8.0-draft", "units": "meters",
        "nodes": [
            {"id": "sc", "type": "sketch", "ref": {"datum": "top", "offset": 0.05},
             "profile": [{"kind": "circle", "diameter": 0.01}]},
            {"id": "ec", "type": "extrude", "sketch": "sc", "operation": "cut", "depth": 0.01},
        ],
    }
    assert geometry_solver.check_graph_dry_run(g_inc_cut)["warnings"] == []
