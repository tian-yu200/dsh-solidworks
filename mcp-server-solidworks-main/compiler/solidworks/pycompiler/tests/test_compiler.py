"""Offline unit tests for pycompiler — a FAKE ExecutionPort, NO live SolidWorks.

Proves the lowering order, the reference resolver (picks the +Y top face), structural-validation
rejection (no execution calls), and partial-progress reporting on an injected sub-op failure.

Run two ways:
  - standalone:  python compiler/solidworks/pycompiler/tests/test_compiler.py
  - pytest:      pytest compiler/solidworks/pycompiler/tests/test_compiler.py
"""
import copy
import math
import json
import os
import re
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_COMPILER_ROOT = os.path.dirname(os.path.dirname(_HERE))  # compiler/solidworks/
if _COMPILER_ROOT not in sys.path:
    sys.path.insert(0, _COMPILER_ROOT)

from pycompiler.compiler import compile_and_run          # noqa: E402
from pycompiler.execution_port import ExecutionPort       # noqa: E402
from pycompiler import contours as _contours             # noqa: E402

# A canonical box's 6 planar faces. The +Y face at y=0.05 is the unambiguous "top".
_BOX_FACES = json.dumps({
    "face_count": 6,
    "faces": [
        {"i": 0, "planar": True, "area": 0.0025, "normal": [0, 1, 0],  "point": [0, 0.05, 0]},
        {"i": 1, "planar": True, "area": 0.0025, "normal": [0, -1, 0], "point": [0, 0.0, 0]},
        {"i": 2, "planar": True, "area": 0.0025, "normal": [1, 0, 0],  "point": [0.025, 0.025, 0]},
        {"i": 3, "planar": True, "area": 0.0025, "normal": [-1, 0, 0], "point": [-0.025, 0.025, 0]},
        {"i": 4, "planar": True, "area": 0.0025, "normal": [0, 0, 1],  "point": [0, 0.025, 0.025]},
        {"i": 5, "planar": True, "area": 0.0025, "normal": [0, 0, -1], "point": [0, 0.025, -0.025]},
    ],
})

EXAMPLE = {
    "schema_version": "0.0.1-draft-ir-exp",
    "units": "meters",
    "nodes": [
        {"id": "n1", "type": "box", "ref": {"datum": "top"},
         "width": 0.05, "depth": 0.05, "height": 0.05},
        {"id": "n2", "type": "hole",
         "ref": {"node_face": {"node": "n1", "selector": "top"}, "position": "center"},
         "diameter": 0.01, "depth": "through_all"},
    ],
}


class FakePort(ExecutionPort):
    """Records calls, bumps state_version on writes, returns canned payloads for analyze_model
    (per analysis_type: faces / edges). add_reference_geometry returns a LOCALIZED created-plane
    name ('Düzlem1') so the FROM_PREV_FEATURE substitution is proven
    localization-independent. fail_on=(tool, nth) injects a FAILED response on the nth call.

    set_part_material mirrors the live layer exactly: MATERIALS is what the database contains,
    `material=` is what the part carries BEFORE the call, and UNAPPLICABLE names a material that IS
    in the database but whose setter is refused. A positively-absent name fails MATERIAL_NOT_FOUND,
    a present-but-refused one fails MATERIAL_NOT_APPLIED, and EVERY response — success and failure —
    reports the material actually on the part in cadState.features ("<none>" when nothing is set),
    with the state_version unchanged on a failure."""

    MATERIALS = frozenset({"1060 Alloy", "AISI 1020", "ABS", "Nylon 6/10", "Gray Cast Iron",
                           "Refused Material"})
    # In the database, but the fake's setter refuses it (models an apply failure, not a miss).
    UNAPPLICABLE = frozenset({"Refused Material"})
    DEFAULT_LIBRARY = "SolidWorks Materials"

    def __init__(self, faces=_BOX_FACES, edges=None, fail_on=None, sketch_frame="auto",
                 asm_faces=None, asm_edges=None, material=None, material_library=None):
        self._sv = 0
        self._faces = faces
        self._edges = edges
        self._fail_on = fail_on
        self._sketch_frame = sketch_frame  # echoed by create_sketch (the MEASURED rebuild frame)
        self._offset_frame = None
        self._asm_faces = asm_faces or {}  # component Name2 -> faces JSON payload
        self._asm_edges = asm_edges or {}  # component Name2 -> edges JSON payload
        self._insert_counts = {}           # part basename -> instance counter (Name2 numbering)
        self._counts = {}
        self.calls = []  # list of (tool, params)
        # What the document already carries — a pre-existing material must survive a refused apply.
        self._material = material
        self._material_library = material_library or self.DEFAULT_LIBRARY

    def _material_state_features(self):
        # An unset property reads back empty for BOTH name and database, exactly as
        # GetMaterialPropertyName2 does on a part with no material.
        if not self._material:
            return ["material=<none>", "library=<none>"]
        return ["material=%s" % self._material,
                "library=%s" % (self._material_library or self.DEFAULT_LIBRARY)]

    def _material_failure(self, code, requested, library, reason):
        return {"status": "FAILED", "stateVersion": self._sv,
                "cadState": {"features": self._material_state_features()},
                "error": {"code": code,
                          "message": "Material '%s' was not applied: %s ('%s', library '%s'). "
                                     "The part now carries '%s'."
                                     % (requested, reason, requested, library,
                                        self._material or "<none>")}}

    def get_state(self):
        return self._sv

    def execute(self, tool, params, state_version):
        if tool == "add_reference_geometry" and params.get("type") == "plane":
            from pycompiler.ir_schema import canonical_sketch_frame
            self._offset_frame = canonical_sketch_frame({"datum": params["ref_plane_name"].split()[0].lower(), "offset": params["offset"]})
        self.calls.append((tool, dict(params)))
        self._counts[tool] = self._counts.get(tool, 0) + 1
        if self._fail_on and self._fail_on[0] == tool and self._counts[tool] == self._fail_on[1]:
            return {"status": "FAILED", "stateVersion": self._sv,
                    "error": {"code": "EXTRUSION_FAILED", "message": "injected failure"}}
        if tool == "set_part_material":
            name = (params.get("material_name") or "").strip()
            library = params.get("library") or self.DEFAULT_LIBRARY
            if name not in self.MATERIALS:
                # Positively absent from the database: the only case the live layer calls
                # MATERIAL_NOT_FOUND, and the part keeps whatever it already had.
                return self._material_failure(
                    "MATERIAL_NOT_FOUND", name, library,
                    "not present in the material database")
            if name in self.UNAPPLICABLE:
                # Present, but the setter refused — a real failure, and a fatal code.
                return self._material_failure(
                    "MATERIAL_NOT_APPLIED", name, library,
                    "present in the database but not applied by the setter")
            self._material, self._material_library = name, library
            self._sv += 1
            return {"status": "COMPLETED", "stateVersion": self._sv,
                    "cadState": {"features": self._material_state_features()}}
        if tool == "analyze_model":
            payload = self._edges if params.get("analysis_type") == "edges" else self._faces
            return {"status": "COMPLETED", "stateVersion": self._sv,
                    "cadState": {"features": [payload] if payload else []}}
        if tool == "analyze_assembly":
            src = self._asm_edges if params.get("analysis_type") == "edges" else self._asm_faces
            payload = src.get(params.get("component"))
            return {"status": "COMPLETED", "stateVersion": self._sv,
                    "cadState": {"features": [payload] if payload else []}}
        if tool == "insert_component":
            # Mirrors the live layer: features[0] = the PLAIN instance-numbered Name2
            # (SolidWorks numbers instances per source part).
            self._sv += 1
            base = params["file_path"].replace("\\", "/").rsplit("/", 1)[-1].rsplit(".", 1)[0]
            n = self._insert_counts.get(base, 0) + 1
            self._insert_counts[base] = n
            return {"status": "COMPLETED", "stateVersion": self._sv,
                    "cadState": {"features": ["%s-%d" % (base, n), "fixed=%s" % params.get("fixed")]}}
        if tool == "add_mate":
            self._sv += 1
            return {"status": "COMPLETED", "stateVersion": self._sv,
                    "cadState": {"features": ["Mate%d" % self._sv]}}
        self._sv += 1  # a write op bumps state_version
        # Feature-creating tools echo a LOCALIZED created-feature name (mirrors the live layer:
        # cadState.features = [feature.Name]) so the FROM_PREV_FEATURE / node_feature
        # substitutions are proven localization-independent.
        _names = {"add_reference_geometry": "Düzlem1",
                  "extrude_feature": "Ekstrüzyon%d" % self._sv,
                  "add_edge_feature": "Radyus%d" % self._sv,
                  "create_helix": "Helezon%d" % self._sv,
                  "create_rib": "Feder%d" % self._sv,
                  "create_pattern": "DairPatern%d" % self._sv,
                  "sheet_metal_feature": "SacFeature%d" % self._sv}
        feats = [_names[tool]] if tool in _names else []
        resp = {"status": "COMPLETED", "stateVersion": self._sv, "cadState": {"features": feats}}
        if tool == "create_sketch":
            # A created sketch echoes its runtime NAME in cadState.activeSketch (localized here) so
            # the compiler can reference it later by name (a loft's profiles) — localization-proof.
            resp["cadState"]["activeSketch"] = "Çizim%d" % self._sv
            if self._sketch_frame is not None:
                frame = self._sketch_frame
                if frame == "auto":
                    from pycompiler.ir_schema import canonical_sketch_frame
                    if params.get("on_face"):
                        faces = json.loads(self._faces)["faces"]
                        face = next(f for f in faces if f["i"] == params["face_index"])
                        axis = max(range(3), key=lambda i: abs(face["normal"][i]))
                        frame = canonical_sketch_frame({"datum": ["right", "top", "front"][axis], "offset": face["point"][axis]})
                    elif params.get("plane") == "Düzlem1":
                        frame = self._offset_frame
                    else:
                        frame = canonical_sketch_frame({"datum": params.get("plane", "Top Plane").split()[0].lower()})
                resp["result_geometry"] = {"frame": frame}  # snake_case wire (ADR-023)
        elif tool == "sheet_metal_feature" and params.get("feature_type") == "edge_flange_sketch":
            # The generated edge-flange profile sketch: no feature created yet (mirrors the live
            # layer), active sketch name + the MEASURED frame echoed like create_sketch.
            resp["cadState"]["features"] = []
            resp["cadState"]["activeSketch"] = "Çizim%d" % self._sv
            if self._sketch_frame is not None:
                resp["result_geometry"] = {"frame": self._sketch_frame}
        return resp


def _tools(port):
    return [t for (t, _p) in port.calls]


def _arc_points(params, n=400):
    """Sample an emitted arc_center op exactly as the execution layer's CreateArc does:
    +1 sweeps CCW from start to end, -1 sweeps CW (SolidWorksService.Sketch.cs:260-271
    resolves an omitted direction to the minor arc; the compiler always passes an explicit
    sign). Returns [(x, y)] including both endpoints."""
    import math
    cx, cy = params["cx"], params["cy"]
    a1 = math.atan2(params["y1"] - cy, params["x1"] - cx)
    a2 = math.atan2(params["y2"] - cy, params["x2"] - cx)
    r = math.hypot(params["x1"] - cx, params["y1"] - cy)
    if params["direction"] > 0:
        while a2 < a1:
            a2 += 2.0 * math.pi
    else:
        while a2 > a1:
            a2 -= 2.0 * math.pi
    return [(cx + r * math.cos(a1 + (a2 - a1) * i / n),
             cy + r * math.sin(a1 + (a2 - a1) * i / n)) for i in range(n + 1)]


def _arc_x_extent(params, n=400):
    xs = [x for (x, _y) in _arc_points(params, n)]
    return min(xs), max(xs)


def _approx(pair, tol=1e-9):
    """Float-tuple comparison without a pytest dependency (this file also runs standalone)."""
    return _Approx(pair, tol)


class _Approx:
    def __init__(self, pair, tol):
        self.pair = pair
        self.tol = tol

    def __eq__(self, other):
        return (len(other) == len(self.pair)
                and all(abs(a - b) <= self.tol for a, b in zip(other, self.pair)))

    def __repr__(self):
        return "_approx(%r, tol=%g)" % (self.pair, self.tol)


def test_example_box_hole_lowering_order():
    port = FakePort()
    r = compile_and_run(port, EXAMPLE)
    assert r.status == "COMPLETED", r.to_dict()
    assert r.nodes_completed == 2 and r.nodes_total == 2
    assert _tools(port) == [
        "create_sketch", "add_sketch_entity", "extrude_feature",   # box
        "analyze_model",                                           # resolve top face
        "create_sketch", "add_sketch_entity", "extrude_feature",   # hole
    ]
    # box on Top Plane, centred rectangle
    assert port.calls[0][1]["plane"] == "Top Plane"
    assert port.calls[1][1] == {"entity_type": "rectangle", "x1": -0.025, "y1": -0.025, "x2": 0.025, "y2": 0.025}
    assert port.calls[2][1] == {"feature_type": "boss", "depth": 0.05}
    # hole: sketch on the resolved face_index 0, circle Ø10 at centre, through cut
    assert port.calls[4][1] == {"on_face": True, "face_index": 0}
    assert port.calls[5][1] == {"entity_type": "circle", "cx": 0.0, "cy": 0.0, "radius": 0.005}
    assert port.calls[6][1] == {"feature_type": "cut", "through": True}
    # 6 write ops (analyze is read-only) -> final state_version 6
    assert r.exec_calls == 6
    assert r.final_state_version == 6


def test_resolver_picks_highest_upward_face():
    # Shuffle face order + add a higher DOWNWARD face that must be ignored.
    faces = json.loads(_BOX_FACES)
    faces["faces"].append({"i": 6, "planar": True, "area": 0.01, "normal": [0, -1, 0], "point": [0, 0.09, 0]})
    port = FakePort(faces=json.dumps(faces))
    r = compile_and_run(port, EXAMPLE)
    assert r.status == "COMPLETED", r.to_dict()
    assert port.calls[4][1]["face_index"] == 0  # still the +Y face at y=0.05, not the down-facing y=0.09


def test_validation_rejects_with_no_execution():
    bad = {"units": "millimeters", "nodes": [{"id": "n1", "type": "frobnicate"}]}
    port = FakePort()
    r = compile_and_run(port, bad)
    assert r.status == "FAILED"
    assert r.error["code"] == "VALIDATION_FAILED"
    assert port.calls == []  # nothing executed
    assert "units must be 'meters'" in r.error["message"]


def test_unsupported_selector_rejected():
    g = json.loads(json.dumps(EXAMPLE))
    g["nodes"][1]["ref"]["node_face"]["selector"] = "bottom"
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "FAILED" and r.error["code"] == "VALIDATION_FAILED"
    assert port.calls == []


def test_partial_progress_on_cut_failure():
    # Fail the 2nd extrude_feature (the hole's cut; the 1st is the box boss).
    port = FakePort(fail_on=("extrude_feature", 2))
    r = compile_and_run(port, EXAMPLE)
    assert r.status == "FAILED"
    assert r.nodes_completed == 1  # box succeeded, hole failed
    assert r.error["code"] == "EXTRUSION_FAILED"
    assert r.error["node_id"] == "n2"
    assert r.error["step"] == "extrude_feature"


def test_no_upward_face_unresolved():
    faces = {"face_count": 1, "faces": [{"i": 0, "planar": True, "area": 1.0, "normal": [0, -1, 0], "point": [0, 0, 0]}]}
    port = FakePort(faces=json.dumps(faces))
    r = compile_and_run(port, EXAMPLE)
    assert r.status == "FAILED"
    assert r.error["code"] == "REFERENCE_UNRESOLVED"
    assert r.nodes_completed == 1  # box built, hole could not resolve a top face


def test_sketch_extrude_boss_path():
    g = {
        "schema_version": "0.0.1-draft-ir-exp", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
             "profile": [{"kind": "rectangle", "width": 0.04, "height": 0.03}]},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.02},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    assert _tools(port) == ["create_sketch", "add_sketch_entity", "extrude_feature"]
    assert port.calls[0][1]["plane"] == "Front Plane"


# ---------------------------------------------------------------------------
# v0.5 vocabulary (path profile / construction / offset plane / up_to_surface / fillet anchors)
# ---------------------------------------------------------------------------

# A stepped part: base top ring at y=0.01 (i=0) and a pedestal top at y=0.02 (i=6) — the
# up_to_surface fixture (mirrors the live Test-0 pedestal part).
_STEP_FACES = json.dumps({
    "face_count": 7,
    "faces": [
        {"i": 0, "planar": True, "area": 0.0012, "normal": [0, 1, 0],  "point": [0.015, 0.01, 0.0]},
        {"i": 1, "planar": True, "area": 0.0004, "normal": [-1, 0, 0], "point": [-0.02, 0.005, 0]},
        {"i": 2, "planar": True, "area": 0.0004, "normal": [1, 0, 0],  "point": [0.02, 0.005, 0]},
        {"i": 3, "planar": True, "area": 0.0016, "normal": [0, -1, 0], "point": [0, 0.0, 0]},
        {"i": 4, "planar": False, "area": 0.0002},
        {"i": 5, "planar": True, "area": 0.0002, "normal": [0, 0, 1],  "point": [0, 0.015, 0.01]},
        {"i": 6, "planar": True, "area": 0.0004, "normal": [0, 1, 0],  "point": [0, 0.02, 0]},
    ],
})

_EDGES = json.dumps({
    "edge_count": 4,
    "edges": [
        {"i": 0, "start": [0, 0, 0], "end": [0.01, 0, 0], "mid": [0.005, 0.0, 0.0]},
        {"i": 1, "start": [0, 0, 0], "end": [0, 0.01, 0], "mid": [0.0, 0.005, 0.0]},
        {"i": 2, "start": [0, 0, 0], "end": [0, 0, 0.01], "mid": [0.0, 0.0, 0.005]},
        {"i": 3, "start": [0.01, 0, 0], "end": [0.01, 0.01, 0], "mid": [0.01, 0.005, 0.0]},
    ],
})


def test_offset_plane_sketch_uses_created_plane_name():
    # A sketch on Front Plane offset +3mm: add_reference_geometry first, then create_sketch on
    # the RETURNED (localized!) plane name — never a guessed 'Plane1'.
    g = {
        "schema_version": "0.5.0-draft", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "front", "offset": 0.003},
             "profile": [{"kind": "circle", "diameter": 0.008, "cx": 0.0, "cy": 0.0138}]},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "cut", "depth": 0.003},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    # Face preference: the offset sketch first LOOKS for an existing face on that plane
    # (analyze_model); none of the box faces sits at front+0.003 -> reference-plane fallback.
    assert _tools(port) == ["analyze_model", "add_reference_geometry", "create_sketch",
                            "add_sketch_entity", "extrude_feature"]
    assert port.calls[1][1] == {"type": "plane", "ref_plane_name": "Front Plane", "offset": 0.003}
    assert port.calls[2][1] == {"plane": "Düzlem1", "on_face": False}  # runtime name, not a guess
    assert port.calls[3][1] == {"entity_type": "circle", "cx": 0.0, "cy": 0.0138, "radius": 0.004}


def test_path_profile_line_arc_construction_params():
    g = {
        "schema_version": "0.5.0-draft", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
             "profile": [
                 {"kind": "line", "x1": -0.0065, "y1": 0.0, "x2": 0.0065, "y2": 0.0},
                 {"kind": "arc", "cx": 0.0, "cy": 0.0, "x1": 0.0065, "y1": 0.0,
                  "x2": -0.0065, "y2": 0.0, "dir": -1},
                 {"kind": "line", "x1": 0.0, "y1": -0.01, "x2": 0.0, "y2": 0.01, "construction": True},
             ]},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.003},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    assert port.calls[1][1] == {"entity_type": "line", "x1": -0.0065, "y1": 0.0, "x2": 0.0065, "y2": 0.0}
    assert port.calls[2][1] == {"entity_type": "arc_center", "cx": 0.0, "cy": 0.0,
                                "x1": 0.0065, "y1": 0.0, "x2": -0.0065, "y2": 0.0, "direction": -1}
    assert port.calls[3][1] == {"entity_type": "line", "x1": 0.0, "y1": -0.01, "x2": 0.0, "y2": 0.01,
                                "construction": True}


# ---------------------------------------------------------------------------
# Contour welding + plan-time closure (v0.7.3 — the 阀体 open-contour failure class)
# ---------------------------------------------------------------------------


def test_contour_weld_snaps_micron_gap():
    # A line end 30 µm off the arc start: the welder snaps the arc start onto the FIRST
    # anchor (the line's end — deterministic first-anchor-wins) so the build runs; the
    # exact-match closing endpoint moves nothing and is not reported; the weld is visible
    # on the create_sketch op note in the node_log.
    g = {
        "schema_version": "0.7.3-draft", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
             "profile": [
                 {"kind": "line", "x1": -0.0065, "y1": 0.0, "x2": 0.0065, "y2": 0.00003},
                 {"kind": "arc", "cx": 0.0, "cy": 0.0, "x1": 0.0065, "y1": 0.0,
                  "x2": -0.0065, "y2": 0.0, "dir": -1},
             ]},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.003},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    line = port.calls[1][1]
    assert (line["x2"], line["y2"]) == (0.0065, 0.00003)  # the first anchor never moves
    arc = port.calls[2][1]
    assert (arc["x1"], arc["y1"]) == (0.0065, 0.00003)    # snapped onto the line's end
    assert (arc["x2"], arc["y2"]) == (-0.0065, 0.0)       # exact match -> untouched
    assert "(1 endpoint(s) welded within 0.0001 m)" in r.node_log[0]["ops"][0]["note"]


def test_contour_weld_spline_endpoints():
    # Spline through-points participate: both ends weld onto the line's anchors and the
    # flat points list is rewritten in place.
    g = {
        "schema_version": "0.7.3-draft", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
             "profile": [
                 {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.01, "y2": 0.0},
                 {"kind": "spline", "points": [0.01, 0.00005, 0.005, 0.004, 0.0, 0.00005]},
             ]},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.003},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    spl = port.calls[2][1]
    assert spl["points"] == [0.01, 0.0, 0.005, 0.004, 0.0, 0.0]
    assert "(2 endpoint(s) welded within 0.0001 m)" in r.node_log[0]["ops"][0]["note"]


def test_open_contour_rejected_at_plan_time():
    # A 0.2 mm gap (> the 0.1 mm weld tolerance) on an extruded outline: rejected at
    # plan time with ZERO execution calls and the exact gap + nearest neighbour named,
    # instead of a mid-build EXTRUSION_FAILED with rollback.
    g = {
        "schema_version": "0.7.3-draft", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
             "profile": [
                 {"kind": "line", "x1": -0.0065, "y1": 0.0, "x2": 0.0065, "y2": 0.0002},
                 {"kind": "arc", "cx": 0.0, "cy": 0.0, "x1": 0.0065, "y1": 0.0,
                  "x2": -0.0065, "y2": 0.0, "dir": -1},
             ]},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "cut",
             "end": "through_all"},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "FAILED" and r.error["code"] == "VALIDATION_FAILED"
    assert port.calls == []  # nothing executed
    msg = r.error["message"]
    assert "open contour for extrude 'e1'" in msg
    assert "profile[0] (line) end at (0.0065, 0.0002)" in msg
    assert "nearest: profile[1] (arc) start, 0.0002 m away" in msg


def test_open_rib_sketch_still_allowed():
    # rib consumes an intentionally OPEN profile — never closure-checked, never welded shut.
    g = {
        "schema_version": "0.7.3-draft", "units": "meters",
        "nodes": [
            {"id": "b1", "type": "box", "width": 0.05, "depth": 0.05, "height": 0.005},
            {"id": "s1", "type": "sketch", "ref": {"datum": "right"},
             "profile": [{"kind": "line", "x1": 0.02, "y1": 0.0, "x2": 0.0, "y2": 0.02}]},
            {"id": "r1", "type": "rib", "sketch": "s1", "thickness": 0.004},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    line = port.calls[-2][1]
    assert (line["x1"], line["y1"], line["x2"], line["y2"]) == (0.02, 0.0, 0.0, 0.02)


def test_dangling_stray_segment_rejected_for_extrude():
    # A closed rectangle PLUS a non-construction stray line: the stray endpoints have no
    # partners, so the sketch is rejected for the extrude with the fix in the message
    # (mark it construction:true). Zero execution calls.
    g = {
        "schema_version": "0.7.3-draft", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
             "profile": [
                 {"kind": "rectangle", "width": 0.04, "height": 0.03},
                 {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.005, "y2": 0.005},
             ]},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.01},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "FAILED" and r.error["code"] == "VALIDATION_FAILED"
    assert port.calls == []
    assert "construction:true" in r.error["message"]


def test_non_finite_numbers_rejected():
    # NaN / +Inf / -Inf must never reach the execution layer: +inf satisfies `v > 0` and
    # json.loads accepts the bare NaN/Infinity literals, while NaN compares False to
    # everything (so it would silently count as a "paired" contour endpoint). Every
    # primitive that carries numbers is covered; ZERO execution calls in each case.
    nan, inf = float("nan"), float("inf")
    cases = [
        [{"kind": "rectangle", "width": inf, "height": 0.03}],
        [{"kind": "rectangle", "width": nan, "height": 0.03}],
        [{"kind": "circle", "diameter": inf}],
        [{"kind": "circle", "diameter": nan}],
        [{"kind": "circle", "diameter": 0.01, "cx": nan}],
        [{"kind": "line", "x1": 0.0, "y1": 0.0, "x2": inf, "y2": 0.0}],
        [{"kind": "line", "x1": 0.0, "y1": nan, "x2": 0.01, "y2": 0.0}],
        [{"kind": "slot", "length": inf, "width": 0.02}],
        [{"kind": "slot", "length": 0.05, "width": 0.02, "cy": nan}],
        [{"kind": "rounded_rect", "width": 0.04, "height": 0.03, "radius": inf}],
        [{"kind": "rounded_rect", "width": 0.04, "height": 0.03, "radius": 0.005,
          "cx": nan}],
        [{"kind": "spline", "points": [0.0, 0.0, 0.01, inf]}],
        [{"kind": "arc", "cx": 0.0, "cy": 0.0, "x1": 0.01, "y1": 0.0,
          "x2": 0.0, "y2": nan, "dir": 1}],
    ]
    for profile in cases:
        g = {"schema_version": "0.7.4-draft", "units": "meters", "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
             "profile": profile},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss",
             "depth": 0.01},
        ]}
        port = FakePort()
        r = compile_and_run(port, g)
        assert r.status == "FAILED" and r.error["code"] == "VALIDATION_FAILED", (
            profile, r.to_dict())
        assert port.calls == [], profile


def test_non_finite_extrude_depth_rejected():
    # Node-level numbers are guarded by the same helpers (extrude depth is > 0).
    for bad in (float("nan"), float("inf")):
        g = {"schema_version": "0.7.4-draft", "units": "meters", "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
             "profile": [{"kind": "rectangle", "width": 0.04, "height": 0.03}]},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss",
             "depth": bad},
        ]}
        port = FakePort()
        r = compile_and_run(port, g)
        assert r.status == "FAILED" and r.error["code"] == "VALIDATION_FAILED", r.to_dict()
        assert port.calls == []


def test_thin_contour_collapsed_by_weld_rejected():
    # A closed 4-line contour 0.08 mm tall: every endpoint is within the 0.1 mm weld
    # tolerance, so the weld flattens it to a repeated zero-length segment. Pre-fix the
    # endpoints then all "paired" and the collapsed profile was ACCEPTED; now it is
    # rejected at plan time with zero execution calls.
    thin = [
        {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.01, "y2": 0.0},
        {"kind": "line", "x1": 0.01, "y1": 0.0, "x2": 0.01, "y2": 0.00008},
        {"kind": "line", "x1": 0.01, "y1": 0.00008, "x2": 0.0, "y2": 0.00008},
        {"kind": "line", "x1": 0.0, "y1": 0.00008, "x2": 0.0, "y2": 0.0},
    ]
    g = {"schema_version": "0.7.4-draft", "units": "meters", "nodes": [
        {"id": "s1", "type": "sketch", "ref": {"datum": "front"}, "profile": thin},
        {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss",
         "depth": 0.01},
    ]}
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "FAILED" and r.error["code"] == "VALIDATION_FAILED", r.to_dict()
    assert port.calls == []
    assert "zero-length segment" in r.error["message"]


def test_spike_collapsed_by_weld_rejected():
    # A closed square plus a 0.05 mm spike off a corner: the spike's far endpoint welds
    # onto the corner, emitting a zero-length entity while the sketch still looks closed.
    spike = [
        {"kind": "line", "x1": -0.01, "y1": -0.01, "x2": 0.01, "y2": -0.01},
        {"kind": "line", "x1": 0.01, "y1": -0.01, "x2": 0.01, "y2": 0.01},
        {"kind": "line", "x1": 0.01, "y1": 0.01, "x2": -0.01, "y2": 0.01},
        {"kind": "line", "x1": -0.01, "y1": 0.01, "x2": -0.01, "y2": -0.01},
        {"kind": "line", "x1": -0.01, "y1": -0.01, "x2": -0.00995, "y2": -0.00995},
    ]
    g = {"schema_version": "0.7.4-draft", "units": "meters", "nodes": [
        {"id": "s1", "type": "sketch", "ref": {"datum": "front"}, "profile": spike},
        {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss",
         "depth": 0.01},
    ]}
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "FAILED" and r.error["code"] == "VALIDATION_FAILED", r.to_dict()
    assert port.calls == []
    assert "zero-length segment" in r.error["message"]


def test_thin_feature_above_weld_tolerance_still_builds():
    # Guard against over-rejection: a 0.5 mm wall is 5x the weld tolerance, so nothing
    # collapses and the build proceeds normally.
    wall = [
        {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.01, "y2": 0.0},
        {"kind": "line", "x1": 0.01, "y1": 0.0, "x2": 0.01, "y2": 0.0005},
        {"kind": "line", "x1": 0.01, "y1": 0.0005, "x2": 0.0, "y2": 0.0005},
        {"kind": "line", "x1": 0.0, "y1": 0.0005, "x2": 0.0, "y2": 0.0},
    ]
    g = {"schema_version": "0.7.4-draft", "units": "meters", "nodes": [
        {"id": "s1", "type": "sketch", "ref": {"datum": "front"}, "profile": wall},
        {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss",
         "depth": 0.01},
    ]}
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()


# ---------------------------------------------------------------------------
# slot / rounded_rect convenience primitives (v0.7.4 — compiler-side expansion)
# ---------------------------------------------------------------------------


def test_slot_expands_to_exact_four_entity_chain():
    # ONE slot node -> 4 exact line/arc entities (overall 50 x 20, centred): traversal
    # left cap -> top -> right cap -> bottom, endpoints computed exact so the contour
    # closes with NO welding and NO plan-time closure rejection.
    g = {
        "schema_version": "0.7.4-draft", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "top"},
             "profile": [{"kind": "slot", "length": 0.05, "width": 0.02}]},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.01},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    assert _tools(port) == ["create_sketch",
                            "add_sketch_entity", "add_sketch_entity",
                            "add_sketch_entity", "add_sketch_entity",
                            "extrude_feature"]
    a, top, b, bot = (port.calls[i][1] for i in range(1, 5))
    assert a == {"entity_type": "arc_center", "cx": -0.015, "cy": 0.0,
                 "x1": -0.015, "y1": -0.01, "x2": -0.015, "y2": 0.01, "direction": -1}
    assert top == {"entity_type": "line", "x1": -0.015, "y1": 0.01, "x2": 0.015, "y2": 0.01}
    assert b == {"entity_type": "arc_center", "cx": 0.015, "cy": 0.0,
                 "x1": 0.015, "y1": 0.01, "x2": 0.015, "y2": -0.01, "direction": -1}
    assert bot == {"entity_type": "line", "x1": 0.015, "y1": -0.01, "x2": -0.015, "y2": -0.01}
    # Both caps must bulge OUTWARD: sampled with +1=CCW / -1=CW CreateArc semantics, the
    # left cap reaches cx - length/2 and the right cap reaches cx + length/2 (the pre-fix
    # right cap swept the 180 deg complement through -X and stopped at cx + half - r).
    assert _arc_x_extent(a) == _approx((-0.025, -0.015))
    assert _arc_x_extent(b) == _approx((0.015, 0.025))
    assert "welded" not in r.node_log[0]["ops"][0]["note"]


def test_rounded_rect_expands_to_exact_eight_entity_chain():
    # The 90x90-flange-with-R10-corners class: 4 edges + 4 CCW corner arcs, all endpoints
    # exact (40 x 30, r 5, centred).
    g = {
        "schema_version": "0.7.4-draft", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "top"},
             "profile": [{"kind": "rounded_rect", "width": 0.04, "height": 0.03,
                          "radius": 0.005}]},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.01},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    entities = [p for (t, p) in port.calls if t == "add_sketch_entity"]
    assert len(entities) == 8
    assert entities[0] == {"entity_type": "line", "x1": -0.015, "y1": -0.015,
                           "x2": 0.015, "y2": -0.015}
    assert entities[1] == {"entity_type": "arc_center", "cx": 0.015, "cy": -0.01,
                           "x1": 0.015, "y1": -0.015, "x2": 0.02, "y2": -0.01, "direction": 1}
    assert entities[3] == {"entity_type": "arc_center", "cx": 0.015, "cy": 0.01,
                           "x1": 0.02, "y1": 0.01, "x2": 0.015, "y2": 0.015, "direction": 1}
    assert entities[7] == {"entity_type": "arc_center", "cx": -0.015, "cy": -0.01,
                           "x1": -0.02, "y1": -0.01, "x2": -0.015, "y2": -0.015, "direction": 1}
    # Every corner arc must bulge OUTWARD (sampled with +1=CCW / -1=CW CreateArc semantics):
    # each arc's extreme along its outward axis reaches the rounded rect's outer bounding box
    # (an inverted sweep would stop at the inner rounded corner instead).
    arcs = [e for e in entities if e["entity_type"] == "arc_center"]
    assert len(arcs) == 4
    for arc in arcs:
        pts = _arc_points(arc)
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        # the arc centre sits at an INNER corner of the bbox (cx = +/-0.015, cy = +/-0.01)
        if arc["cx"] > 0:
            assert abs(max(xs) - 0.02) <= 1e-9
        else:
            assert abs(min(xs) + 0.02) <= 1e-9
        if arc["cy"] > 0:
            assert abs(max(ys) - 0.015) <= 1e-9
        else:
            assert abs(min(ys) + 0.015) <= 1e-9
    # every entity endpoint is shared with a neighbour exactly — no weld needed
    assert "welded" not in r.node_log[0]["ops"][0]["note"]


def test_slot_and_rounded_rect_validation_rejections():
    # slot length <= width; rounded_rect radius at/over min/2; non-numeric cx — all
    # rejected at plan time with zero execution calls.
    bads = [
        [{"id": "s1", "type": "sketch", "ref": {"datum": "top"},
          "profile": [{"kind": "slot", "length": 0.02, "width": 0.02}]},
         {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.01}],
        [{"id": "s1", "type": "sketch", "ref": {"datum": "top"},
          "profile": [{"kind": "slot", "length": 0.01, "width": 0.02}]},
         {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.01}],
        [{"id": "s1", "type": "sketch", "ref": {"datum": "top"},
          "profile": [{"kind": "rounded_rect", "width": 0.04, "height": 0.03,
                       "radius": 0.015}]},
         {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.01}],
        [{"id": "s1", "type": "sketch", "ref": {"datum": "top"},
          "profile": [{"kind": "rounded_rect", "width": 0.04, "height": 0.03,
                       "radius": 0.02}]},
         {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.01}],
        [{"id": "s1", "type": "sketch", "ref": {"datum": "top"},
          "profile": [{"kind": "slot", "length": 0.05, "width": 0.02, "cx": "left"}]},
         {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.01}],
    ]
    for nodes in bads:
        port = FakePort()
        r = compile_and_run(port, {"schema_version": "0.7.4-draft", "units": "meters",
                                   "nodes": nodes})
        assert r.status == "FAILED" and r.error["code"] == "VALIDATION_FAILED", r.to_dict()
        assert port.calls == []


def test_extrude_up_to_surface_resolves_face_anchor():
    # Anchor on the step-ring plane (y=0.01) -> face 0; the pedestal top (y=0.02) must NOT match.
    g = {
        "schema_version": "0.5.0-draft", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "top", "offset": 0.02},
             "profile": [{"kind": "circle", "diameter": 0.008}]},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "cut",
             "end": "up_to_surface",
             "up_to": {"face": {"near": [0.012, 0.01, 0.003], "hint": "step ring"}}},
        ],
    }
    port = FakePort(faces=_STEP_FACES)
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    # Face preference kicks in here too: the pedestal top (i=6, y=0.02) IS on the sketch plane,
    # so the sketch lands ON the face — no scaffolding plane at all.
    assert _tools(port) == ["analyze_model", "create_sketch", "add_sketch_entity",
                            "analyze_model", "extrude_feature"]
    assert port.calls[1][1] == {"on_face": True, "face_index": 6}
    assert port.calls[4][1] == {"feature_type": "cut", "up_to_face_index": 0, "reverse": False}


def test_face_anchor_unresolved():
    g = {
        "schema_version": "0.5.0-draft", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "top"},
             "profile": [{"kind": "circle", "diameter": 0.008}]},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "cut",
             "end": "up_to_surface", "up_to": {"face": {"near": [0.0, 0.5, 0.0]}}},
        ],
    }
    port = FakePort(faces=_STEP_FACES)
    r = compile_and_run(port, g)
    assert r.status == "FAILED" and r.error["code"] == "REFERENCE_UNRESOLVED"
    assert r.error["step"] == "resolve_face_by_anchor"


def test_fillet_edge_anchors_resolve_to_indices():
    g = {
        "schema_version": "0.5.0-draft", "units": "meters",
        "nodes": [
            {"id": "b1", "type": "box", "width": 0.05, "depth": 0.05, "height": 0.05},
            {"id": "f1", "type": "fillet", "radius": 0.00035,
             "edges": [{"near": [0.01, 0.005, 0.0], "hint": "right vertical"},
                       {"near": [0.005, 0.0, 0.0]}]},
        ],
    }
    port = FakePort(edges=_EDGES)
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    fillet_call = port.calls[-1]
    assert fillet_call[0] == "add_edge_feature"
    assert fillet_call[1] == {"feature_type": "fillet", "radius_or_distance": 0.00035,
                              "edge_indices": "[0,3]"}  # sorted, JSON-string per the tool contract


def _skipped(r):
    """The edge failure of a run whose fillet/chamfer node was skipped (2026-11-09): the part is
    kept and the resolver's code and message ride on the EDGE_FEATURE_SKIPPED warning."""
    assert r.status == "COMPLETED", r.to_dict()
    w = next(w for w in r.warnings if w["code"] == "EDGE_FEATURE_SKIPPED")
    return {"code": w["error_code"], "message": w["detail"]}


def test_fillet_anchor_ambiguous_and_unresolved_and_duplicate():
    # Two mids within the tolerance ball of one anchor -> AMBIGUOUS.
    tight = json.dumps({"edge_count": 2, "edges": [
        {"i": 0, "start": [0, 0, 0], "end": [0, 0, 0], "mid": [0.0, 0.0, 0.0]},
        {"i": 1, "start": [0, 0, 0], "end": [0, 0, 0], "mid": [0.00005, 0.0, 0.0]},
    ]})
    g = {"schema_version": "0.5.0-draft", "units": "meters",
         "nodes": [{"id": "b1", "type": "box", "width": 0.05, "depth": 0.05, "height": 0.05},
                   {"id": "f1", "type": "fillet", "radius": 0.001,
                    "edges": [{"near": [0.0, 0.0, 0.0]}]}]}
    r = compile_and_run(FakePort(edges=tight), g)
    assert _skipped(r)["code"] == "REFERENCE_AMBIGUOUS"
    # No mid within the ball -> UNRESOLVED (with the nearest distance reported).
    g["nodes"][1]["edges"] = [{"near": [0.5, 0.5, 0.5]}]
    r = compile_and_run(FakePort(edges=_EDGES), g)
    assert _skipped(r)["code"] == "REFERENCE_UNRESOLVED"
    assert "nearest was" in _skipped(r)["message"]
    # Two anchors landing on the SAME edge -> duplicate = AMBIGUOUS.
    g["nodes"][1]["edges"] = [{"near": [0.005, 0.0, 0.0]}, {"near": [0.005, 0.0, 0.00005]}]
    r = compile_and_run(FakePort(edges=_EDGES), g)
    assert _skipped(r)["code"] == "REFERENCE_AMBIGUOUS"
    assert "SAME edge" in _skipped(r)["message"]


# 2026-10-31 live failure: SolidWorks reports a full circle's "mid" at an arbitrary point of it
# (here 90 degrees round from where the model anchored), and a union splits straight edges.
_RIM_EDGES = json.dumps({"edge_count": 3, "edges": [
    {"i": 0, "start": [0.074, 0.076, 0.03], "end": [0.074, 0.076, 0.03], "mid": [0.074, 0.114, 0.03],
     "kind": "circle", "center": [0.074, 0.095, 0.03], "normal": [0, 0, 1], "radius": 0.019},
    {"i": 1, "start": [0.074, 0.076, -0.03], "end": [0.074, 0.076, -0.03], "mid": [0.074, 0.114, -0.03],
     "kind": "circle", "center": [0.074, 0.095, -0.03], "normal": [0, 0, -1], "radius": 0.019},
    {"i": 2, "start": [0.074, 0.085, 0.03], "end": [0.074, 0.085, 0.03], "mid": [0.074, 0.105, 0.03],
     "kind": "circle", "center": [0.074, 0.095, 0.03], "normal": [0, 0, 1], "radius": 0.01},
]})
_SPLIT_EDGES = json.dumps({"edge_count": 2, "edges": [
    {"i": 0, "start": [0.0, 0.0, 0.0], "end": [0.02, 0.0, 0.0], "mid": [0.01, 0.0, 0.0]},
    {"i": 1, "start": [0.02, 0.0, 0.0], "end": [0.05, 0.0, 0.0], "mid": [0.035, 0.0, 0.0]},
]})


def _edge_graph(kind, anchors):
    node = ({"id": "c1", "type": "chamfer", "distance": 0.001, "angle": 0.7853981633974483}
            if kind == "chamfer" else {"id": "f1", "type": "fillet", "radius": 0.003})
    node["edges"] = [{"near": a} for a in anchors]
    return {"schema_version": "0.5.0-draft", "units": "meters",
            "nodes": [{"id": "b1", "type": "box", "width": 0.05, "depth": 0.05, "height": 0.05}, node]}


def test_rim_anchor_resolves_anywhere_on_the_circle():
    port = FakePort(edges=_RIM_EDGES)
    r = compile_and_run(port, _edge_graph("chamfer", [[0.093, 0.095, 0.03], [0.093, 0.095, -0.03]]))
    assert r.status == "COMPLETED", r.to_dict()
    assert port.calls[-1][1]["edge_indices"] == "[0,1]"


def test_rim_anchor_still_tells_the_bore_from_the_outer_rim():
    # The bore mouth (r=10) is concentric with the rim (r=19); a point on the rim is 9 mm off it.
    port = FakePort(edges=_RIM_EDGES)
    r = compile_and_run(port, _edge_graph("chamfer", [[0.084, 0.095, 0.03]]))
    assert r.status == "COMPLETED", r.to_dict()
    assert port.calls[-1][1]["edge_indices"] == "[2]"


def test_split_straight_edge_resolves_from_any_interior_point():
    port = FakePort(edges=_SPLIT_EDGES)
    r = compile_and_run(port, _edge_graph("fillet", [[0.03, 0.0, 0.0], [0.004, 0.0, 0.0]]))
    assert r.status == "COMPLETED", r.to_dict()
    assert port.calls[-1][1]["edge_indices"] == "[0,1]"


def test_anchor_on_a_shared_vertex_is_ambiguous_and_off_edge_is_unresolved():
    r = compile_and_run(FakePort(edges=_SPLIT_EDGES), _edge_graph("fillet", [[0.02, 0.0, 0.0]]))
    assert _skipped(r)["code"] == "REFERENCE_AMBIGUOUS"
    assert "shared vertex" in _skipped(r)["message"]
    r = compile_and_run(FakePort(edges=_SPLIT_EDGES), _edge_graph("fillet", [[0.03, 0.002, 0.0]]))
    assert _skipped(r)["code"] == "REFERENCE_UNRESOLVED"
    assert "nearest was 0.002000" in _skipped(r)["message"]


def _suggested(message, edge):
    match = re.search(r"#%d [^;]*?use near \[([^\]]+)\]" % edge, message)
    assert match, message
    return [float(v) for v in match.group(1).split(",")]


def test_an_unresolved_anchor_names_the_nearest_edges_with_a_usable_point():
    # 2026-11-02 脚踏座: the anchor sat 6 mm off the rim plane and the message gave only that
    # distance; three repairs guessed and the budget ran out.
    r = compile_and_run(FakePort(edges=_RIM_EDGES), _edge_graph("chamfer", [[0.093, 0.095, 0.036]]))
    assert _skipped(r)["code"] == "REFERENCE_UNRESOLVED"
    message = _skipped(r)["message"]
    assert "#0 circle R0.019 centre [0.074, 0.095, 0.03] axis [0, 0, 1]" in message
    assert message.index("#0 circle") < message.index("#2 circle") < message.index("#1 circle")
    port = FakePort(edges=_RIM_EDGES)
    r = compile_and_run(port, _edge_graph("chamfer", [_suggested(message, 0)]))
    assert r.status == "COMPLETED", r.to_dict()
    assert port.calls[-1][1]["edge_indices"] == "[0]"


def test_an_anchor_where_edges_meet_offers_a_point_inside_each():
    r = compile_and_run(FakePort(edges=_SPLIT_EDGES), _edge_graph("fillet", [[0.02, 0.0, 0.0]]))
    message = _skipped(r)["message"]
    assert _suggested(message, 0) == [0.01, 0.0, 0.0] and _suggested(message, 1) == [0.035, 0.0, 0.0]
    # A boss rim meeting a plate edge (the 脚踏座 Ø60 seat end at z=0): the circle's point is
    # taken across the circle, away from the junction, and it resolves.
    edges = json.dumps({"edge_count": 2, "edges": [
        {"i": 0, "start": [0.038, 0.0, 0.03], "end": [0.038, 0.0, 0.03], "mid": [0.038, 0.0, 0.03],
         "kind": "circle", "center": [0.038, 0.0, 0.0], "normal": [1, 0, 0], "radius": 0.03},
        {"i": 1, "start": [0.038, 0.03, 0.0], "end": [0.038, 0.03, 0.004], "mid": [0.038, 0.03, 0.002]},
    ]})
    r = compile_and_run(FakePort(edges=edges), _edge_graph("chamfer", [[0.038, 0.03, 0.0]]))
    assert _skipped(r)["code"] == "REFERENCE_AMBIGUOUS"
    assert _suggested(_skipped(r)["message"], 0) == [0.038, -0.03, 0.0]
    port = FakePort(edges=edges)
    r = compile_and_run(port, _edge_graph("chamfer", [_suggested(_skipped(r)["message"], 0)]))
    assert r.status == "COMPLETED", r.to_dict()
    assert port.calls[-1][1]["edge_indices"] == "[0]"


# An R10 rounded-rectangle corner: an OPEN arc, so the readback carries only start/end and the
# chord midpoint; the model anchors the true arc midpoint, 2.929 mm off that chord.
_CORNER_EDGES = {"edge_count": 2, "edges": [
    {"i": 0, "start": [0.0, 0.04, 0.035], "end": [0.0, 0.03, 0.045], "mid": [0.0, 0.035, 0.04]},
    {"i": 1, "start": [0.0, 0.04, -0.035], "end": [0.0, 0.04, 0.035], "mid": [0.0, 0.04, 0.0]},
]}


class ExactEdgePort(FakePort):
    """Execution layer with the opt-in `points` query: on_dist only for the corner arc."""

    def __init__(self, on_dist):
        super().__init__(edges=json.dumps(_CORNER_EDGES))
        self.on_dist = on_dist
        self.point_queries = []

    def execute(self, tool, params, state_version):
        if tool == "analyze_model" and params.get("points"):
            points = json.loads(params["points"])
            self.point_queries.append(points)
            payload = copy.deepcopy(_CORNER_EDGES)
            for edge in payload["edges"]:
                row = self.on_dist.get(edge["i"])
                if row is not None:
                    edge["on_dist"] = row[:len(points)]
            self._sv += 1
            return {"status": "COMPLETED", "stateVersion": self._sv,
                    "cadState": {"features": [json.dumps(payload)]}}
        return super().execute(tool, params, state_version)


def test_arc_anchor_resolves_through_the_exact_point_query():
    port = ExactEdgePort({0: [0.0], 1: [0.007]})
    r = compile_and_run(port, _edge_graph("fillet", [[0.0, 0.037071067812, 0.042071067812],
                                                     [0.0, 0.04, 0.01]]))
    assert r.status == "COMPLETED", r.to_dict()
    assert port.calls[-1][1]["edge_indices"] == "[0,1]"
    # Only the anchor the cheap rules could not place is sent, once.
    assert port.point_queries == [[[0.0, 0.037071067812, 0.042071067812]]]


def test_exact_point_query_keeps_ambiguity_and_old_layers_stay_unresolved():
    r = compile_and_run(ExactEdgePort({0: [0.0], 1: [0.00005]}),
                        _edge_graph("fillet", [[0.0, 0.037071067812, 0.042071067812]]))
    assert _skipped(r)["code"] == "REFERENCE_AMBIGUOUS"
    # A layer without `points` support returns no on_dist: the anchor reports the chord miss.
    r = compile_and_run(FakePort(edges=json.dumps(_CORNER_EDGES)),
                        _edge_graph("fillet", [[0.0, 0.037071067812, 0.042071067812]]))
    assert _skipped(r)["code"] == "REFERENCE_UNRESOLVED"
    assert "nearest was 0.002929" in _skipped(r)["message"]


def test_chamfer_distance_angle_lowering():
    # level-2-2 Chamfer1: distance-angle setback + angle. IR carries the angle in RADIANS (recipe
    # SI) -> the tool boundary takes DEGREES. Edge anchors resolve exactly like fillet.
    g = {
        "schema_version": "0.5.3-draft", "units": "meters",
        "nodes": [
            {"id": "b1", "type": "box", "width": 0.05, "depth": 0.05, "height": 0.05},
            {"id": "c1", "type": "chamfer", "chamfer_type": "distance_angle",
             "distance": 0.01, "angle": 0.785398,
             "edges": [{"near": [0.005, 0.0, 0.0], "hint": "front-bottom edge"}]},
        ],
    }
    port = FakePort(edges=_EDGES)
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    cham = port.calls[-1]
    assert cham[0] == "add_edge_feature"
    assert cham[1]["feature_type"] == "chamfer" and cham[1]["chamfer_type"] == "distance_angle"
    assert cham[1]["radius_or_distance"] == 0.01
    assert cham[1]["edge_indices"] == "[0]"
    assert abs(cham[1]["angle"] - 45.0) < 1e-3   # 0.785398 rad -> ~45°
    assert "distance2" not in cham[1] and "chamfer_flip" not in cham[1]  # dist-angle omits both


def test_chamfer_distance_distance_lowering_and_flip():
    # level-2-2 Chamfer2: two-distance chamfer (D1 × D2). Directional -> 'flip' emitted only when
    # set; edge anchors resolve to sorted indices like fillet.
    g = {
        "schema_version": "0.5.3-draft", "units": "meters",
        "nodes": [
            {"id": "b1", "type": "box", "width": 0.05, "depth": 0.05, "height": 0.05},
            {"id": "c1", "type": "chamfer", "chamfer_type": "distance_distance",
             "distance": 0.003, "distance2": 0.005, "flip": True,
             "edges": [{"near": [0.0, 0.005, 0.0]}, {"near": [0.01, 0.005, 0.0]}]},
        ],
    }
    port = FakePort(edges=_EDGES)
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    cham = port.calls[-1][1]
    assert cham["feature_type"] == "chamfer" and cham["chamfer_type"] == "distance_distance"
    assert cham["radius_or_distance"] == 0.003 and cham["distance2"] == 0.005
    assert cham["chamfer_flip"] is True
    assert cham["edge_indices"] == "[1,3]"       # anchors -> edges 1 and 3, sorted
    assert "angle" not in cham                    # angle is meaningless in this mode


def test_chamfer_validation_rejections():
    # bad chamfer_type; distance_distance without distance2; chamfer without edges — all rejected
    # at plan time with ZERO execution calls.
    bads = [
        {"id": "c1", "type": "chamfer", "chamfer_type": "bevel", "distance": 0.01,
         "edges": [{"near": [0, 0, 0]}]},
        {"id": "c1", "type": "chamfer", "chamfer_type": "distance_distance", "distance": 0.003,
         "edges": [{"near": [0, 0, 0]}]},
        {"id": "c1", "type": "chamfer", "distance": 0.01, "edges": []},
    ]
    for bad in bads:
        port = FakePort()
        r = compile_and_run(port, {"schema_version": "0.5.3-draft", "units": "meters", "nodes": [bad]})
        assert r.status == "FAILED" and r.error["code"] == "VALIDATION_FAILED", r.to_dict()
        assert port.calls == []


def test_loft_multi_profile_by_runtime_name():
    # level-2-2 Loft2: a boss loft over TWO earlier circle sketches on offset planes. The sketches
    # are NOT immediately followed by the loft (grammar relaxation) — the loft references them by
    # RUNTIME name, resolved from node_features (localization/numbering-proof).
    g = {
        "schema_version": "0.5.4-draft", "units": "meters",
        "nodes": [
            {"id": "b1", "type": "box", "width": 0.05, "depth": 0.05, "height": 0.045},
            {"id": "s_lo", "type": "sketch", "ref": {"datum": "front", "offset": 0.045},
             "profile": [{"kind": "circle", "diameter": 0.025}]},
            {"id": "s_hi", "type": "sketch", "ref": {"datum": "front", "offset": 0.065},
             "profile": [{"kind": "circle", "diameter": 0.01}]},
            {"id": "l1", "type": "loft", "profiles": ["s_lo", "s_hi"]},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    loft = port.calls[-1]
    assert loft[0] == "extrude_feature" and loft[1]["feature_type"] == "loft"
    names = json.loads(loft[1]["profiles"])           # JSON-array string per the tool contract
    assert len(names) == 2 and all(n.startswith("Çizim") for n in names)  # runtime names, not ids
    assert names[0] != names[1]                        # two distinct sketches, in profile order


def test_loft_validation_rejections():
    # < 2 profiles; a profile referencing a non-sketch node — both rejected at plan time, no exec.
    bads = [
        [{"id": "s1", "type": "sketch", "ref": {"datum": "front"},
          "profile": [{"kind": "circle", "diameter": 0.02}]},
         {"id": "l1", "type": "loft", "profiles": ["s1"]}],
        [{"id": "b1", "type": "box", "width": 0.05, "depth": 0.05, "height": 0.01},
         {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
          "profile": [{"kind": "circle", "diameter": 0.02}]},
         {"id": "l1", "type": "loft", "profiles": ["s1", "b1"]}],  # b1 is a box, not a sketch
    ]
    for nodes in bads:
        port = FakePort()
        r = compile_and_run(port, {"schema_version": "0.5.4-draft", "units": "meters", "nodes": nodes})
        assert r.status == "FAILED" and r.error["code"] == "VALIDATION_FAILED", r.to_dict()
        assert port.calls == []


def test_loft_with_guides_and_tangency():
    # Open arc guide sketches pass closure validation (guides are open by design), their runtime
    # names lower into guide_curves, and tangency/guide_influence parameters flow verbatim.
    g = {
        "schema_version": "0.8.0-draft", "units": "meters",
        "nodes": [
            {"id": "p_base", "type": "sketch", "ref": {"datum": "top", "offset": 0.008},
             "profile": [{"kind": "ellipse", "cx": -0.0025, "cy": 0.0,
                          "x1": 0.02, "y1": 0.0, "x2": -0.0025, "y2": 0.0075}]},
            {"id": "p_hub", "type": "sketch", "ref": {"datum": "right", "offset": -0.045},
             "profile": [{"kind": "ellipse", "cx": 0.0, "cy": 0.048,
                          "x1": 0.0, "y1": 0.058, "x2": 0.0075, "y2": 0.048}]},
            {"id": "g_outer", "type": "sketch", "ref": {"datum": "front"},
             "profile": [{"kind": "arc", "cx": -0.045, "cy": -0.012,
                          "x1": 0.02, "y1": 0.008, "x2": -0.045, "y2": 0.058, "dir": 1}]},
            {"id": "g_inner", "type": "sketch", "ref": {"datum": "front"},
             "profile": [{"kind": "arc", "cx": -0.0575, "cy": 0.008,
                          "x1": -0.025, "y1": 0.008, "x2": -0.045, "y2": 0.038, "dir": 1}]},
            {"id": "arm", "type": "loft",
             "profiles": ["p_base", "p_hub"],
             "guides": ["g_outer", "g_inner"],
             "start_tangency": "normal_to_profile",
             "end_tangency": "normal_to_profile",
             "start_tangent_length": 1.2,
             "end_tangent_length": 0.8,
             "guide_influence": "global"},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    loft_tool, loft_params = port.calls[-1]
    assert loft_tool == "extrude_feature" and loft_params["feature_type"] == "loft"
    prof_names = json.loads(loft_params["profiles"])
    guide_names = json.loads(loft_params["guide_curves"])
    assert len(prof_names) == 2 and len(guide_names) == 2
    assert set(prof_names).isdisjoint(set(guide_names))
    assert loft_params["start_tangency"] == "normal_to_profile"
    assert loft_params["end_tangency"] == "normal_to_profile"
    assert loft_params["start_tangent_length"] == 1.2
    assert loft_params["end_tangent_length"] == 0.8
    assert loft_params["guide_influence"] == "global"


def test_loft_guides_and_tangency_validation_rejections():
    base_sketches = [
        {"id": "s1", "type": "sketch", "ref": {"datum": "top"},
         "profile": [{"kind": "circle", "diameter": 0.02}]},
        {"id": "s2", "type": "sketch", "ref": {"datum": "top", "offset": 0.03},
         "profile": [{"kind": "circle", "diameter": 0.01}]},
        {"id": "g1", "type": "sketch", "ref": {"datum": "front"},
         "profile": [{"kind": "line", "x1": 0.01, "y1": 0.0, "x2": 0.005, "y2": 0.03}]},
    ]
    bads = [
        # guide referencing non-existent / future sketch
        base_sketches + [{"id": "l1", "type": "loft", "profiles": ["s1", "s2"], "guides": ["missing"]}],
        # guide reusing a profile sketch
        base_sketches + [{"id": "l1", "type": "loft", "profiles": ["s1", "s2"], "guides": ["s1"]}],
        # duplicate guide
        base_sketches + [{"id": "l1", "type": "loft", "profiles": ["s1", "s2"], "guides": ["g1", "g1"]}],
        # invalid tangency enum
        base_sketches + [{"id": "l1", "type": "loft", "profiles": ["s1", "s2"], "start_tangency": "curvature"}],
        # out-of-range tangent length
        base_sketches + [{"id": "l1", "type": "loft", "profiles": ["s1", "s2"], "start_tangent_length": 0.0}],
        base_sketches + [{"id": "l1", "type": "loft", "profiles": ["s1", "s2"], "end_tangent_length": 15.0}],
        # invalid guide_influence
        base_sketches + [{"id": "l1", "type": "loft", "profiles": ["s1", "s2"], "guide_influence": "local"}],
    ]
    for nodes in bads:
        port = FakePort()
        r = compile_and_run(port, {"schema_version": "0.8.0-draft", "units": "meters", "nodes": nodes})
        assert r.status == "FAILED" and r.error["code"] == "VALIDATION_FAILED", r.to_dict()
        assert port.calls == []


def test_revolve_lowering_axis_and_angle():
    # The 1-2 flange idiom: half-section profile + construction centerline as the axis;
    # IR angle in RADIANS (recipe SI) -> tool boundary DEGREES.
    g = {
        "schema_version": "0.5.1-draft", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "front"}, "profile": [
                {"kind": "line", "x1": 0.0, "y1": 0.0254, "x2": -0.0389, "y2": 0.0254},
                {"kind": "line", "x1": -0.0389, "y1": 0.0254, "x2": -0.0389, "y2": 0.0},
                {"kind": "line", "x1": -0.0389, "y1": 0.0, "x2": 0.0, "y2": 0.0},
                {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.0, "y2": 0.0254},
                {"kind": "line", "x1": 0.0, "y1": 0.0254, "x2": 0.0, "y2": 0.0, "construction": True},
            ]},
            {"id": "r1", "type": "revolve", "sketch": "s1", "axis": {"x1": 0.0, "y1": 0.0254, "x2": 0.0, "y2": 0.0},
             "angle": 6.283185},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    rev = port.calls[-1]
    assert rev[0] == "extrude_feature"
    assert rev[1]["feature_type"] == "revolve"
    assert abs(rev[1]["angle"] - 359.999971) < 1e-3  # 6.283185 rad; execution snaps to exact 360
    assert (rev[1]["axis_x1"], rev[1]["axis_y1"], rev[1]["axis_x2"], rev[1]["axis_y2"]) == (0.0, 0.0254, 0.0, 0.0)


def test_circular_pattern_axis_and_seed_name_substitution():
    # Pattern seeds on the CUT node's runtime feature name; the axis feature's runtime name flows
    # from the immediately preceding add_reference_geometry response. Both localized in FakePort.
    g = {
        "schema_version": "0.5.1-draft", "units": "meters",
        "nodes": [
            {"id": "b1", "type": "box", "width": 0.05, "depth": 0.05, "height": 0.01},
            {"id": "s2", "type": "sketch", "ref": {"datum": "top", "offset": 0.01},
             "profile": [{"kind": "circle", "diameter": 0.008, "cx": 0.015, "cy": 0.0}]},
            {"id": "e2", "type": "extrude", "sketch": "s2", "operation": "cut", "end": "through_all"},
            {"id": "p1", "type": "circular_pattern", "feature": "e2",
             "axis": {"datums": ["front", "right"]}, "count": 4, "angle_deg": 360.0, "equal_spacing": True},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    axis_call = port.calls[-2]
    assert axis_call[0] == "add_reference_geometry"
    assert axis_call[1] == {"type": "axis", "entity1_name": "Front Plane", "entity1_type": "PLANE",
                            "entity2_name": "Right Plane", "entity2_type": "PLANE"}
    pat = port.calls[-1]
    assert pat[0] == "create_pattern"
    assert pat[1]["pattern_type"] == "circular"
    assert pat[1]["axis_name"] == "Düzlem1"            # runtime name from the axis op's response
    assert pat[1]["feature_name"].startswith("Ekstrüzyon")  # the CUT node's recorded runtime name
    assert pat[1]["count"] == 4 and pat[1]["angle"] == 360.0 and pat[1]["equal_spacing"] is True


def test_sketch_frame_transform_mirror():
    # The 2-1 Sketch5 failure class: the ORIGINAL sketch sat on the part's BOTTOM face
    # (normal -Y, frame x=[1,0,0], y=[0,0,1]); the rebuild's support measures a MIRRORED frame
    # (y=[0,0,-1]). The compiler must remap coordinates (v -> -v) and flip arc sweep senses.
    declared = {"origin": [0.0, -0.007, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 0.0, 1.0]}
    measured = {"origin": [0.0, -0.007, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 0.0, -1.0]}
    g = {
        "schema_version": "0.5.2-draft", "units": "meters",
        "nodes": [
            {"id": "b1", "type": "box", "width": 0.05, "depth": 0.05, "height": 0.007},
            {"id": "s1", "type": "sketch", "ref": {"datum": "top", "offset": -0.007},
             "frame": declared,
             "profile": [
                 {"kind": "line", "x1": -0.016, "y1": 0.003, "x2": 0.016, "y2": 0.003},
                 {"kind": "arc", "cx": 0.0, "cy": 0.003, "x1": -0.016, "y1": 0.003,
                  "x2": 0.016, "y2": 0.003, "dir": 1},
             ]},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "cut", "depth": 0.003},
        ],
    }
    port = FakePort(sketch_frame=measured)  # no face on the plane in _BOX_FACES -> plane path
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    line = next(p for (t, p) in port.calls if t == "add_sketch_entity" and p.get("entity_type") == "line")
    assert (line["x1"], line["y1"], line["x2"], line["y2"]) == (-0.016, -0.003, 0.016, -0.003)
    arc = next(p for (t, p) in port.calls if t == "add_sketch_entity" and p.get("entity_type") == "arc_center")
    assert (arc["cy"], arc["y1"], arc["y2"]) == (-0.003, -0.003, -0.003)
    assert arc["direction"] == -1  # mirror flips the sweep sense


def test_sketch_frame_identity_no_transform_and_missing_frame_error():
    ident = {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]}
    g = {
        "schema_version": "0.5.2-draft", "units": "meters",
        "nodes": [
            # Construction-only scaffolding: closure sees no chain endpoints, the frame
            # transform still maps every coordinate (identity -> untouched).
            {"id": "s1", "type": "sketch", "ref": {"datum": "front"}, "frame": ident,
             "profile": [{"kind": "line", "x1": 0.001, "y1": 0.002, "x2": 0.003, "y2": 0.004,
                          "construction": True}]},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.01},
        ],
    }
    port = FakePort(sketch_frame=ident)
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    line = next(p for (t, p) in port.calls if t == "add_sketch_entity")
    assert (line["x1"], line["y1"]) == (0.001, 0.002)  # identity -> coordinates untouched
    # Node declares a frame but the execution echoes none -> loud FRAME_UNAVAILABLE.
    port2 = FakePort(sketch_frame=None)
    r2 = compile_and_run(port2, g)
    assert r2.status == "FAILED" and r2.error["code"] == "FRAME_UNAVAILABLE"


def test_offset_sketch_prefers_existing_face():
    # A face EXISTS on the sketch plane (pedestal top y=0.02 in _STEP_FACES) -> sketch ON it,
    # no add_reference_geometry op at all.
    g = {
        "schema_version": "0.5.2-draft", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "top", "offset": 0.02},
             "profile": [{"kind": "circle", "diameter": 0.008}]},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "cut", "depth": 0.003},
        ],
    }
    port = FakePort(faces=_STEP_FACES)
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    assert _tools(port) == ["analyze_model", "create_sketch", "add_sketch_entity", "extrude_feature"]
    assert port.calls[1][1] == {"on_face": True, "face_index": 6}


def test_mid_plane_and_rib_lowering():
    # The 2-1 angle bracket idioms: a mid-plane symmetric base extrude + a single-line rib.
    g = {
        "schema_version": "0.5.2-draft", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "right"},
             "profile": [{"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.04, "y2": 0.0},
                         {"kind": "line", "x1": 0.04, "y1": 0.0, "x2": 0.0, "y2": 0.04},
                         {"kind": "line", "x1": 0.0, "y1": 0.04, "x2": 0.0, "y2": 0.0}]},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss",
             "end": "mid_plane", "depth": 0.04, "reversed": True},
            {"id": "s2", "type": "sketch", "ref": {"datum": "right"},
             "profile": [{"kind": "line", "x1": 0.03, "y1": 0.005, "x2": 0.005, "y2": 0.03}]},
            {"id": "r1", "type": "rib", "sketch": "s2", "thickness": 0.005},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    mid = port.calls[4][1]
    assert mid == {"feature_type": "boss", "depth": 0.04, "mid_plane": True, "reverse": True}
    rib = port.calls[-1]
    assert rib[0] == "create_rib" and rib[1] == {"thickness": 0.005}
    # Validation rejects: mid_plane without depth; rib not following its sketch.
    bad = {"schema_version": "0.5.2-draft", "units": "meters", "nodes": [
        g["nodes"][0], {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "end": "mid_plane"}]}
    r2 = compile_and_run(FakePort(), bad)
    assert r2.status == "FAILED" and "mid_plane" in r2.error["message"]
    bad2 = {"schema_version": "0.5.2-draft", "units": "meters", "nodes": [
        g["nodes"][2], {"id": "x", "type": "box", "width": 0.01, "depth": 0.01, "height": 0.01},
        {"id": "r1", "type": "rib", "sketch": "s2", "thickness": 0.005}]}
    r3 = compile_and_run(FakePort(), bad2)
    assert r3.status == "FAILED" and "immediately follow" in r3.error["message"]


def test_v051_validation_rejections():
    # revolve without axis; pattern seeding on a sketch node; pattern with identical datums.
    bads = [
        [{"id": "s1", "type": "sketch", "ref": {"datum": "front"},
          "profile": [{"kind": "circle", "diameter": 0.02}]},
         {"id": "r1", "type": "revolve", "sketch": "s1"}],
        [{"id": "s1", "type": "sketch", "ref": {"datum": "front"},
          "profile": [{"kind": "circle", "diameter": 0.02}]},
         {"id": "p1", "type": "circular_pattern", "feature": "s1",
          "axis": {"datums": ["front", "right"]}, "count": 4, "angle_deg": 360.0}],
        [{"id": "b1", "type": "box", "width": 0.05, "depth": 0.05, "height": 0.01},
         {"id": "p1", "type": "circular_pattern", "feature": "b1",
          "axis": {"datums": ["front", "front"]}, "count": 4, "angle_deg": 360.0}],
    ]
    for nodes in bads:
        port = FakePort()
        r = compile_and_run(port, {"schema_version": "0.5.1-draft", "units": "meters", "nodes": nodes})
        assert r.status == "FAILED" and r.error["code"] == "VALIDATION_FAILED", r.to_dict()
        assert port.calls == []


def test_extrude_reversed_flag_maps_to_reverse_param():
    g = {
        "schema_version": "0.5.0-draft", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
             "profile": [{"kind": "circle", "diameter": 0.02}]},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss",
             "depth": 0.003, "reversed": True},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    assert port.calls[-1][1] == {"feature_type": "boss", "depth": 0.003, "reverse": True, "strict_direction": True}


def test_v05_validation_rejections():
    # arc without dir; fillet without edges; up_to_surface without up_to.face.near — all
    # rejected at plan time with ZERO execution calls.
    bads = [
        {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
         "profile": [{"kind": "arc", "cx": 0, "cy": 0, "x1": 1, "y1": 0, "x2": -1, "y2": 0}]},
        {"id": "f1", "type": "fillet", "radius": 0.001, "edges": []},
        {"id": "e1", "type": "extrude", "sketch": "s0", "operation": "cut", "end": "up_to_surface"},
    ]
    for bad in bads:
        port = FakePort()
        r = compile_and_run(port, {"schema_version": "0.5.0-draft", "units": "meters", "nodes": [bad]})
        assert r.status == "FAILED" and r.error["code"] == "VALIDATION_FAILED", r.to_dict()
        assert port.calls == []


def test_extrude_must_follow_its_sketch():
    g = {
        "schema_version": "0.0.1-draft-ir-exp", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
             "profile": [{"kind": "circle", "diameter": 0.02}]},
            {"id": "b1", "type": "box", "width": 0.05, "depth": 0.05, "height": 0.05},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.02},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "FAILED" and r.error["code"] == "VALIDATION_FAILED"
    assert "immediately follow" in r.error["message"]


def test_sheet_metal_base_and_sketched_bend_lowering():
    # 4-1 idiom: base flange from the profile sketch, then a bend-line sketch + sketched_bend.
    # Angle RADIANS -> DEGREES at the boundary (C4); radius OMITTED => use_default_radius=true;
    # the fixed anchor's 3D point passes straight through as fixed_x/y/z (the point IS the side
    # selector — no index resolution). position 'centerline' (the default) is not emitted.
    g = {
        "schema_version": "0.5.5-draft", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
             "profile": [{"kind": "rectangle", "width": 0.1, "height": 0.06}]},
            {"id": "sm1", "type": "sheet_metal", "sketch": "s1",
             "thickness": 0.002, "bend_radius": 0.002, "k_factor": 0.5},
            {"id": "s2", "type": "sketch", "ref": {"datum": "front", "offset": 0.002},
             "profile": [{"kind": "line", "x1": -0.06, "y1": 0.01, "x2": 0.06, "y2": 0.01}]},
            {"id": "sb1", "type": "sketched_bend", "sketch": "s2", "angle": 1.570796,
             "flip": True,
             "fixed": {"near": [0.0, -0.02, 0.002], "hint": "the half that stays put"}},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    base = [c for c in port.calls if c[0] == "sheet_metal_feature"][0][1]
    assert base["feature_type"] == "base_flange" and base["thickness"] == 0.002
    assert base["bend_radius"] == 0.002 and base["k_factor"] == 0.5
    assert "reverse_thickness" not in base                # default direction not emitted
    bend = port.calls[-1]
    assert bend[0] == "sheet_metal_feature" and bend[1]["feature_type"] == "sketched_bend"
    assert abs(bend[1]["angle"] - 90.0) < 1e-3            # rad -> deg
    assert bend[1]["use_default_radius"] is True          # radius omitted in the node
    assert "bend_radius" not in bend[1]
    assert "bend_position" not in bend[1]                 # centerline default not emitted
    assert bend[1]["flip"] is True
    assert (bend[1]["fixed_x"], bend[1]["fixed_y"], bend[1]["fixed_z"]) == (0.0, -0.02, 0.002)


def test_sketched_bend_explicit_radius_and_position():
    g = {
        "schema_version": "0.5.5-draft", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
             "profile": [{"kind": "rectangle", "width": 0.1, "height": 0.06}]},
            {"id": "sm1", "type": "sheet_metal", "sketch": "s1", "thickness": 0.002,
             "reverse_thickness": True},
            {"id": "s2", "type": "sketch", "ref": {"datum": "front", "offset": 0.002},
             "profile": [{"kind": "line", "x1": -0.06, "y1": 0.01, "x2": 0.06, "y2": 0.01}]},
            {"id": "sb1", "type": "sketched_bend", "sketch": "s2",
             "radius": 0.01, "position": "material_inside",
             "fixed": {"near": [0.0, -0.02, 0.002]}},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    base = [c for c in port.calls if c[1].get("feature_type") == "base_flange"][0][1]
    assert "bend_radius" not in base and "k_factor" not in base   # omitted -> tool defaults
    assert base["reverse_thickness"] is True                      # explicit direction emitted
    bend = port.calls[-1][1]
    assert abs(bend["angle"] - 90.0) < 1e-3               # angle omitted -> 90° default
    assert bend["bend_radius"] == 0.01 and "use_default_radius" not in bend
    assert bend["bend_position"] == "material_inside"
    assert "flip" not in bend


def test_mirror_runtime_name_substitution():
    # 4-1's Mirror1 idiom: mirror EARLIER features (by node id) about a canonical datum. The
    # compiler substitutes each node's RUNTIME feature name (localized fake port) and the plane
    # lowers to the canonical English name (language-independent selection downstream).
    g = {
        "schema_version": "0.5.5-draft", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
             "profile": [{"kind": "rectangle", "width": 0.1, "height": 0.06}]},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss",
             "end": "blind", "depth": 0.01},
            {"id": "m1", "type": "mirror", "plane": {"datum": "right"}, "features": ["e1"]},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    mir = port.calls[-1]
    assert mir[0] == "create_pattern" and mir[1]["pattern_type"] == "mirror"
    assert mir[1]["plane"] == "Right Plane"
    names = json.loads(mir[1]["features_json"])
    assert names == ["Ekstrüzyon2"] or (len(names) == 1 and names[0].startswith("Ekstrüzyon"))


def test_sketch_face_ref_resolves_by_anchor():
    # v0.5.5: a sketch on a NON-axis-aligned support resolves its face ANCHOR to a face index
    # (plane containment — same resolver as extrude's up_to) -> create_sketch(on_face). Anchor
    # near the -X face's plane of the canned box fixture.
    g = {
        "schema_version": "0.5.5-draft", "units": "meters",
        "nodes": [
            {"id": "b1", "type": "box", "width": 0.05, "depth": 0.05, "height": 0.05},
            {"id": "s1", "type": "sketch", "ref": {"face": {"near": [-0.025, 0.01, 0.01],
                                                            "hint": "the -X side wall"}},
             "profile": [{"kind": "circle", "diameter": 0.01}]},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    cs = [c for c in port.calls if c[0] == "create_sketch"][-1][1]
    assert cs.get("on_face") is True and cs.get("face_index") == 3   # the -X face (i=3)


def test_v055_validation_rejections():
    # Structural rejects, zero execution: bad bend position; missing fixed anchor; mirror with a
    # non-canonical datum; mirror referencing a non-feature-producer (a bare sketch); a sketch ref
    # mixing face + datum; a sheet_metal not immediately following its sketch.
    sk = {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
          "profile": [{"kind": "rectangle", "width": 0.1, "height": 0.06}]}
    line_sk = {"id": "s2", "type": "sketch", "ref": {"datum": "front"},
               "profile": [{"kind": "line", "x1": 0, "y1": 0, "x2": 1, "y2": 0}]}
    bads = [
        [sk, {"id": "sm1", "type": "sheet_metal", "sketch": "s1", "thickness": 0.002},
         line_sk, {"id": "sb1", "type": "sketched_bend", "sketch": "s2", "position": "diagonal",
                   "fixed": {"near": [0, 0, 0]}}],
        [sk, {"id": "sm1", "type": "sheet_metal", "sketch": "s1", "thickness": 0.002},
         line_sk, {"id": "sb1", "type": "sketched_bend", "sketch": "s2"}],
        [sk, {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.01},
         {"id": "m1", "type": "mirror", "plane": {"datum": "diagonal"}, "features": ["e1"]}],
        [sk, {"id": "m1", "type": "mirror", "plane": {"datum": "right"}, "features": ["s1"]}],
        [{"id": "s1", "type": "sketch",
          "ref": {"face": {"near": [0, 0, 0]}, "datum": "front"},
          "profile": [{"kind": "circle", "diameter": 0.01}]}],
        [sk, line_sk, {"id": "sm1", "type": "sheet_metal", "sketch": "s1", "thickness": 0.002}],
    ]
    for nodes in bads:
        port = FakePort()
        r = compile_and_run(port, {"schema_version": "0.5.5-draft", "units": "meters", "nodes": nodes})
        assert r.status == "FAILED" and r.error["code"] == "VALIDATION_FAILED", r.to_dict()
        assert port.calls == []


_EF_EDGES = json.dumps({
    "edges": [
        {"i": 3, "start": [0, 0, 0], "end": [0, 0, 0.1], "mid": [0.0, 0.0, 0.0]},
        {"i": 170, "start": [-0.208219, 0.236714, -0.015], "end": [-0.208219, 0.236714, -0.286779],
         "mid": [-0.208219, 0.236714, -0.15089]},
    ],
})


def test_edge_flange_custom_profile_lowering_and_frame():
    # SM-3 (4-1 Edge-Flange1 class): SELF-CONTAINED node -> resolve the attach edge BY INDEX
    # (the coordinate pick misses real edges — proven live on 4-1's slanted EF2 edge), then
    # [edge_flange_sketch, entities..., edge_flange_finish]. The API-generated profile sketch's
    # frame is unpredictable — here it measures with a MIRRORED ydir vs the original's, so
    # v -> -v and arc sweeps flip. radius/position replay the reader's values verbatim
    # (IR-ADR-014); the flange feature name comes from the FINISH op (mirror-seedable).
    declared = {"origin": [0.0, 0.2, 0.0], "xdir": [0.0, 0.0, -1.0], "ydir": [-1.0, 0.0, 0.0]}
    measured = {"origin": [0.0, 0.2, 0.0], "xdir": [0.0, 0.0, -1.0], "ydir": [1.0, 0.0, 0.0]}
    g = {
        "schema_version": "0.5.6-draft", "units": "meters",
        "nodes": [
            {"id": "ef1", "type": "edge_flange",
             "edge": {"near": [-0.208219, 0.236714, -0.15089], "hint": "left wall top edge"},
             "angle": 1.570796, "radius": 0.01, "position": "bend_outside",
             "frame": declared,
             "profile": [
                 {"kind": "line", "x1": 0.041779, "y1": 0.0, "x2": 0.251779, "y2": 0.0},
                 {"kind": "arc", "cx": 0.221779, "cy": 0.08356, "x1": 0.221779, "y1": 0.11356,
                  "x2": 0.251779, "y2": 0.08356, "dir": -1},
                 {"kind": "circle", "cx": 0.086779, "cy": 0.06856, "diameter": 0.02},
             ]},
            {"id": "m1", "type": "mirror", "plane": {"datum": "right"}, "features": ["ef1"]},
        ],
    }
    port = FakePort(edges=_EF_EDGES, sketch_frame=measured)
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    assert _tools(port) == ["analyze_model", "sheet_metal_feature", "add_sketch_entity",
                            "add_sketch_entity", "add_sketch_entity", "sheet_metal_feature",
                            "create_pattern"]
    gen = port.calls[1][1]
    assert gen["feature_type"] == "edge_flange_sketch"
    assert gen["edge_index"] == 170 and "ex" not in gen
    assert abs(gen["angle"] - 90.0) < 1e-4  # radians -> tool-boundary degrees (C4)
    line = port.calls[2][1]
    assert line["entity_type"] == "line" and (line["y1"], line["y2"]) == (0.0, 0.0)
    assert (line["x1"], line["x2"]) == (0.041779, 0.251779)  # u unchanged
    arc = port.calls[3][1]
    assert arc["entity_type"] == "arc_center"
    assert (arc["cy"], arc["y1"], arc["y2"]) == (-0.08356, -0.11356, -0.08356)  # v mirrored
    assert arc["direction"] == 1  # mirror flips the recorded dir=-1
    circ = port.calls[4][1]
    assert (circ["cx"], circ["cy"]) == (0.086779, -0.06856)
    fin = port.calls[5][1]
    assert fin["feature_type"] == "edge_flange_finish"
    assert fin["edge_index"] == 170
    assert fin["bend_radius"] == 0.01 and "use_default_radius" not in fin
    assert fin["bend_position"] == "bend_outside"
    # the mirror seeds on the FINISH op's created feature name
    pat = port.calls[6][1]
    assert pat["pattern_type"] == "mirror" and "SacFeature" in pat["features_json"]


def test_edge_flange_default_radius_and_frame_required():
    ident = {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]}
    node = {"id": "ef1", "type": "edge_flange",
            "edge": {"near": [0.0, 0.0, 0.0]}, "frame": ident,
            "profile": [{"kind": "line", "x1": 0, "y1": 0, "x2": 0.1, "y2": 0}]}
    g = {"schema_version": "0.5.6-draft", "units": "meters", "nodes": [node]}
    port = FakePort(edges=_EF_EDGES, sketch_frame=ident)
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    fin = port.calls[-1][1]
    assert fin["edge_index"] == 3
    # radius omitted -> the sheet's default; position omitted -> the tool default (not sent)
    assert fin["use_default_radius"] is True and "bend_radius" not in fin
    assert "bend_position" not in fin
    # execution echoes NO frame -> loud FRAME_UNAVAILABLE (the transform is mandatory here)
    port2 = FakePort(edges=_EF_EDGES, sketch_frame=None)
    r2 = compile_and_run(port2, g)
    assert r2.status == "FAILED" and r2.error["code"] == "FRAME_UNAVAILABLE"


def test_edge_flange_validation_rejections():
    # Structural rejects, zero execution: missing frame; missing edge anchor; empty profile;
    # unknown position.
    ident = {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, 1, 0]}
    prof = [{"kind": "line", "x1": 0, "y1": 0, "x2": 0.1, "y2": 0}]
    bads = [
        [{"id": "ef1", "type": "edge_flange", "edge": {"near": [0, 0, 0]}, "profile": prof}],
        [{"id": "ef1", "type": "edge_flange", "frame": ident, "profile": prof}],
        [{"id": "ef1", "type": "edge_flange", "edge": {"near": [0, 0, 0]}, "frame": ident,
          "profile": []}],
        [{"id": "ef1", "type": "edge_flange", "edge": {"near": [0, 0, 0]}, "frame": ident,
          "profile": prof, "position": "diagonal"}],
    ]
    for nodes in bads:
        port = FakePort()
        r = compile_and_run(port, {"schema_version": "0.5.6-draft", "units": "meters", "nodes": nodes})
        assert r.status == "FAILED" and r.error["code"] == "VALIDATION_FAILED", r.to_dict()
        assert port.calls == []


# ---------------------------------------------------------------------------
# v0.6 assembly sub-vocabulary (component + mate — Phase B, ADR-047)
# ---------------------------------------------------------------------------

_IDENTITY = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0]
_SHIFTED = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.2, 0.0, 0.05, 1.0]

# Component-LOCAL face payloads (analyze_assembly(faces, component) reports part-space coords —
# proven live 2026-07-09: two instances at different transforms report identical face points).
_BODY_FACES = json.dumps({"face_count": 3, "faces": [
    {"i": 0, "planar": True, "area": 0.001, "normal": [0, 1, 0], "point": [0.0, 0.02, 0.0]},
    {"i": 1, "planar": False, "area": 0.002, "kind": "cylinder",
     "origin": [0.0, 0.0, 0.0], "axis": [0.0, 1.0, 0.0], "radius": 0.008,
     "point": [0.008, 0.01, 0.0]},
    {"i": 2, "planar": False, "area": 0.001, "kind": "cylinder",
     "origin": [0.03, 0.0, 0.0], "axis": [0.0, 1.0, 0.0], "radius": 0.008,
     "point": [0.038, 0.01, 0.0]},
]})
_SHAFT_FACES = json.dumps({"face_count": 2, "faces": [
    {"i": 0, "planar": False, "area": 0.0015, "kind": "cylinder",
     "origin": [0.0, 0.0, 0.0], "axis": [0.0, 1.0, 0.0], "radius": 0.008,
     "point": [0.008, 0.03, 0.0]},
    {"i": 1, "planar": True, "area": 0.0002, "normal": [0, 1, 0], "point": [0.0, 0.06, 0.0]},
]})
_SHAFT_EDGES = json.dumps({"edge_count": 1, "edges": [
    {"i": 0, "start": [0.008, 0.06, 0.0], "end": [0.008, 0.06, 0.0],
     "mid": [-0.008, 0.06, 0.0], "length": 0.050265},
]})


def _asm_graph(mates):
    return {
        "schema_version": "0.6.0-draft", "units": "meters",
        "nodes": [
            {"id": "c1", "type": "component",
             "source": {"path": "C:\\parts\\Body.SLDPRT", "hash": "sha256:aa"},
             "fixed": True, "transform": _IDENTITY},
            {"id": "c2", "type": "component",
             "source": {"path": "C:\\parts\\Shaft.SLDPRT", "hash": "sha256:bb"},
             "transform": _SHIFTED},
        ] + mates,
    }


def test_assembly_components_and_concentric_mate():
    # Components lower to insert_component with the FULL transform (JSON-string, ADR-022) and an
    # EXPLICIT fixed flag; the mate resolves each side's COMPONENT-LOCAL cylinder anchor to a
    # face index on the runtime-named component (index-first, KNOWN-LIMITATIONS #6).
    g = _asm_graph([
        {"id": "m1", "type": "mate", "mate_type": "concentric", "alignment": "anti_aligned",
         "sides": [
             {"component": "c1", "anchor": {"kind": "cylinder", "near": [0.0, 0.01, 0.008],
                                            "hint": "body bore"}},
             {"component": "c2", "anchor": {"kind": "cylinder", "near": [-0.008, 0.02, 0.0],
                                            "hint": "shaft OD"}},
         ]},
    ])
    port = FakePort(asm_faces={"Body-1": _BODY_FACES, "Shaft-1": _SHAFT_FACES})
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    assert _tools(port) == ["insert_component", "insert_component",
                            "analyze_assembly", "analyze_assembly", "add_mate"]
    ins1, ins2 = port.calls[0][1], port.calls[1][1]
    assert json.loads(ins1["transform_json"]) == _IDENTITY and ins1["fixed"] is True
    assert json.loads(ins2["transform_json"]) == _SHIFTED and ins2["fixed"] is False
    mate = port.calls[-1][1]
    assert mate["mate_type"] == "concentric" and mate["alignment"] == "anti_aligned"
    # c1's anchor sits on the ORIGIN-axis bore (i=1), NOT the offset bore (i=2)
    assert (mate["a_component"], mate["a_kind"], mate["a_index"]) == ("Body-1", "face", 1)
    assert (mate["b_component"], mate["b_kind"], mate["b_index"]) == ("Shaft-1", "face", 0)
    assert "value" not in mate and "flip" not in mate


def test_assembly_plane_edge_anchors_and_values():
    # plane anchor -> planar face by plane containment; circle anchor -> edge by mid ball;
    # distance passes SI meters through; angle converts IR RADIANS -> tool DEGREES (C4).
    g = _asm_graph([
        {"id": "m1", "type": "mate", "mate_type": "distance", "value": 0.012, "flip": True,
         "sides": [
             {"component": "c1", "anchor": {"kind": "plane", "near": [0.005, 0.02, 0.003]}},
             {"component": "c2", "anchor": {"kind": "plane", "near": [-0.002, 0.06, 0.001]}},
         ]},
        {"id": "m2", "type": "mate", "mate_type": "angle", "value": 1.570796,
         "sides": [
             {"component": "c1", "anchor": {"kind": "plane", "near": [0.0, 0.02, 0.0]}},
             {"component": "c2", "anchor": {"kind": "circle", "near": [-0.008, 0.06, 0.0]}},
         ]},
    ])
    port = FakePort(asm_faces={"Body-1": _BODY_FACES, "Shaft-1": _SHAFT_FACES},
                    asm_edges={"Shaft-1": _SHAFT_EDGES})
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    m1 = [p for (t, p) in port.calls if t == "add_mate"][0]
    assert m1["value"] == 0.012 and m1["flip"] is True
    assert (m1["a_kind"], m1["a_index"]) == ("face", 0)
    assert (m1["b_kind"], m1["b_index"]) == ("face", 1)
    m2 = [p for (t, p) in port.calls if t == "add_mate"][1]
    assert abs(m2["value"] - 90.0) < 1e-3            # rad -> deg at the boundary
    assert (m2["b_kind"], m2["b_index"]) == ("edge", 0)  # the circle anchor searched EDGES


def test_assembly_cylinder_anchor_ambiguous():
    # The anchor is equidistant-compatible with BOTH distinct bores' surfaces? No — make it match
    # two DISTINCT axes by putting it exactly between two same-radius cylinders' surfaces is
    # contrived; instead: a point on bore 2's surface matches ONLY bore 2 (sanity), then a
    # payload with two coaxial faces (a split bore) resolves WITHOUT ambiguity.
    split_bore = json.dumps({"face_count": 2, "faces": [
        {"i": 0, "planar": False, "kind": "cylinder", "origin": [0, 0, 0],
         "axis": [0, 1, 0], "radius": 0.008, "point": [0.008, 0.005, 0.0]},
        {"i": 1, "planar": False, "kind": "cylinder", "origin": [0, 0.02, 0],
         "axis": [0, 1, 0], "radius": 0.008, "point": [0.008, 0.03, 0.0]},
    ]})
    g = _asm_graph([
        {"id": "m1", "type": "mate", "mate_type": "concentric",
         "sides": [
             {"component": "c1", "anchor": {"kind": "cylinder", "near": [0.008, 0.005, 0.0]}},
             {"component": "c2", "anchor": {"kind": "cylinder", "near": [-0.008, 0.02, 0.0]}},
         ]},
    ])
    port = FakePort(asm_faces={"Body-1": split_bore, "Shaft-1": _SHAFT_FACES})
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()   # coaxial faces group -> nearest point wins
    mate = [p for (t, p) in port.calls if t == "add_mate"][0]
    assert mate["a_index"] == 0                   # the nearer split face


def test_assembly_validation_rejections():
    # Mixing part+assembly nodes; mate before any component; unknown component id; bad anchor
    # kind; missing transform; distance without value — all rejected, zero execution.
    comp = {"id": "c1", "type": "component",
            "source": {"path": "C:\\parts\\Body.SLDPRT"}, "transform": _IDENTITY}
    mate = {"id": "m1", "type": "mate", "mate_type": "coincident",
            "sides": [{"component": "c1", "anchor": {"kind": "plane", "near": [0, 0, 0]}},
                      {"component": "c1", "anchor": {"kind": "plane", "near": [0, 0, 1]}}]}
    bads = [
        [comp, {"id": "b1", "type": "box", "width": 0.05, "depth": 0.05, "height": 0.05}],
        [json.loads(json.dumps(mate))],
        [comp, {"id": "m1", "type": "mate", "mate_type": "coincident",
                "sides": [{"component": "cX", "anchor": {"kind": "plane", "near": [0, 0, 0]}},
                          {"component": "c1", "anchor": {"kind": "plane", "near": [0, 0, 1]}}]}],
        [comp, {"id": "m1", "type": "mate", "mate_type": "coincident",
                "sides": [{"component": "c1", "anchor": {"kind": "blob", "near": [0, 0, 0]}},
                          {"component": "c1", "anchor": {"kind": "plane", "near": [0, 0, 1]}}]}],
        [{"id": "c1", "type": "component", "source": {"path": "C:\\parts\\Body.SLDPRT"}}],
        [comp, {"id": "m1", "type": "mate", "mate_type": "distance",
                "sides": [{"component": "c1", "anchor": {"kind": "plane", "near": [0, 0, 0]}},
                          {"component": "c1", "anchor": {"kind": "plane", "near": [0, 0, 1]}}]}],
        [json.loads(json.dumps(mate)), comp],   # mate BEFORE its component (order rule)
    ]
    for nodes in bads:
        port = FakePort()
        r = compile_and_run(port, {"schema_version": "0.6.0-draft", "units": "meters", "nodes": nodes})
        assert r.status == "FAILED" and r.error["code"] == "VALIDATION_FAILED", r.to_dict()
        assert port.calls == []


def test_assembly_anchor_unresolved_and_gap_kinds():
    # A cylinder anchor off every surface -> REFERENCE_UNRESOLVED; a cone anchor -> the recorded
    # resolver gap (loud, C5).
    g1 = _asm_graph([
        {"id": "m1", "type": "mate", "mate_type": "concentric",
         "sides": [
             {"component": "c1", "anchor": {"kind": "cylinder", "near": [0.5, 0.5, 0.5]}},
             {"component": "c2", "anchor": {"kind": "cylinder", "near": [-0.008, 0.02, 0.0]}},
         ]},
    ])
    port = FakePort(asm_faces={"Body-1": _BODY_FACES, "Shaft-1": _SHAFT_FACES})
    r = compile_and_run(port, g1)
    assert r.status == "FAILED" and r.error["code"] == "REFERENCE_UNRESOLVED"
    assert r.nodes_completed == 2  # both components inserted before the mate failed
    g2 = _asm_graph([
        {"id": "m1", "type": "mate", "mate_type": "tangent",
         "sides": [
             {"component": "c1", "anchor": {"kind": "cone", "near": [0.0, 0.01, 0.0]}},
             {"component": "c2", "anchor": {"kind": "plane", "near": [0.0, 0.06, 0.0]}},
         ]},
    ])
    r2 = compile_and_run(FakePort(asm_faces={"Body-1": _BODY_FACES, "Shaft-1": _SHAFT_FACES}), g2)
    assert r2.status == "FAILED" and r2.error["code"] == "REFERENCE_UNRESOLVED"
    assert "gap" in r2.error["message"]


# ---------------------------------------------------------------------------
# v0.7 forward vocabulary (sweep / linear_pattern / ellipse+spline / material /
# edge_flange length mode — IR-ADR-017, full part-tool-surface coverage)
# ---------------------------------------------------------------------------


def test_sweep_lowering_and_path_name_substitution():
    # A swept tube: path sketch FIRST (open L-chain), profile sketch LAST (it stays active — the
    # tool consumes it), then the sweep. The path is selected BY NAME: the compiler substitutes
    # the path node's RUNTIME sketch name (localized fake port), never the IR id.
    g = {
        "schema_version": "0.7.0-draft", "units": "meters",
        "nodes": [
            {"id": "p1", "type": "sketch", "ref": {"datum": "front"},
             "profile": [{"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.05, "y2": 0.0},
                         {"kind": "line", "x1": 0.05, "y1": 0.0, "x2": 0.05, "y2": 0.04}]},
            {"id": "s1", "type": "sketch", "ref": {"datum": "right"},
             "profile": [{"kind": "circle", "diameter": 0.008}]},
            {"id": "sw1", "type": "sweep", "sketch": "s1", "path": "p1"},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    sweep = port.calls[-1]
    assert sweep[0] == "extrude_feature" and sweep[1]["feature_type"] == "sweep"
    # The PATH sketch was the FIRST create_sketch (sv=1 -> 'Çizim1'); the profile is the ACTIVE
    # sketch, so nothing else is passed.
    assert sweep[1]["path_sketch"] == "Çizim1"
    assert set(sweep[1]) == {"feature_type", "path_sketch"}


def test_sweep_validation_rejections():
    # Profile not immediately preceding; path == profile; path referencing a non-sketch node;
    # unknown path id — all rejected at plan time, zero execution.
    path = {"id": "p1", "type": "sketch", "ref": {"datum": "front"},
            "profile": [{"kind": "line", "x1": 0, "y1": 0, "x2": 0.05, "y2": 0}]}
    prof = {"id": "s1", "type": "sketch", "ref": {"datum": "right"},
            "profile": [{"kind": "circle", "diameter": 0.008}]}
    box = {"id": "b1", "type": "box", "width": 0.01, "depth": 0.01, "height": 0.01}
    bads = [
        [path, prof, box, {"id": "sw1", "type": "sweep", "sketch": "s1", "path": "p1"}],
        [path, prof, {"id": "sw1", "type": "sweep", "sketch": "s1", "path": "s1"}],
        [box, prof, {"id": "sw1", "type": "sweep", "sketch": "s1", "path": "b1"}],
        [prof, {"id": "sw1", "type": "sweep", "sketch": "s1", "path": "p9"}],
    ]
    for nodes in bads:
        port = FakePort()
        r = compile_and_run(port, {"schema_version": "0.7.0-draft", "units": "meters", "nodes": nodes})
        assert r.status == "FAILED" and r.error["code"] == "VALIDATION_FAILED", r.to_dict()
        assert port.calls == []


def test_linear_pattern_lowering_flip_and_grid():
    # A plate hole patterned 4x along X, then a GRID composed as a pattern OF the pattern (the
    # D2-less tool's composition idiom — linear_pattern is itself a FEATURE_PRODUCER). Seed
    # names substitute per node_feature; 'flip' is emitted only when set.
    g = {
        "schema_version": "0.7.0-draft", "units": "meters",
        "nodes": [
            {"id": "b1", "type": "box", "width": 0.1, "depth": 0.06, "height": 0.005},
            {"id": "s2", "type": "sketch", "ref": {"datum": "top", "offset": 0.005},
             "profile": [{"kind": "circle", "diameter": 0.006, "cx": -0.04, "cy": -0.02}]},
            {"id": "e2", "type": "extrude", "sketch": "s2", "operation": "cut", "end": "through_all"},
            {"id": "lp1", "type": "linear_pattern", "feature": "e2", "direction": "x",
             "spacing": 0.015, "count": 4},
            {"id": "lp2", "type": "linear_pattern", "feature": "lp1", "direction": "z",
             "spacing": 0.02, "count": 2, "flip": True},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    pats = [p for (t, p) in port.calls if t == "create_pattern"]
    assert len(pats) == 2
    p1, p2 = pats
    assert p1["pattern_type"] == "linear" and p1["direction"] == "X"
    assert p1["spacing"] == 0.015 and p1["count"] == 4 and "flip" not in p1
    assert p1["feature_name"].startswith("Ekstrüzyon")   # the cut's runtime name
    assert p2["direction"] == "Z" and p2["flip"] is True
    assert p2["feature_name"].startswith("DairPatern")   # the FIRST pattern's runtime name


def test_linear_pattern_validation_rejections():
    # Bad direction; non-positive spacing; count < 2; seeding on a non-feature-producer (a bare
    # sketch) — all rejected at plan time, zero execution.
    box = {"id": "b1", "type": "box", "width": 0.05, "depth": 0.05, "height": 0.01}
    sk = {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
          "profile": [{"kind": "circle", "diameter": 0.02}]}
    bads = [
        [box, {"id": "lp1", "type": "linear_pattern", "feature": "b1", "direction": "w",
               "spacing": 0.01, "count": 3}],
        [box, {"id": "lp1", "type": "linear_pattern", "feature": "b1", "direction": "x",
               "spacing": 0.0, "count": 3}],
        [box, {"id": "lp1", "type": "linear_pattern", "feature": "b1", "direction": "x",
               "spacing": 0.01, "count": 1}],
        [sk, {"id": "lp1", "type": "linear_pattern", "feature": "s1", "direction": "x",
              "spacing": 0.01, "count": 3}],
    ]
    for nodes in bads:
        port = FakePort()
        r = compile_and_run(port, {"schema_version": "0.7.0-draft", "units": "meters", "nodes": nodes})
        assert r.status == "FAILED" and r.error["code"] == "VALIDATION_FAILED", r.to_dict()
        assert port.calls == []


def test_ellipse_and_spline_profile_params():
    # Reader-shaped primitives pass through verbatim: ellipse = centre + major/minor points;
    # spline = flat through-points as a REAL array (the C# case reads a JArray — the MCP adapter
    # pre-parses its string param, and the IR door posts directly; live-caught 2026-07-16).
    g = {
        "schema_version": "0.7.0-draft", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "top"},
             "profile": [
                 {"kind": "ellipse", "cx": 0.0, "cy": 0.0, "x1": 0.02, "y1": 0.0,
                  "x2": 0.0, "y2": 0.01},
                 {"kind": "spline", "points": [-0.02, 0.0, -0.01, 0.005, 0.0, 0.0],
                  "construction": True},
             ]},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.01},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    ell = port.calls[1][1]
    assert ell == {"entity_type": "ellipse", "cx": 0.0, "cy": 0.0,
                   "x1": 0.02, "y1": 0.0, "x2": 0.0, "y2": 0.01}
    spl = port.calls[2][1]
    assert spl["entity_type"] == "spline" and spl["construction"] is True
    assert spl["points"] == [-0.02, 0.0, -0.01, 0.005, 0.0, 0.0]  # a real list, not a JSON string


def test_ellipse_spline_frame_transform_mirror():
    # A mirrored measured frame (v -> -v): the spline's flat points remap PAIRWISE through the
    # same affine (no extra flip — the points define the curve); the ellipse rides the standard
    # coordinate pairs (centre + major + minor all map).
    declared = {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 0.0, 1.0]}
    measured = {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 0.0, -1.0]}
    g = {
        "schema_version": "0.7.0-draft", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "top"}, "frame": declared,
             "profile": [
                 {"kind": "spline", "points": [0.0, 0.01, 0.01, 0.02, 0.02, 0.01],
                  "construction": True},
                 {"kind": "ellipse", "cx": 0.0, "cy": 0.005, "x1": 0.02, "y1": 0.005,
                  "x2": 0.0, "y2": 0.008},
             ]},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.01},
        ],
    }
    port = FakePort(sketch_frame=measured)
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    spl = next(p for (t, p) in port.calls if p.get("entity_type") == "spline")
    assert spl["points"] == [0.0, -0.01, 0.01, -0.02, 0.02, -0.01]
    ell = next(p for (t, p) in port.calls if p.get("entity_type") == "ellipse")
    assert (ell["cy"], ell["y1"], ell["y2"]) == (-0.005, -0.005, -0.008)


def test_material_applied_after_last_node():
    # Graph-level material -> ONE set_part_material AFTER the geometry (document state, not a
    # tree feature); logged as the synthetic node '_material'; library passes through when given.
    g = {
        "schema_version": "0.7.0-draft", "units": "meters",
        "material": {"name": "1060 Alloy"},
        "nodes": [
            {"id": "b1", "type": "box", "width": 0.05, "depth": 0.05, "height": 0.01},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    last = port.calls[-1]
    assert last[0] == "set_part_material"
    assert last[1] == {"material_name": "1060 Alloy"}     # library omitted -> tool default
    assert r.node_log[-1]["id"] == "_material" and r.node_log[-1]["status"] == "COMPLETED"
    assert r.exec_calls == 4   # sketch + rectangle + boss + material
    g2 = json.loads(json.dumps(g))
    g2["material"] = {"name": "AISI 1020", "library": "SolidWorks Materials"}
    port2 = FakePort()
    compile_and_run(port2, g2)
    assert port2.calls[-1][1] == {"material_name": "AISI 1020", "library": "SolidWorks Materials"}


def test_material_failure_and_validation():
    # A failing set_part_material is a loud, clean FAILED on the synthetic node (the geometry
    # itself completed); assembly graphs and empty names are rejected at plan time.
    # The injected failure carries EXTRUSION_FAILED and the material NAME is a valid one, which
    # proves the non-fatal rule keys on the error CODE (MATERIAL_NOT_FOUND), never on the name.
    g = {
        "schema_version": "0.7.0-draft", "units": "meters",
        "material": {"name": "1060 Alloy"},
        "nodes": [{"id": "b1", "type": "box", "width": 0.05, "depth": 0.05, "height": 0.01}],
    }
    port = FakePort(fail_on=("set_part_material", 1))
    r = compile_and_run(port, g)
    assert r.status == "FAILED" and r.error["node_id"] == "_material"
    assert r.error["code"] == "EXTRUSION_FAILED"
    assert r.warnings == []
    assert r.nodes_completed == 1
    bads = [
        {"schema_version": "0.7.0-draft", "units": "meters", "material": {"name": "1060 Alloy"},
         "nodes": [{"id": "c1", "type": "component",
                    "source": {"path": "C:\\p\\Body.SLDPRT"}, "transform": _IDENTITY}]},
        {"schema_version": "0.7.0-draft", "units": "meters", "material": {"name": ""},
         "nodes": [{"id": "b1", "type": "box", "width": 0.05, "depth": 0.05, "height": 0.01}]},
    ]
    for bad in bads:
        port = FakePort()
        r = compile_and_run(port, bad)
        assert r.status == "FAILED" and r.error["code"] == "VALIDATION_FAILED", r.to_dict()
        assert port.calls == []


def _material_graph(name, library=None):
    """Two geometry nodes plus a graph-level material: enough to show the build finished."""
    material = {"name": name} if library is None else {"name": name, "library": library}
    return {
        "schema_version": "0.7.0-draft", "units": "meters", "material": material,
        "nodes": [
            {"id": "b1", "type": "box", "ref": {"datum": "top"},
             "width": 0.05, "depth": 0.05, "height": 0.02},
            {"id": "h1", "type": "hole",
             "ref": {"node_face": {"node": "b1", "selector": "top"}, "position": "center"},
             "diameter": 0.008, "depth": "through_all"},
        ],
    }


def test_material_not_found_keeps_geometry_and_warns():
    # The drawing specifies HT200 and the library has no such name. Throwing away a finished part
    # over a document property is the wrong trade: the run COMPLETES, the material stays unset,
    # and the finding rides along as a warning instead of an error.
    port = FakePort()
    r = compile_and_run(port, _material_graph("HT200"))
    assert r.status == "COMPLETED" and r.error is None, r.to_dict()
    assert r.nodes_completed == r.nodes_total == 2
    tools = [tool for (tool, _p) in port.calls]
    assert tools[-1] == "set_part_material"              # the attempt was really made
    assert tools.count("extrude_feature") == 2           # the boss AND the cut both built
    assert r.warnings and set(r.warnings[0]) == {"code", "step", "material", "library",
                                                 "material_on_part", "library_on_part",
                                                 "message", "hint"}
    warning = r.warnings[0]
    assert warning["code"] == "MATERIAL_NOT_FOUND"
    assert warning["material"] == "HT200"
    assert warning["step"] == "set_part_material"
    # the library the call resolved to, even though the graph never named one
    assert warning["library"] == "SolidWorks Materials"
    # nothing was on the part before and nothing is on it after
    assert warning["material_on_part"] is None
    assert warning["library_on_part"] is None
    assert "is not present in library" in warning["message"]
    assert "was NOT applied" in warning["message"]
    assert "no material" in warning["message"]
    assert "apply_document_edits" in warning["hint"]
    assert r.node_log[-1]["id"] == "_material"
    assert r.node_log[-1]["status"] == "WARNING"
    assert r.node_log[-1]["warning"] == warning
    # A failed material op does not move the document: no state drift to hide.
    assert r.final_state_version == port.get_state()
    # …and it is not counted as an executed operation either (3 ops per node, material op refused).
    assert r.exec_calls == 6, r.to_dict()
    # The claude adapter's submit_feature_graph returns ONLY this line — a warning missing from
    # it is a warning nobody ever sees.
    assert "MATERIAL_NOT_FOUND" in r.summary()


def test_material_not_found_on_a_part_that_already_has_one_reports_the_real_material():
    # Review P1: the old live layer read back a NON-EMPTY property and called that success. A part
    # that already carries Gray Cast Iron keeps it, and the warning must name the material that is
    # actually on the part instead of claiming there is none.
    port = FakePort(material="Gray Cast Iron")
    r = compile_and_run(port, _material_graph("HT200"))
    assert r.status == "COMPLETED", r.to_dict()
    warning = r.warnings[0]
    assert warning["code"] == "MATERIAL_NOT_FOUND"
    assert warning["material"] == "HT200"
    assert warning["material_on_part"] == "Gray Cast Iron"
    assert warning["library_on_part"] == "SolidWorks Materials"
    assert "still carries" in warning["message"]
    assert "left with no material" not in warning["message"]
    # the pre-existing material survived untouched, and no state version moved
    assert port._material == "Gray Cast Iron"
    assert r.exec_calls == 6


def test_material_present_but_refused_is_fatal():
    # MATERIAL_NOT_APPLIED is NOT exempted: a name the library has, which the setter would not
    # apply, is a real configuration failure and the caller must roll back and hear about it.
    assert "Refused Material" in FakePort.MATERIALS      # present in the database…
    assert "Refused Material" in FakePort.UNAPPLICABLE   # …but the apply is refused
    port = FakePort()
    r = compile_and_run(port, _material_graph("Refused Material"))
    assert r.status == "FAILED", r.to_dict()
    assert r.error["code"] == "MATERIAL_NOT_APPLIED"
    assert r.error["node_id"] == "_material"
    assert r.warnings == []
    assert r.node_log[-1]["status"] == "FAILED"
    assert r.exec_calls == 6                             # the refused op is not counted


def test_material_apply_success_reports_the_applied_material():
    port = FakePort(material="Gray Cast Iron")           # a pre-existing material is replaced
    r = compile_and_run(port, _material_graph("1060 Alloy"))
    assert r.status == "COMPLETED" and r.warnings == [], r.to_dict()
    assert port._material == "1060 Alloy"
    assert r.exec_calls == 7                             # 6 geometry + the applied material op
    assert r.node_log[-1]["status"] == "COMPLETED"


def test_material_not_found_warning_names_the_library_the_graph_asked_for():
    port = FakePort()
    r = compile_and_run(port, _material_graph("HT200", library="Foundry Materials"))
    assert r.status == "COMPLETED" and r.warnings[0]["library"] == "Foundry Materials"
    # the library the author named is the library the tool is asked for — never rewritten
    assert port.calls[-1][1] == {"material_name": "HT200", "library": "Foundry Materials"}


def test_material_not_found_never_substitutes_another_material():
    # The fake library DOES contain Gray Cast Iron, the obvious "close enough" pick for HT200.
    # Substituting it would invent density and strength the drawing never stated, so the only
    # permitted outcome is: nothing applied, warning reported.
    assert "Gray Cast Iron" in FakePort.MATERIALS
    port = FakePort()
    compile_and_run(port, _material_graph("HT200"))
    assert [params.get("material_name") for (tool, params) in port.calls
            if tool == "set_part_material"] == ["HT200"]


def test_valid_material_applies_and_reports_no_warning():
    port = FakePort()
    r = compile_and_run(port, _material_graph("1060 Alloy"))
    assert r.status == "COMPLETED" and r.warnings == [], r.to_dict()
    assert port.calls[-1][0] == "set_part_material"
    assert r.node_log[-1]["id"] == "_material"
    assert r.node_log[-1]["status"] == "COMPLETED"
    assert "WARNINGS" not in r.summary()


def test_other_material_step_failure_still_fails_the_graph():
    # Anything but MATERIAL_NOT_FOUND keeps the old fatal path, so the caller still rolls back.
    port = FakePort(fail_on=("set_part_material", 1))
    r = compile_and_run(port, _material_graph("1060 Alloy"))
    assert r.status == "FAILED"
    assert r.error["code"] == "EXTRUSION_FAILED"
    assert r.error["node_id"] == "_material"
    assert r.warnings == []
    assert r.node_log[-1]["status"] == "FAILED"


def test_material_step_crash_is_still_fatal():
    # The non-fatal branch keys on one error CODE — a crash in the material step stays the loud
    # NODE_UNEXPECTED failure it was, never a warning that hides a bug.
    class ExplodingPort(FakePort):
        def execute(self, tool, params, state_version):
            if tool == "set_part_material":
                raise RuntimeError("bug in the port")
            return FakePort.execute(self, tool, params, state_version)

    r = compile_and_run(ExplodingPort(), _material_graph("1060 Alloy"))
    assert r.status == "FAILED"
    assert r.error["code"] == "NODE_UNEXPECTED"
    assert r.error["node_id"] == "_material"
    assert r.warnings == []
    assert r.node_log[-1]["status"] == "FAILED"


def test_edge_flange_length_mode_single_call():
    # MODE B (the forward mode): `length` instead of frame+profile -> ONE simple edge_flange
    # call with the anchor-resolved edge INDEX (v0.7.0 C# extension) — never the fragile
    # coordinate pick (KNOWN-LIMITATIONS #6).
    g = {
        "schema_version": "0.7.0-draft", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "top"},
             "profile": [{"kind": "rectangle", "width": 0.1, "height": 0.06}]},
            {"id": "sm1", "type": "sheet_metal", "sketch": "s1", "thickness": 0.002},
            {"id": "ef1", "type": "edge_flange",
             "edge": {"near": [-0.208219, 0.236714, -0.15089], "hint": "left top edge"},
             "angle": 1.570796, "length": 0.02},
        ],
    }
    port = FakePort(edges=_EF_EDGES)
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    assert _tools(port) == ["create_sketch", "add_sketch_entity", "sheet_metal_feature",
                            "analyze_model", "sheet_metal_feature"]
    ef = port.calls[-1][1]
    assert ef["feature_type"] == "edge_flange" and ef["edge_index"] == 170
    assert ef["flange_length"] == 0.02 and abs(ef["angle"] - 90.0) < 1e-4
    assert "ex" not in ef


def test_edge_flange_length_mode_validation():
    # length XOR frame/profile; no position/radius/flip overrides in length mode; length > 0.
    ident = {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, 1, 0]}
    prof = [{"kind": "line", "x1": 0, "y1": 0, "x2": 0.1, "y2": 0}]
    base = [{"id": "s1", "type": "sketch", "ref": {"datum": "top"},
             "profile": [{"kind": "rectangle", "width": 0.1, "height": 0.06}]},
            {"id": "sm1", "type": "sheet_metal", "sketch": "s1", "thickness": 0.002}]
    bads = [
        base + [{"id": "ef1", "type": "edge_flange", "edge": {"near": [0, 0, 0]},
                 "length": 0.02, "frame": ident, "profile": prof}],
        base + [{"id": "ef1", "type": "edge_flange", "edge": {"near": [0, 0, 0]},
                 "length": 0.02, "position": "bend_outside"}],
        base + [{"id": "ef1", "type": "edge_flange", "edge": {"near": [0, 0, 0]},
                 "length": 0.02, "radius": 0.003}],
        base + [{"id": "ef1", "type": "edge_flange", "edge": {"near": [0, 0, 0]}, "length": 0}],
    ]
    for nodes in bads:
        port = FakePort()
        r = compile_and_run(port, {"schema_version": "0.7.0-draft", "units": "meters", "nodes": nodes})
        assert r.status == "FAILED" and r.error["code"] == "VALIDATION_FAILED", r.to_dict()
        assert port.calls == []


def test_rib_reverse_thickness_dir_passthrough():
    # Single-sided rib thickening the opposite side of the sketch normal (tool-surface
    # completeness, v0.7.0) — both flags pass through only when set.
    g = {
        "schema_version": "0.7.0-draft", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "right"},
             "profile": [{"kind": "line", "x1": 0.03, "y1": 0.005, "x2": 0.005, "y2": 0.03}]},
            {"id": "r1", "type": "rib", "sketch": "s1", "thickness": 0.005,
             "two_sided": False, "reverse_thickness_dir": True},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    rib = port.calls[-1][1]
    assert rib == {"thickness": 0.005, "two_sided": False, "reverse_thickness_dir": True}


# ---------------------------------------------------------------------------
# Direct contours.py unit tests (v0.7.3/v0.7.4 hardening — P2-3)
# ---------------------------------------------------------------------------


def test_contours_weld_malformed_spline_ignored():
    # A malformed spline (odd count / < 2 points / non-number) contributes NO endpoints: it
    # must not anchor a weld and must not crash. A well-formed spline beside it still welds.
    malformed = [
        {"kind": "spline", "points": [0.0, 0.0, 0.01]},                 # odd count
        {"kind": "spline", "points": [0.0, 0.0]},                       # < 2 points
        {"kind": "spline", "points": [0.0, 0.0, 0.01, "x"]},           # non-number
        {"kind": "spline", "points": "0,0,1,1"},                       # not a list
    ]
    assert _contours.open_gaps(malformed) == []
    welded, welds = _contours.weld_profile(malformed)
    assert welds == []
    assert welded == malformed  # deep copy of untouched prims compares equal


def test_contours_lone_primitive_has_no_anchors():
    # A lone chain primitive has no partner: BOTH endpoints are reported, each with
    # nearest_* = None (the no-anchor branch).
    lone = [{"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.01, "y2": 0.0}]
    gaps = _contours.open_gaps(lone)
    assert [g["endpoint"] for g in gaps] == ["start", "end"]
    assert all(g["nearest_prim"] is None and g["nearest_gap"] is None for g in gaps)
    # its own two endpoints must not pair with EACH OTHER
    assert len(gaps) == 2


def test_contours_mixed_line_arc_spline_chain():
    # line -> arc -> spline forming a closed chain: every endpoint welds/pairs and
    # open_gaps is empty. Proves all three chain kinds share one endpoint model.
    chain = [
        {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.02, "y2": 0.0},
        {"kind": "arc", "cx": 0.01, "cy": 0.0, "x1": 0.02, "y1": 0.0,
         "x2": 0.0, "y2": 0.0, "dir": 1},
        {"kind": "spline", "points": [0.02, 0.0, 0.01, 0.005, 0.0, 0.0]},
    ]
    # the line's end (0.02, 0) and the spline's start (0.02, 0) are exact matches; the
    # arc's endpoints match the line's end and the spline's end exactly too.
    assert _contours.open_gaps(chain) == []
    _welded, welds = _contours.weld_profile(chain)
    assert welds == []  # all exact, nothing moved


def test_contours_weld_is_first_anchor_wins_and_never_mutates():
    # Two endpoints 30 um apart: the SECOND snaps onto the FIRST anchor (deterministic),
    # the input list is not mutated, and the weld is reported with its gap.
    prof = [
        {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.01, "y2": 0.0},
        {"kind": "line", "x1": 0.01, "y1": 0.00003, "x2": 0.0, "y2": 0.0},
    ]
    welded, welds = _contours.weld_profile(prof)
    assert len(welds) == 1 and welds[0]["prim"] == 1 and welds[0]["endpoint"] == "start"
    assert (welded[1]["x1"], welded[1]["y1"]) == (0.01, 0.0)
    assert prof[1]["y1"] == 0.00003  # original untouched


def test_contours_non_finite_endpoints_never_pair():
    # NaN compares False to everything, so a NaN endpoint must be reported as open even
    # when it sits on a real partner; +/-Inf likewise.
    nan, inf = float("nan"), float("inf")
    prof = [
        {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.01, "y2": 0.0},
        {"kind": "line", "x1": nan, "y1": 0.0, "x2": 0.01, "y2": 0.0},
        {"kind": "line", "x1": 0.0, "y1": inf, "x2": 0.0, "y2": 0.0},
    ]
    gaps = _contours.open_gaps(prof)
    # Exactly the two NON-FINITE endpoints are reported: prim1's start (nan) and prim2's
    # start (inf in y). The finite endpoints still pair with prim0 as usual.
    assert [(g["prim"], g["endpoint"]) for g in gaps] == [(1, "start"), (2, "start")]
    assert gaps[0]["x"] != gaps[0]["x"]          # nan x is surfaced, not silently paired
    assert gaps[1]["y"] == inf


# 脚踏座 arm, 2026-11-01: profile[2]'s end sits 0.047 mm inside its start radius. SolidWorks drew
# the arc from the start radius, the contour opened and three extrudes came back null; the same
# sketch with the centre recomputed built (probe on the live service).
_ARM_PROFILE = [
    {"kind": "line", "x1": 0.003, "y1": 0.02, "x2": 0.022, "y2": 0.02},
    {"kind": "arc", "cx": 0.022, "cy": 0.03, "x1": 0.022, "y1": 0.02, "x2": 0.03, "y2": 0.024, "dir": 1},
    {"kind": "arc", "cx": 0.00484, "cy": 0.1086, "x1": 0.03, "y1": 0.024, "x2": 0.092, "y2": 0.095,
     "dir": 1},
    {"kind": "line", "x1": 0.092, "y1": 0.095, "x2": 0.074, "y2": 0.073},
    {"kind": "arc", "cx": 0.0546, "cy": 0.0501, "x1": 0.074, "y1": 0.073, "x2": 0.025, "y2": 0.055,
     "dir": 1},
    {"kind": "line", "x1": 0.025, "y1": 0.055, "x2": 0.003, "y2": 0.055},
    {"kind": "line", "x1": 0.003, "y1": 0.055, "x2": 0.003, "y2": 0.02},
]


def _arm_graph(profile):
    return {"schema_version": "0.8.0-draft", "units": "meters", "nodes": [
        {"id": "arm", "type": "sketch", "ref": {"datum": "front"}, "profile": profile},
        {"id": "arm_boss", "type": "extrude", "sketch": "arm", "operation": "boss", "depth": 0.03,
         "end": "mid_plane"}]}


def test_true_arcs_puts_both_endpoints_on_the_circle_and_keeps_them():
    trued, moves = _contours.true_arcs(_ARM_PROFILE)
    assert [m["prim"] for m in moves] == [2, 4] and max(m["shift"] for m in moves) < 1e-4
    for before, after in zip(_ARM_PROFILE, trued):
        assert {k: after[k] for k in after if k not in ("cx", "cy")} == \
               {k: before[k] for k in before if k not in ("cx", "cy")}
        if after["kind"] == "arc":
            r1, r2 = _contours.arc_radii(after)
            assert abs(r1 - r2) < 1e-12
    assert _ARM_PROFILE[2]["cx"] == 0.00484  # the IR node is never mutated
    assert _contours.arc_radius_problems(_ARM_PROFILE) == []


def test_lowering_emits_the_recentred_arc():
    port = FakePort()
    r = compile_and_run(port, _arm_graph(_ARM_PROFILE))
    assert r.status == "COMPLETED", r.to_dict()
    arcs = [p for t, p in port.calls if t == "add_sketch_entity" and p.get("entity_type") == "arc_center"]
    for arc in arcs:
        start = math.hypot(arc["x1"] - arc["cx"], arc["y1"] - arc["cy"])
        assert abs(start - math.hypot(arc["x2"] - arc["cx"], arc["y2"] - arc["cy"])) < 1e-12
    assert (arcs[1]["x2"], arcs[1]["y2"]) == (0.092, 0.095)
    note = next(op["note"] for op in r.to_dict()["node_log"][0]["ops"] if op["tool"] == "create_sketch")
    assert "2 arc centre(s) moved" in note


def test_lowering_trues_an_arc_the_endpoint_weld_moved():
    profile = copy.deepcopy(_ARM_PROFILE)
    profile[2] = dict(profile[2], cx=0.004824317, cy=0.108591, x2=0.09206, y2=0.095)
    profile[3] = dict(profile[3], x1=0.092, y1=0.095)
    profile[2]["x1"], profile[2]["y1"] = 0.03, 0.024
    port = FakePort()
    assert compile_and_run(port, _arm_graph(profile)).status == "COMPLETED"
    arc = [p for t, p in port.calls if t == "add_sketch_entity" and p.get("entity_type") == "arc_center"][1]
    assert abs(math.hypot(arc["x1"] - arc["cx"], arc["y1"] - arc["cy"])
               - math.hypot(arc["x2"] - arc["cx"], arc["y2"] - arc["cy"])) < 1e-12


@pytest.mark.parametrize("change, phrase", [
    ({"cx": 0.00384}, "end point is not on its circle"),
    ({"cx": 0.03, "cy": 0.024}, "endpoint on its centre"),
])
def test_an_arc_off_its_circle_fails_before_any_call(change, phrase):
    profile = copy.deepcopy(_ARM_PROFILE)
    profile[2].update(change)
    port = FakePort()
    r = compile_and_run(port, _arm_graph(profile))
    assert r.status == "FAILED" and r.error["code"] == "VALIDATION_FAILED"
    assert phrase in r.error["message"] and "profile[2]" in r.error["message"]
    assert port.calls == []


def test_a_shallow_arc_is_not_trued_when_its_centre_would_move_far():
    # R100 over a 10 mm chord, end 0.09 mm inside the start radius: within the weld band, but
    # putting both ends on one circle moves the centre ~0.9 mm — a hole drawn at the original
    # centre would silently stop being concentric. Validation asks for the centre instead.
    r_end, h = 0.1 - 0.00009, 0.005
    a = (math.sqrt(0.1 ** 2 - h ** 2), -h)
    b = (math.sqrt(r_end ** 2 - h ** 2), h)
    profile = [
        {"kind": "arc", "cx": 0.0, "cy": 0.0, "x1": a[0], "y1": a[1], "x2": b[0], "y2": b[1], "dir": 1},
        {"kind": "line", "x1": b[0], "y1": b[1], "x2": 0.09, "y2": h},
        {"kind": "line", "x1": 0.09, "y1": h, "x2": 0.09, "y2": -h},
        {"kind": "line", "x1": 0.09, "y1": -h, "x2": a[0], "y2": a[1]},
    ]
    assert _contours.true_arcs(profile)[1] == []
    port = FakePort()
    r = compile_and_run(port, _arm_graph(profile))
    assert r.status == "FAILED" and r.error["code"] == "VALIDATION_FAILED"
    assert "would move the centre 0.9" in r.error["message"] and "profile[0]" in r.error["message"]
    assert port.calls == []


def test_a_failed_boss_names_the_tangent_sketch_plane_cause():
    port = FakePort(fail_on=("extrude_feature", 1))  # the box boss
    r = compile_and_run(port, EXAMPLE)
    assert r.error["code"] == "EXTRUSION_FAILED"
    assert "tangent to a cylinder" in r.error["message"]
    cut = compile_and_run(FakePort(fail_on=("extrude_feature", 2)), EXAMPLE)  # the hole's cut
    assert cut.error["code"] == "EXTRUSION_FAILED"
    assert "tangent" not in cut.error["message"]


def test_closure_message_lists_every_consumer_and_counts_suppressed_gaps():
    # P2-2: a sketch referenced by more than one consumer names them ALL (a plain dict
    # would keep only the last), and more than four open endpoints append a "+N more"
    # note so the planner can tell something was suppressed.
    open_chain = [{"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.01, "y2": 0.0}]
    g = {"schema_version": "0.7.3-draft", "units": "meters", "nodes": [
        {"id": "s1", "type": "sketch", "ref": {"datum": "front"}, "profile": open_chain},
        # s1 is consumed TWICE: as the ACTIVE sketch of the extrude (adjacency) and as a
        # loft profile (by id). The message must name BOTH consumers for s1.
        {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss",
         "depth": 0.01},
        {"id": "s2", "type": "sketch", "ref": {"datum": "top"},
         "profile": [{"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.02, "y2": 0.0}]},
        {"id": "l1", "type": "loft", "profiles": ["s1", "s2"]},
    ]}
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "FAILED" and r.error["code"] == "VALIDATION_FAILED"
    assert port.calls == []
    # s1's message names BOTH its consumers (a plain dict would keep only the last)
    s1_msg = [e for e in r.error["message"].split("; ") if "sketch 's1'" in e][0]
    assert "extrude 'e1'" in s1_msg and "loft 'l1'" in s1_msg


def test_closure_message_suppresses_gaps_beyond_four():
    # 5 disjoint open segments -> 10 unpaired endpoints; only the first 4 are spelled out
    # and the remainder is counted.
    prof = [{"kind": "line", "x1": 0.01 * i, "y1": 0.0,
             "x2": 0.01 * i + 0.005, "y2": 0.0} for i in range(5)]
    g = {"schema_version": "0.7.3-draft", "units": "meters", "nodes": [
        {"id": "s1", "type": "sketch", "ref": {"datum": "front"}, "profile": prof},
        {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss",
         "depth": 0.01},
    ]}
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "FAILED" and r.error["code"] == "VALIDATION_FAILED"
    assert port.calls == []
    assert "+6 more open endpoint(s)" in r.error["message"]


def test_huge_int_coordinates_never_overflow():
    # A JSON document can carry an integer beyond float range: json.loads yields 10**400 as an
    # int, NOT as inf. math.isfinite() raises OverflowError on such an int, so every finiteness
    # check must treat an int as always finite and route only floats through math.isfinite.
    # The graph must come back as a clean FAILED/VALIDATION_FAILED (zero execution calls) or a
    # clean COMPLETED — never an OverflowError escaping the validator or the contour walk.
    huge = 10 ** 400
    g = {"schema_version": "0.7.3-draft", "units": "meters", "nodes": [
        {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
         "profile": [{"kind": "line", "x1": 0.0, "y1": 0.0, "x2": huge, "y2": 0.0}]},
        {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.01},
    ]}
    port = FakePort()
    r = compile_and_run(port, g)                      # must not raise OverflowError
    assert r.status in ("COMPLETED", "FAILED"), r.to_dict()
    if r.status == "FAILED":
        assert r.error["code"] == "VALIDATION_FAILED"
        assert port.calls == []                       # rejected BEFORE any execution call
    # the contour helpers see the same value directly: it IS a number and it IS finite (so the
    # profile is accepted as numeric), it is just not a usable vertex — reported as an open
    # endpoint rather than crashing the walk.
    assert _contours._is_number(huge)
    assert _contours._is_finite(huge)
    prim = {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": huge, "y2": 0.0}
    assert _contours.open_gaps([prim]) != []
    assert _contours.collapsed_entities([prim]) == []


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]


# ---------------------------------------------------------------------------------------------
# SPEED task A — analyze payload memo
#
# The resolver re-read the same full faces/edges dump once per resolver call even though
# nothing had been written in between (264 of 463 analyze_model calls in the production log
# repeated a read at the SAME state_version — 2 573 s, 32% of all backend time). The memo is
# scoped to ONE compile_and_run and keyed by state_version, so a write must force a re-read.
# ---------------------------------------------------------------------------------------------
# The box's top-face sketch frame (what create_sketch MEASURES live): the top face is at +Y,
# its sketch x is model +X and its y is model -Z (reference_model.datum_frame).
_TOP_FACE_FRAME = {"origin": [0.0, 0.05, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 0.0, -1.0]}


def _two_hole_graph():
    """Two `hole` nodes: each resolves the top face, so the same faces dump is wanted twice.
    They are placed APART (D2 checks every pair on a face, so two centred holes at the same
    point would — correctly — be rejected as overlapping)."""
    return {"schema_version": "0.7.4-draft", "units": "meters", "nodes": [
        {"id": "n1", "type": "box", "ref": {"datum": "top"},
         "width": 0.05, "depth": 0.05, "height": 0.05},
        {"id": "n2", "type": "hole",
         "ref": {"node_face": {"node": "n1", "selector": "top"}, "position": "point",
                  "at": [0.010, 0.05, 0.0]},
         "diameter": 0.01, "depth": "through_all"},
        {"id": "n3", "type": "hole",
         "ref": {"node_face": {"node": "n1", "selector": "top"}, "position": "point",
                  "at": [-0.010, 0.05, 0.0]},
         "diameter": 0.008, "depth": "through_all"},
    ]}


def _count(port, tool, analysis_type=None):
    return len([
        1 for (t, p) in port.calls
        if t == tool and (analysis_type is None or p.get("analysis_type") == analysis_type)
    ])


def test_resolver_reads_the_same_payload_once_per_state_version():
    # Two resolver lookups at the SAME state_version must cost ONE backend call. This is the
    # real production shape: a node plans several references (a hole's top face, an up-to
    # face anchor, an offset sketch's support face) and each used to re-issue the full dump.
    from pycompiler import resolver as _resolver

    port = FakePort()
    _resolver.begin_run()
    try:
        first, _info = _resolver.resolve_top_face(port, 7)
        second, _info = _resolver.resolve_top_face(port, 7)
        # a DIFFERENT analysis_type at the same state_version is a different read
        _resolver.resolve_face_on_plane(port, 7, "top", 0.05)
    finally:
        _resolver.end_run()
    assert first == second
    assert _count(port, "analyze_model", "faces") == 1, port.calls


def test_resolver_invalidate_forces_a_fresh_read_after_a_write():
    # The compiler calls invalidate(new_sv) whenever an op advances the counter. A lookup at
    # the NEW state_version must hit the wire even though the OLD payload is still memoized.
    from pycompiler import resolver as _resolver

    port = FakePort()
    _resolver.begin_run()
    try:
        _resolver.resolve_top_face(port, 7)
        assert _count(port, "analyze_model", "faces") == 1, port.calls
        _resolver.invalidate(8)                      # a write advanced the document
        _resolver.resolve_top_face(port, 8)
        assert _count(port, "analyze_model", "faces") == 2, port.calls
        # ...and the read at the OLD state_version was dropped, not merely shadowed
        _resolver.resolve_top_face(port, 7)
        assert _count(port, "analyze_model", "faces") == 3, port.calls
    finally:
        _resolver.end_run()


def test_resolver_write_in_between_forces_a_fresh_read():
    # A fillet forces a faces read, then the box's extrude advances state_version, then the
    # hole forces a SECOND read: the memo must not serve the pre-write dump.
    g = {"schema_version": "0.7.4-draft", "units": "meters", "nodes": [
        {"id": "n1", "type": "box", "ref": {"datum": "top"},
         "width": 0.05, "depth": 0.05, "height": 0.05},
        {"id": "n2", "type": "hole",
         "ref": {"node_face": {"node": "n1", "selector": "top"}, "position": "center"},
         "diameter": 0.01, "depth": "through_all"},
        # a second body-producing box ADVANCES state_version between the two reads
        {"id": "n3", "type": "box", "ref": {"datum": "top"},
         "width": 0.02, "depth": 0.02, "height": 0.02},
        {"id": "n4", "type": "hole",
         "ref": {"node_face": {"node": "n3", "selector": "top"}, "position": "center"},
         "diameter": 0.005, "depth": "through_all"},
    ]}
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    assert _count(port, "analyze_model", "faces") == 2, port.calls


def test_resolver_memo_never_leaks_across_runs():
    # Same port, same state_version, TWO separate compile_and_run calls: the second run must
    # re-read, because a payload from a previous graph may describe a document that has since
    # been replaced on disk without the counter moving.
    graph = _two_hole_graph()
    port = FakePort(sketch_frame=_TOP_FACE_FRAME)
    first = compile_and_run(port, graph)
    assert first.status == "COMPLETED", first.to_dict()
    before = _count(port, "analyze_model", "faces")

    # Simulate the document being swapped behind the same counter.
    port._faces = json.dumps({"face_count": 0, "faces": []})
    second = compile_and_run(port, graph)
    assert _count(port, "analyze_model", "faces") == before + 1, port.calls
    # ...and the second run really SAW the new (empty) dump rather than the cached old one.
    assert second.status == "FAILED"
    assert second.error["code"] == "REFERENCE_UNRESOLVED"


def test_resolver_memo_key_includes_analysis_type():
    # faces and edges are different reads: one must never satisfy the other.
    g = {"schema_version": "0.7.4-draft", "units": "meters", "nodes": [
        {"id": "n1", "type": "box", "ref": {"datum": "top"},
         "width": 0.05, "depth": 0.05, "height": 0.05},
        {"id": "n2", "type": "hole",
         "ref": {"node_face": {"node": "n1", "selector": "top"}, "position": "center"},
         "diameter": 0.01, "depth": "through_all"},
        {"id": "n3", "type": "fillet", "radius": 0.001,
         "edges": [{"near": [0.025, 0.05, 0.025], "hint": "top"}]},
    ]}
    port = FakePort(edges=json.dumps({"edge_count": 1, "edges": [
        {"i": 0, "mid": [0.025, 0.05, 0.025], "kind": "line"}]}))
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    assert _count(port, "analyze_model", "faces") == 1, port.calls
    assert _count(port, "analyze_model", "edges") == 1, port.calls


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]


if __name__ == "__main__":
    failed = 0
    for t in _TESTS:
        try:
            t()
            print("ok   -", t.__name__)
        except AssertionError as ex:
            failed += 1
            print("FAIL -", t.__name__, "::", ex)
        except Exception as ex:  # noqa
            failed += 1
            print("ERR  -", t.__name__, "::", type(ex).__name__, ex)
    print("\n%d/%d passed" % (len(_TESTS) - failed, len(_TESTS)))
    sys.exit(1 if failed else 0)


# --- graph.expect: the approved plan's check values (2026-11-02) ---

def _expect_errors(expect, nodes=None):
    from pycompiler.ir_schema import validate
    graph = {"schema_version": "0.8.0-draft", "units": "meters", "expect": expect,
             "nodes": nodes or [{"id": "b1", "type": "box", "width": 0.05, "depth": 0.05, "height": 0.05}]}
    return [e for e in validate(graph) if "expect" in e]


def test_expect_accepts_the_plan_envelope_volume_and_feature_minimums():
    nodes = [{"id": "b1", "type": "box", "width": 0.05, "depth": 0.05, "height": 0.05},
             {"id": "f1", "type": "fillet", "radius": 0.003, "edges": [{"near": [0.025, 0.025, 0.0]}]}]
    assert _expect_errors({"bbox_mm": [90, 93, 157], "volume_mm3": 174630, "features": {"fillet": 1}},
                          nodes) == []


def test_expect_zero_means_none_and_is_not_an_error():
    # Bench 2026-11-08: plans with no fillet wrote {"fillet": 0, "chamfer": 0}; 8 of 10 first
    # submits were rejected for it.
    assert _expect_errors({"bbox_mm": [50, 50, 50], "features": {"fillet": 0, "chamfer": 0}}) == []


def test_expect_counts_fillet_edges_and_sketch_fillets_like_a_plan_does():
    # 2026-11-09: a plan's "four R10 fillets" was one fillet node with four edges, and was rejected.
    box = {"id": "b1", "type": "box", "width": 0.05, "depth": 0.05, "height": 0.05}
    four_edges = {"id": "f1", "type": "fillet", "radius": 0.003,
                  "edges": [{"near": [0.025, 0.025, z]} for z in (-0.02, -0.01, 0.01, 0.02)]}
    assert _expect_errors({"bbox_mm": [50, 50, 50], "features": {"fillet": 4}}, [box, four_edges]) == []
    line = lambda a, b, c, d: {"kind": "line", "x1": a, "y1": b, "x2": c, "y2": d}
    sketch = {"id": "s", "type": "sketch", "ref": {"datum": "front"}, "profile": [
        line(0, 0, .04, 0), {"kind": "fillet", "radius": .005}, line(.04, 0, .04, .04),
        {"kind": "fillet", "radius": .005}, line(.04, .04, 0, .04), line(0, .04, 0, 0)]}
    plate = {"id": "e", "type": "extrude", "sketch": "s", "operation": "boss", "depth": 0.01}
    assert _expect_errors({"bbox_mm": [40, 40, 10], "features": {"fillet": 2}}, [sketch, plate]) == []
    assert _expect_errors({"bbox_mm": [40, 40, 10], "features": {"fillet": 3}}, [sketch, plate])


@pytest.mark.parametrize("expect, fragment", [
    ({"bbox_mm": [0.09, 0.093, 0.157]}, "MILLIMETRES"),
    ({"bbox_mm": [90, 93]}, "three positive numbers"),
    ({"bbox_mm": [90, 93, 157], "volume": 1}, "expect.volume is not a plan check"),
    ({"bbox_mm": [90, 93, 157], "volume_mm3": -1}, "volume_mm3 must be a positive"),
    ({"bbox_mm": [90, 93, 157], "features": {"fillet": 1, "chamfer": 1}}, "graph makes 0 fillet"),
    ({"bbox_mm": [90, 93, 157], "features": {"sketch": 1}}, "not a feature node type"),
    ({"bbox_mm": [90, 93, 157], "features": {"box": True}}, "whole count"),
    ({"bbox_mm": [90, 93, 157], "features": {"fillet": -1}}, "whole count"),
    ({"bbox_mm": [90, 93, 157], "features": {"fillet": 1.5}}, "whole count"),
    ([90, 93, 157], "must be an object"),
])
def test_expect_rejects_what_the_check_could_not_use(expect, fragment):
    errors = _expect_errors(expect)
    assert any(fragment in e for e in errors), errors


def test_schema_version_must_be_one_the_compiler_implements():
    # Review 2026-11-12 F-07: the required version was never checked at runtime.
    from pycompiler.ir_schema import supported_schema_version, validate
    box = {"id": "n1", "type": "box", "width": .02, "depth": .02, "height": .02}
    for version in ("0.0.1-draft-ir-exp", "0.5.0-draft", "0.7.4-draft", "0.8.0-draft"):
        assert supported_schema_version(version), version
        assert validate({"schema_version": version, "units": "meters", "nodes": [box]}) == []
    for version in (None, 8, "", "0.9.0", "0.9.0-draft", "1.0.0-draft", "different"):
        assert not supported_schema_version(version), version
    errors = validate({"schema_version": "0.9.0", "units": "meters", "nodes": [box]})
    assert errors and "write '0.8.0-draft'" in errors[0]
    assert validate({"units": "meters", "nodes": [box]})


# --- helix (constant + variable pitch) & circular-profile sweep (P1) ---

def test_constant_helix_and_circular_sweep_compile_and_lower():
    g = {
        "schema_version": "0.8.0-draft",
        "units": "meters",
        "nodes": [
            {"id": "coil_circle", "type": "sketch", "ref": {"datum": "top"},
             "profile": [{"kind": "circle", "diameter": 0.016}]},
            {"id": "spring_helix", "type": "helix", "sketch": "coil_circle",
             "mode": "constant", "defined_by": "pitch_and_revolution",
             "pitch": 0.006, "revolutions": 4.0, "clockwise": False},
            {"id": "wire", "type": "sweep", "path": "spring_helix",
             "circular_profile_diameter": 0.002},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    helix_calls = [p for t, p in port.calls if t == "create_helix"]
    assert len(helix_calls) == 1
    assert helix_calls[0]["mode"] == "constant"
    assert helix_calls[0]["defined_by"] == "pitch_and_revolution"
    assert helix_calls[0]["pitch"] == 0.006
    assert helix_calls[0]["revolutions"] == 4.0
    assert helix_calls[0]["sketch_name"].startswith("Çizim")
    sweep_calls = [p for t, p in port.calls if t == "extrude_feature" and p.get("feature_type") == "sweep"]
    assert len(sweep_calls) == 1
    assert sweep_calls[0]["circular_profile_diameter"] == 0.002
    assert sweep_calls[0]["path_sketch"].startswith("Helezon")
    assert "is_cut" not in sweep_calls[0]


def test_variable_helix_inherits_base_diameter_and_supports_swept_cut():
    g = {
        "schema_version": "0.8.0-draft",
        "units": "meters",
        "nodes": [
            {"id": "base", "type": "box", "ref": {"datum": "top"},
             "width": 0.04, "depth": 0.04, "height": 0.05},
            {"id": "base_circle", "type": "sketch", "ref": {"datum": "top"},
             "profile": [{"kind": "circle", "diameter": 0.016}]},
            {"id": "var_helix", "type": "helix", "sketch": "base_circle",
             "defined_by": "pitch_and_revolution",
             "regions": [
                 {"pitch": 0.00205},
                 {"revolution": 0.75, "pitch": 0.00205},
                 {"revolution": 1.0, "pitch": 0.006},
                 {"revolution": 7.0, "pitch": 0.006},
                 {"revolution": 7.25, "pitch": 0.00205},
                 {"revolution": 8.0, "pitch": 0.00205},
             ]},
            {"id": "groove", "type": "sweep", "path": "var_helix",
             "circular_profile_diameter": 0.002, "operation": "cut"},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    helix_calls = [p for t, p in port.calls if t == "create_helix"]
    assert len(helix_calls) == 1
    assert helix_calls[0]["mode"] == "variable"
    assert len(helix_calls[0]["regions"]) == 6
    assert all(row["diameter"] == 0.016 for row in helix_calls[0]["regions"])
    sweep_calls = [p for t, p in port.calls if t == "extrude_feature" and p.get("feature_type") == "sweep"]
    assert len(sweep_calls) == 1
    assert sweep_calls[0]["is_cut"] is True
    assert sweep_calls[0]["circular_profile_diameter"] == 0.002


def test_helix_and_circular_sweep_validation_errors():
    from pycompiler.ir_schema import validate
    # Non-circle base sketch rejected
    g_rect = {"schema_version": "0.8.0-draft", "units": "meters", "nodes": [
        {"id": "s1", "type": "sketch", "ref": {"datum": "top"},
         "profile": [{"kind": "rectangle", "width": 0.02, "height": 0.02}]},
        {"id": "h1", "type": "helix", "sketch": "s1", "pitch": 0.005, "revolutions": 3},
    ]}
    assert any("single" in e or "one non-construction circle" in e for e in validate(g_rect))

    # Non-monotonic variable helix rejected
    g_nonmono = {"schema_version": "0.8.0-draft", "units": "meters", "nodes": [
        {"id": "s1", "type": "sketch", "ref": {"datum": "top"},
         "profile": [{"kind": "circle", "diameter": 0.016}]},
        {"id": "h1", "type": "helix", "sketch": "s1", "regions": [
            {"pitch": 0.002}, {"revolution": 2.0, "pitch": 0.006}, {"revolution": 1.5, "pitch": 0.006},
        ]},
    ]}
    assert any("strictly increase" in e for e in validate(g_nonmono))

    # Implied non-positive end pitch in height_and_revolution rejected
    g_bad_slope = {"schema_version": "0.8.0-draft", "units": "meters", "nodes": [
        {"id": "s1", "type": "sketch", "ref": {"datum": "top"},
         "profile": [{"kind": "circle", "diameter": 0.016}]},
        {"id": "h1", "type": "helix", "sketch": "s1", "defined_by": "height_and_revolution", "regions": [
            {"pitch": 0.010}, {"height": 0.002, "revolution": 1.0},
        ]},
    ]}
    assert any("non-positive end pitch" in e for e in validate(g_bad_slope))

    # Sweep with both sketch and circular_profile_diameter rejected
    g_both = {"schema_version": "0.8.0-draft", "units": "meters", "nodes": [
        {"id": "s1", "type": "sketch", "ref": {"datum": "top"},
         "profile": [{"kind": "circle", "diameter": 0.016}]},
        {"id": "h1", "type": "helix", "sketch": "s1", "pitch": 0.006, "revolutions": 3},
        {"id": "prof", "type": "sketch", "ref": {"datum": "front"},
         "profile": [{"kind": "circle", "diameter": 0.002}]},
        {"id": "w1", "type": "sweep", "path": "h1", "sketch": "prof", "circular_profile_diameter": 0.002},
    ]}
    assert any("mutually exclusive" in e for e in validate(g_both))

    # start_angle in degrees rejected
    g_deg = {"schema_version": "0.8.0-draft", "units": "meters", "nodes": [
        {"id": "s1", "type": "sketch", "ref": {"datum": "top"},
         "profile": [{"kind": "circle", "diameter": 0.016}]},
        {"id": "h1", "type": "helix", "sketch": "s1", "pitch": 0.006, "revolutions": 3, "start_angle": 90},
    ]}
    assert any("RADIANS" in e for e in validate(g_deg))
