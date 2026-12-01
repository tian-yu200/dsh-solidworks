import unittest

from dimension_ledger import evaluate_graph_ledger, validate_graph_ledger


def graph_with(*dimensions):
    return {
        "units": "meters",
        "nodes": [{"id": "base", "type": "box", "width": .02, "depth": .02, "height": .02}],
        "dimension_ledger": list(dimensions),
    }


def dimension(dim_id, value, check, source="explicit", view="front", nodes=None, label=None):
    return {
        "id": dim_id,
        "label": label or dim_id,
        "value": value,
        "source_kind": source,
        "view": view,
        "node_ids": ["base"] if nodes is None else nodes,
        "check": check,
    }


def check_response(features):
    import json

    return {"status": "COMPLETED", "cadState": {"features": [json.dumps(features)]}}


def geometry_response(size):
    import json

    return {"status": "COMPLETED", "cadState": {"features": [
        "bodies=1", "faces=6", "edges=12", "vertices=8",
        "bbox_size=%s" % json.dumps(size),
    ]}}


def edge_response(edges):
    return check_response({"edges": edges})


def square_edges(x):
    points = [[x, 0, 0], [x, .02, 0], [x, .02, .02], [x, 0, .02]]
    return [{"start": points[i], "end": points[(i + 1) % 4],
             "mid": [(points[i][j] + points[(i + 1) % 4][j]) / 2 for j in range(3)]}
            for i in range(4)]


class DimensionLedgerTests(unittest.TestCase):
    def test_optional_and_unknown_dimension_validate(self):
        graph = graph_with(dimension("D-unknown", None, None, source="unknown", nodes=[]))
        self.assertEqual(validate_graph_ledger(graph), [])
        self.assertEqual(evaluate_graph_ledger(graph, {}, None)[0]["code"], "LEDGER_UNMEASURED")

    def test_enforces_exact_seven_fields_and_graph_node_links(self):
        item = dimension("D-x", 20, {"kind": "bbox_extent", "axis": "x"})
        item["source_note"] = "not part of v1"
        self.assertTrue(any("fields must be exactly" in error for error in
                            validate_graph_ledger(graph_with(item))))
        item.pop("source_note")
        item["node_ids"] = ["missing"]
        self.assertTrue(any("node_ids" in error for error in validate_graph_ledger(graph_with(item))))

    def test_bbox_mismatch_is_warning(self):
        graph = graph_with(dimension("D-x", 30, {"kind": "bbox_extent", "axis": "x"}))
        verification = {"deep_checks": [geometry_response([0.02, 0.02, 0.02])]}
        warnings = evaluate_graph_ledger(graph, verification)
        self.assertEqual([w["code"] for w in warnings], ["LEDGER_MISMATCH"])
        self.assertEqual(warnings[0]["actual"], 20)

    def test_cylinder_uses_axis_line_and_diameter_from_face_readback(self):
        graph = graph_with(dimension("D-hole", 10, {
            "kind": "cylinder", "axis": [0, 0, 1], "through": [0.01, 0.01, 0],
        }))
        faces = check_response({"faces": [
            {"kind": "cylinder", "origin": [0.01, 0.01, -0.01],
             "axis": [0, 0, 1], "radius": 0.005},
        ]})
        self.assertEqual(evaluate_graph_ledger(graph, {}, faces), [])

    def test_coaxial_different_cylinders_are_unmeasured_not_guessed(self):
        graph = graph_with(dimension("D-hole", 10, {
            "kind": "cylinder", "axis": [0, 0, 1], "through": [0.01, 0.01, 0],
        }))
        faces = check_response({"faces": [
            {"kind": "cylinder", "origin": [0.01, 0.01, 0], "axis": [0, 0, 1], "radius": 0.005},
            {"kind": "cylinder", "origin": [0.01, 0.01, 0.01], "axis": [0, 0, -1], "radius": 0.008},
        ]})
        warnings = evaluate_graph_ledger(graph, {}, faces)
        self.assertEqual(warnings[0]["code"], "LEDGER_UNMEASURED")
        self.assertEqual(warnings[0]["reason"], "cylinder_candidate_count_2")

    def test_plane_distance_measures_parallel_face_offsets(self):
        graph = graph_with(dimension("D-thickness", 20, {
            "kind": "plane_distance", "normal": [1, 0, 0],
            "point_a": [0, 0, 0], "point_b": [0.02, 0, 0],
        }))
        faces = check_response({"faces": [
            {"planar": True, "normal": [1, 0, 0], "point": [0, 0.01, 0.01], "area": .0004},
            {"planar": True, "normal": [-1, 0, 0], "point": [0.02, 0.01, 0.01], "area": .0004},
        ]})
        edges = edge_response(square_edges(0) + square_edges(.02))
        self.assertEqual(evaluate_graph_ledger(graph, {}, faces, edges), [])

    def test_plane_selector_must_land_in_face_or_within_half_mm_of_boundary(self):
        graph = graph_with(dimension("D-thickness", 20, {
            "kind": "plane_distance", "normal": [1, 0, 0],
            "point_a": [0, -.0004, .01], "point_b": [.02, -.0004, .01],
        }))
        faces = check_response({"faces": [
            {"planar": True, "normal": [1, 0, 0], "point": [0, .01, .01], "area": .0004},
            {"planar": True, "normal": [-1, 0, 0], "point": [.02, .01, .01], "area": .0004},
        ]})
        edges = edge_response(square_edges(0) + square_edges(.02))
        self.assertEqual(evaluate_graph_ledger(graph, {}, faces, edges), [])

        for point_y in (-.0006, .025):
            graph["dimension_ledger"][0]["check"]["point_a"][1] = point_y
            warnings = evaluate_graph_ledger(graph, {}, faces, edges)
            self.assertEqual(warnings[0]["code"], "LEDGER_UNMEASURED")
            self.assertEqual(warnings[0]["reason"], "plane_point_not_on_face")

    def test_plane_selector_inside_a_circular_hole_is_unmeasured(self):
        graph = graph_with(dimension("D-thickness", 20, {
            "kind": "plane_distance", "normal": [1, 0, 0],
            "point_a": [0, .01, .01], "point_b": [.02, .01, .01],
        }))
        faces = check_response({"faces": [
            {"planar": True, "normal": [1, 0, 0], "point": [0, .005, .005],
             "area": .0004 - 3.141592653589793 * .004 ** 2},
            {"planar": True, "normal": [-1, 0, 0], "point": [.02, .005, .005],
             "area": .0004 - 3.141592653589793 * .004 ** 2},
        ]})
        edges = square_edges(0) + square_edges(.02) + [
            {"kind": "circle", "center": [0, .01, .01], "normal": [1, 0, 0], "radius": .004},
            {"kind": "circle", "center": [.02, .01, .01], "normal": [-1, 0, 0], "radius": .004},
        ]

        warnings = evaluate_graph_ledger(graph, {}, faces, edge_response(edges))

        self.assertEqual(warnings[0]["code"], "LEDGER_UNMEASURED")
        self.assertEqual(warnings[0]["reason"], "plane_point_not_on_face")

    def test_plane_area_validation_handles_a_concentric_annular_face(self):
        outer, inner = .01, .004
        area = 3.141592653589793 * (outer ** 2 - inner ** 2)
        graph = graph_with(dimension("D-thickness", 20, {
            "kind": "plane_distance", "normal": [0, 0, 1],
            "point_a": [.007, 0, 0], "point_b": [.007, 0, .02],
        }))
        faces = check_response({"faces": [
            {"planar": True, "normal": [0, 0, 1], "point": [0, 0, 0], "area": area},
            {"planar": True, "normal": [0, 0, -1], "point": [0, 0, .02], "area": area},
        ]})
        edges = edge_response([
            {"kind": "circle", "center": [0, 0, 0], "normal": [0, 0, 1], "radius": outer},
            {"kind": "circle", "center": [0, 0, 0], "normal": [0, 0, 1], "radius": inner},
            {"kind": "circle", "center": [0, 0, .02], "normal": [0, 0, -1], "radius": outer},
            {"kind": "circle", "center": [0, 0, .02], "normal": [0, 0, -1], "radius": inner},
        ])

        self.assertEqual(evaluate_graph_ledger(graph, {}, faces, edges), [])

    def test_plane_region_accepts_coplanar_faces_with_a_shared_seam(self):
        graph = graph_with(dimension("D-thickness", 20, {
            "kind": "plane_distance", "normal": [1, 0, 0],
            "point_a": [0, .005, .01], "point_b": [.02, .005, .01],
        }))
        faces = check_response({"faces": [
            {"planar": True, "normal": [1, 0, 0], "point": [0, .005, .01], "area": .0002},
            {"planar": True, "normal": [1, 0, 0], "point": [0, .015, .01], "area": .0002},
            {"planar": True, "normal": [-1, 0, 0], "point": [.02, .005, .01], "area": .0002},
            {"planar": True, "normal": [-1, 0, 0], "point": [.02, .015, .01], "area": .0002},
        ]})
        edges = []
        for x in (0, .02):
            corners = [[x, 0, 0], [x, .01, 0], [x, .02, 0],
                       [x, .02, .02], [x, .01, .02], [x, 0, .02]]
            for start, end in ((0, 1), (1, 2), (2, 3), (3, 4), (4, 5), (5, 0), (1, 4)):
                a, b = corners[start], corners[end]
                edges.append({"start": a, "end": b,
                              "mid": [(a[i] + b[i]) / 2 for i in range(3)]})

        self.assertEqual(evaluate_graph_ledger(graph, {}, faces, edge_response(edges)), [])

    def test_plane_region_ignores_open_edges_but_keeps_area_guard(self):
        graph = graph_with(dimension("D-thickness", 20, {
            "kind": "plane_distance", "normal": [0, 1, 0],
            "point_a": [.01, 0, .01], "point_b": [.034, .02, .025],
        }))
        faces = check_response({"faces": [
            {"planar": True, "normal": [0, -1, 0], "point": [.01, 0, .01], "area": .0004},
            {"planar": True, "normal": [0, 1, 0], "point": [.034, .02, .025], "area": .00016},
        ]})
        edges = []
        for points in (
            [[0, 0, 0], [.02, 0, 0], [.02, 0, .02], [0, 0, .02]],
            [[.026, .02, .02], [.042, .02, .02], [.042, .02, .03], [.026, .02, .03]],
        ):
            edges.extend({"start": points[i], "end": points[(i + 1) % 4],
                          "mid": [(points[i][j] + points[(i + 1) % 4][j]) / 2 for j in range(3)]}
                         for i in range(4))
        # This open, disconnected edge is present in the SolidWorks y=.020 mm plane projection.
        edges.append({"start": [.007, .02, .01], "end": [.007, .02, 0],
                      "mid": [.007, .02, .005]})
        # Also retain the closed region when a multi-edge open branch meets its boundary once.
        edges.extend([
            {"start": [0, 0, 0], "end": [-.01, 0, 0], "mid": [-.005, 0, 0]},
            {"start": [-.01, 0, 0], "end": [-.02, 0, 0], "mid": [-.015, 0, 0]},
        ])

        self.assertEqual(evaluate_graph_ledger(graph, {}, faces, edge_response(edges)), [])

        graph["dimension_ledger"][0]["check"]["point_b"] = [.0256, .02, .025]
        self.assertEqual(evaluate_graph_ledger(graph, {}, faces, edge_response(edges)), [])
        graph["dimension_ledger"][0]["check"]["point_b"] = [.0255, .02, .025]
        self.assertEqual(evaluate_graph_ledger(graph, {}, faces, edge_response(edges)), [])
        graph["dimension_ledger"][0]["check"]["point_b"] = [.025499999, .02, .025]
        warnings = evaluate_graph_ledger(graph, {}, faces, edge_response(edges))
        self.assertEqual(warnings[0]["reason"], "plane_point_not_on_face")
        graph["dimension_ledger"][0]["check"]["point_b"] = [.034, .02, .025]

        faces = check_response({"faces": [
            {"planar": True, "normal": [0, -1, 0], "point": [.01, 0, .01], "area": .0004},
            {"planar": True, "normal": [0, 1, 0], "point": [.034, .02, .025], "area": .00015},
        ]})
        warnings = evaluate_graph_ledger(graph, {}, faces, edge_response(edges))
        self.assertEqual(warnings[0]["code"], "LEDGER_UNMEASURED")
        self.assertEqual(warnings[0]["reason"], "plane_boundary_unavailable")

    def test_plane_region_uses_open_arc_midpoints_for_rounded_boundaries(self):
        radius, area = .01, 3.141592653589793 * .01 ** 2 / 2
        graph = graph_with(dimension("D-thickness", 20, {
            "kind": "plane_distance", "normal": [0, 0, 1],
            "point_a": [0, .003, 0], "point_b": [0, .003, .02],
        }))
        faces = check_response({"faces": [
            {"planar": True, "normal": [0, 0, 1], "point": [0, .005, 0], "area": area},
            {"planar": True, "normal": [0, 0, -1], "point": [0, .005, .02], "area": area},
        ]})
        edges = []
        for z in (0, .02):
            edges.extend([
                {"start": [-radius, 0, z], "end": [radius, 0, z], "mid": [0, 0, z]},
                {"start": [radius, 0, z], "end": [-radius, 0, z], "mid": [0, radius, z]},
            ])

        self.assertEqual(evaluate_graph_ledger(graph, {}, faces, edge_response(edges)), [])

        graph["dimension_ledger"][0]["check"]["point_a"][1] = -.003
        warnings = evaluate_graph_ledger(graph, {}, faces, edge_response(edges))
        self.assertEqual(warnings[0]["code"], "LEDGER_UNMEASURED")
        self.assertEqual(warnings[0]["reason"], "plane_point_not_on_face")

    def test_plane_distance_is_unmeasured_when_boundary_readback_is_missing(self):
        graph = graph_with(dimension("D-thickness", 20, {
            "kind": "plane_distance", "normal": [1, 0, 0],
            "point_a": [0, .01, .01], "point_b": [.02, .01, .01],
        }))
        faces = check_response({"faces": [
            {"planar": True, "normal": [1, 0, 0], "point": [0, .01, .01], "area": .0004},
            {"planar": True, "normal": [-1, 0, 0], "point": [.02, .01, .01], "area": .0004},
        ]})

        warnings = evaluate_graph_ledger(graph, {}, faces)

        self.assertEqual(warnings[0]["code"], "LEDGER_UNMEASURED")
        self.assertEqual(warnings[0]["reason"], "edges_unavailable")

    def test_derived_callout_is_metadata_not_an_expression_language(self):
        graph = graph_with(dimension("D-overall", 81, {"kind": "bbox_extent", "axis": "y"},
                                      source="derived", label="70+R11"))
        self.assertEqual(validate_graph_ledger(graph), [])
        graph["dimension_ledger"][0]["label"] = ""
        self.assertTrue(any("derived callout" in error for error in validate_graph_ledger(graph)))

    def test_coaxial_cylinders_disambiguate_by_surface_point_without_guessing(self):
        faces = check_response({"faces": [
            {"kind": "cylinder", "origin": [0, 0, 0], "axis": [0, 1, 0], "radius": 0.011},
            {"kind": "cylinder", "origin": [0, 0.006, 0], "axis": [0, 1, 0], "radius": 0.0225},
            {"kind": "cylinder", "origin": [0, 0, 0], "axis": [0, 1, 0], "radius": 0.035},
        ]})
        graph = graph_with(
            dimension("D-bore", 22, {
                "kind": "cylinder", "axis": [0, 1, 0], "through": [0, 0, 0],
                "surface_point": [0.011, 0.003, 0],
            }),
            dimension("D-step", 45, {
                "kind": "cylinder", "axis": [0, 1, 0], "through": [0, 0, 0],
                "surface_point": [0, 0.009, 0.0225],
            }),
            dimension("D-od", 70, {
                "kind": "cylinder", "axis": [0, 1, 0], "through": [0, 0, 0],
                "surface_point": [-0.035, 0.003, 0],
            }),
        )
        self.assertEqual(validate_graph_ledger(graph), [])
        self.assertEqual(evaluate_graph_ledger(graph, {}, faces), [])

    def test_explicit_non_checkable_dimension_with_null_check_does_not_invalidate_ledger(self):
        graph = graph_with(
            dimension("D-len", 20, {"kind": "bbox_extent", "axis": "x"}),
            dimension("D-cone-angle", 60, None, source="explicit", label="60°"),
        )
        self.assertEqual(validate_graph_ledger(graph), [])
        verification = {"deep_checks": [geometry_response([0.02, 0.02, 0.02])]}
        self.assertEqual(evaluate_graph_ledger(graph, verification), [])

    def test_plane_distance_uses_face_plane_dist_without_edges_and_rejects_holes_and_other_coplanar_regions(self):
        # Simulates D-hole ceiling (y=0.012) and fluted bottom face (y=0) where open arcs break
        # chord-only edge reconstruction, while SolidWorks IFace2.GetClosestPointOn yields exact plane_dist.
        probes = [
            [0.01, 0.0, 0.0],     # 0: on bottom face
            [0.0, 0.012, 0.0],    # 1: on D-hole ceiling
            [0.0, 0.0, 0.0],      # 2: inside D-hole on y=0 plane (1.5 mm from chord)
            [0.01, 0.012, 0.0],   # 3: coplanar with y=0.012 outside D-hole ceiling (7 mm away)
            [0.02, 0.012, 0.0],   # 4: on a separate nearby coplanar pad at y=0.0126 (within selector tol)
        ]
        faces = check_response({
            "probe_points": probes,
            "faces": [
                {"planar": True, "normal": [0, -1, 0], "point": [0, 0, 0], "area": 0.00091,
                 "plane_dist": [0.0, None, 0.0015, None, None]},
                {"planar": True, "normal": [0, -1, 0], "point": [0, 0.012, 0.000764], "area": 2.3e-5,
                 "plane_dist": [None, 0.0, None, 0.007, 0.017]},
                {"planar": True, "normal": [0, -1, 0], "point": [0.02, 0.0126, 0], "area": 5e-5,
                 "plane_dist": [None, 0.015, None, 0.005, 0.0]},
            ],
        })

        # Positive: both probes land on their trimmed curved faces, no edges response needed.
        ok_graph = graph_with(dimension("socket_depth", 12, {
            "kind": "plane_distance", "normal": [0, 1, 0],
            "point_a": [0.01, 0.0, 0.0], "point_b": [0.0, 0.012, 0.0], "tolerance_mm": 0.05,
        }))
        self.assertEqual(evaluate_graph_ledger(ok_graph, {}, faces, None), [])

        # Negative 1: probe falls inside the D-hole on y=0.
        in_hole_graph = graph_with(dimension("socket_depth", 12, {
            "kind": "plane_distance", "normal": [0, 1, 0],
            "point_a": [0.0, 0.0, 0.0], "point_b": [0.0, 0.012, 0.0], "tolerance_mm": 0.05,
        }))
        w_hole = evaluate_graph_ledger(in_hole_graph, {}, faces, None)
        self.assertEqual([w["code"] for w in w_hole], ["LEDGER_UNMEASURED"])
        self.assertEqual(w_hole[0]["reason"], "plane_point_not_on_face")

        # Negative 2a: probe falls in empty coplanar region outside the y=0.012 face.
        off_region_graph = graph_with(dimension("socket_depth", 12, {
            "kind": "plane_distance", "normal": [0, 1, 0],
            "point_a": [0.01, 0.0, 0.0], "point_b": [0.01, 0.012, 0.0], "tolerance_mm": 0.05,
        }))
        w_off = evaluate_graph_ledger(off_region_graph, {}, faces, None)
        self.assertEqual([w["code"] for w in w_off], ["LEDGER_UNMEASURED"])
        self.assertEqual(w_off[0]["reason"], "plane_point_not_on_face")

        # Negative 2b: probe lands on another nearby coplanar pad (y=0.0126 -> 12.6 mm mismatch).
        other_pad_graph = graph_with(dimension("socket_depth", 12, {
            "kind": "plane_distance", "normal": [0, 1, 0],
            "point_a": [0.01, 0.0, 0.0], "point_b": [0.02, 0.012, 0.0], "tolerance_mm": 0.05,
        }))
        w_other = evaluate_graph_ledger(other_pad_graph, {}, faces, None)
        self.assertEqual([w["code"] for w in w_other], ["LEDGER_MISMATCH"])
        self.assertAlmostEqual(w_other[0]["actual"], 12.6, places=4)

    def test_plane_dist_boundary_tolerance_matches_half_mm_rule(self):
        probes = [[0, 0, 0], [0.02, 0, 0], [0.02, 0.0005, 0], [0.02, 0.0006, 0]]
        faces = check_response({
            "probe_points": probes,
            "faces": [
                {"planar": True, "normal": [1, 0, 0], "point": [0, 0.01, 0.01], "area": 0.0004,
                 "plane_dist": [0.0, None, None, None]},
                {"planar": True, "normal": [-1, 0, 0], "point": [0.02, 0.01, 0.01], "area": 0.0004,
                 "plane_dist": [None, 0.0, 0.0005, 0.000501]},
            ],
        })
        at_half = graph_with(dimension("D-t", 20, {
            "kind": "plane_distance", "normal": [1, 0, 0],
            "point_a": [0, 0, 0], "point_b": [0.02, 0.0005, 0],
        }))
        self.assertEqual(evaluate_graph_ledger(at_half, {}, faces, None), [])

        beyond_half = graph_with(dimension("D-t", 20, {
            "kind": "plane_distance", "normal": [1, 0, 0],
            "point_a": [0, 0, 0], "point_b": [0.02, 0.0006, 0],
        }))
        warnings = evaluate_graph_ledger(beyond_half, {}, faces, None)
        self.assertEqual(warnings[0]["reason"], "plane_point_not_on_face")



if __name__ == "__main__":
    unittest.main()
