"""Equivalent feature accounting and prefix-replay partial salvage for Feature Graphs.

Solves two orchestration/recovery failure modes:
1. False ``PLANNED_FEATURES_MISSING`` warnings when a repair legitimately replaces
   a convenience node with its exact geometric equivalent:
   - ``box`` <-> boss ``extrude`` (1-for-1)
   - ``hole`` <-> circular-cut ``extrude`` (1 circle per hole, including multi-circle cut sketches)
   - ``fillet`` <-> ``sketch`` ``fillet`` primitives and ``rounded_rect`` primitives (radius > 0)
   Genuinely dropped features (e.g. ``box_and_fillet`` rebuilt without any fillet/rounded_rect,
   or dropped ``chamfer``/``hole``/``rib``/``linear_pattern``/``mirror``) are NEVER waived.
2. Whole-graph discards after late-node failures: ``build_prefix_salvage`` extracts the
   verified completed prefix and produces concise repair guidance, while ``apply_tail_patch``
   deterministically merges a preserved prefix with patched tail nodes.
"""

import copy
import math

_SKETCH_DEPENDENCY_FIELDS = ("sketch", "path")
_SKETCH_LIST_DEPENDENCY_FIELDS = ("profiles", "guides", "sketches")


def _is_positive_finite(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
        and float(value) > 0.0
    )


def _sketch_fillets_in_node(node):
    if not isinstance(node, dict) or node.get("type") != "sketch":
        return 0
    profile = node.get("profile")
    if not isinstance(profile, list):
        return 0
    return sum(
        1
        for prim in profile
        if isinstance(prim, dict)
        and not prim.get("construction")
        and prim.get("kind") == "fillet"
    )


def _rounded_rects_in_node(node):
    """Return list of positive corner radii from non-construction ``rounded_rect`` primitives."""
    if not isinstance(node, dict) or node.get("type") != "sketch":
        return []
    profile = node.get("profile")
    if not isinstance(profile, list):
        return []
    radii = []
    for prim in profile:
        if (
            isinstance(prim, dict)
            and not prim.get("construction")
            and prim.get("kind") == "rounded_rect"
            and _is_positive_finite(prim.get("radius"))
        ):
            radii.append(float(prim["radius"]))
    return radii


def extract_graph_feature_snapshot(graph):
    """Extract per-submission feature counts and sketch-equivalence counts from a graph.

    The orchestrator may append these snapshots per submission and pass them as
    ``planned_snapshots`` to ``reconcile_planned_vs_built`` so cross-attempt
    max-merging cannot manufacture phantom unions of replaced + replacement types.
    """
    counts = {}
    rounded_rect_count = 0
    sketch_fillet_count = 0
    for node in (graph or {}).get("nodes") or []:
        if not isinstance(node, dict):
            continue
        kind = node.get("type")
        if isinstance(kind, str) and kind != "sketch":
            counts[kind] = counts.get(kind, 0) + 1
        sf = _sketch_fillets_in_node(node)
        if sf:
            sketch_fillet_count += sf
            counts["fillet"] = counts.get("fillet", 0) + sf
        rr = _rounded_rects_in_node(node)
        if rr:
            rounded_rect_count += len(rr)
    return {
        "counts": counts,
        "rounded_rect_count": rounded_rect_count,
        "sketch_fillet_count": sketch_fillet_count,
    }


def _analyze_built_graph(built_graph, completed_node_ids=None):
    """Inspect ``built_graph`` to find geometrically equivalent built features."""
    if not isinstance(built_graph, dict):
        return None
    nodes = built_graph.get("nodes")
    if not isinstance(nodes, list):
        return None

    completed_set = set(completed_node_ids) if completed_node_ids is not None else None
    sketch_by_id = {}
    boss_extrudes = []
    circular_cut_extrudes = []  # [(node_id, circle_count)]
    box_nodes = []
    fillet_nodes = 0
    sketch_fillets = 0
    sketch_fillet_node_ids = []
    rounded_rects = []  # [(sketch_node_id, radius)]

    prev_sketch = None
    for idx, node in enumerate(nodes):
        if not isinstance(node, dict):
            prev_sketch = None
            continue
        nid = node.get("id") or ("node-%d" % idx)
        ntype = node.get("type")
        is_completed = completed_set is None or node.get("id") in completed_set

        if ntype == "sketch":
            if node.get("id"):
                sketch_by_id[node["id"]] = node
            prev_sketch = node
            if is_completed:
                sf = _sketch_fillets_in_node(node)
                if sf:
                    sketch_fillets += sf
                    sketch_fillet_node_ids.append(nid)
                for radius in _rounded_rects_in_node(node):
                    rounded_rects.append((nid, radius))
            continue

        if not is_completed:
            prev_sketch = None
            continue

        if ntype == "box":
            box_nodes.append(nid)
        elif ntype == "fillet":
            fillet_nodes += 1
        elif ntype == "extrude":
            op = node.get("operation")
            if op is None or op == "boss":
                boss_extrudes.append(nid)
            elif op == "cut":
                sketch_ref = node.get("sketch")
                sketch_node = sketch_by_id.get(sketch_ref) if isinstance(sketch_ref, str) else prev_sketch
                if isinstance(sketch_node, dict):
                    profile = sketch_node.get("profile")
                    if isinstance(profile, list):
                        non_construction = [
                            p for p in profile
                            if isinstance(p, dict) and not p.get("construction")
                        ]
                        if non_construction and all(
                            p.get("kind") == "circle"
                            and (p.get("diameter") is None or _is_positive_finite(p.get("diameter")))
                            for p in non_construction
                        ):
                            circular_cut_extrudes.append((nid, len(non_construction)))

        prev_sketch = None

    return {
        "boss_extrudes": boss_extrudes,
        "circular_cut_extrudes": circular_cut_extrudes,
        "box_nodes": box_nodes,
        "fillet_nodes": fillet_nodes,
        "sketch_fillets": sketch_fillets,
        "sketch_fillet_node_ids": sketch_fillet_node_ids,
        "rounded_rects": rounded_rects,
    }


def _reconcile_single(planned_counts, built_counts, built_info, planned_ids_map, *, planned_rounded_rects=0):
    planned = {
        k: int(v)
        for k, v in (planned_counts or {}).items()
        if isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool) and v > 0
    }
    built = {
        k: int(v)
        for k, v in (built_counts or {}).items()
        if isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool) and v > 0
    }

    missing = {
        kind: count - built.get(kind, 0)
        for kind, count in planned.items()
        if count > built.get(kind, 0)
    }
    equivalences_used = []

    extrude_surplus = max(0, built.get("extrude", 0) - planned.get("extrude", 0))
    box_surplus = max(0, built.get("box", 0) - planned.get("box", 0))

    # 1a. box <- surplus boss extrude (1-for-1)
    if missing.get("box", 0) > 0 and extrude_surplus > 0 and built_info is not None:
        avail_boss = built_info["boss_extrudes"]
        satisfied = min(missing["box"], len(avail_boss), extrude_surplus)
        if satisfied > 0:
            missing["box"] -= satisfied
            extrude_surplus -= satisfied
            equivalences_used.append({
                "planned_type": "box",
                "built_type": "extrude(boss)",
                "satisfied": satisfied,
                "built_node_ids": list(avail_boss[:satisfied]),
                "reason": "%d boss extrude node(s) satisfied %d planned box feature(s)"
                          % (satisfied, satisfied),
            })

    # 1b. boss extrude <- surplus box (1-for-1)
    if missing.get("extrude", 0) > 0 and box_surplus > 0:
        avail_boxes = built_info["box_nodes"] if built_info is not None else []
        box_capacity = len(avail_boxes) if built_info is not None else box_surplus
        satisfied = min(missing["extrude"], box_surplus, box_capacity)
        if satisfied > 0:
            missing["extrude"] -= satisfied
            box_surplus -= satisfied
            equivalences_used.append({
                "planned_type": "extrude",
                "built_type": "box",
                "satisfied": satisfied,
                "built_node_ids": list(avail_boxes[:satisfied]),
                "reason": "%d box node(s) satisfied %d planned boss extrude feature(s)"
                          % (satisfied, satisfied),
            })

    # 2. hole <- surplus circular-cut extrude (each circle in a multi-circle cut sketch counts)
    if missing.get("hole", 0) > 0 and extrude_surplus > 0 and built_info is not None:
        candidates = sorted(
            built_info["circular_cut_extrudes"],
            key=lambda item: -item[1],
        )
        hole_need = missing["hole"]
        nodes_consumed = 0
        total_satisfied = 0
        used_node_ids = []
        for nid, circle_count in candidates:
            if hole_need <= 0 or nodes_consumed >= extrude_surplus:
                break
            take = min(hole_need, circle_count)
            hole_need -= take
            total_satisfied += take
            nodes_consumed += 1
            used_node_ids.append(nid)
        if total_satisfied > 0:
            missing["hole"] -= total_satisfied
            extrude_surplus -= nodes_consumed
            equivalences_used.append({
                "planned_type": "hole",
                "built_type": "extrude(cut:circle)",
                "satisfied": total_satisfied,
                "built_node_ids": used_node_ids,
                "reason": "%d circular-cut extrude node(s) satisfied %d planned hole feature(s)"
                          % (nodes_consumed, total_satisfied),
            })

    # 3. fillet <- sketch.fillet primitives (if not already in built["fillet"]) + rounded_rect (4 corners each)
    if missing.get("fillet", 0) > 0 and built_info is not None:
        uncounted_sketch_fillets = max(
            0,
            (built_info["fillet_nodes"] + built_info["sketch_fillets"]) - built.get("fillet", 0),
        )
        if uncounted_sketch_fillets > 0:
            sat_sf = min(missing["fillet"], uncounted_sketch_fillets)
            missing["fillet"] -= sat_sf
            equivalences_used.append({
                "planned_type": "fillet",
                "built_type": "sketch.fillet",
                "satisfied": sat_sf,
                "built_node_ids": list(built_info["sketch_fillet_node_ids"]),
                "reason": "%d sketch fillet primitive(s) satisfied %d planned fillet feature(s)"
                          % (sat_sf, sat_sf),
            })

        if missing.get("fillet", 0) > 0:
            rr_list = built_info["rounded_rects"]
            surplus_rr = max(0, len(rr_list) - max(0, int(planned_rounded_rects or 0)))
            corner_capacity = surplus_rr * 4
            if corner_capacity > 0:
                sat_rr = min(missing["fillet"], corner_capacity)
                missing["fillet"] -= sat_rr
                used_rr_nodes = [nid for nid, _ in rr_list[:surplus_rr]]
                equivalences_used.append({
                    "planned_type": "fillet",
                    "built_type": "sketch.rounded_rect",
                    "satisfied": sat_rr,
                    "built_node_ids": used_rr_nodes,
                    "reason": "%d rounded_rect primitive(s) (4 corners each) satisfied %d planned fillet feature(s)"
                              % (surplus_rr, sat_rr),
                })

    remaining_missing = {k: v for k, v in missing.items() if v > 0}
    planned_ids = {
        k: (planned_ids_map or {}).get(k)
        for k in remaining_missing
    }
    return {
        "missing": remaining_missing,
        "planned_ids": planned_ids,
        "equivalences_used": equivalences_used,
    }


def reconcile_planned_vs_built(
    planned_feature_types,
    built_feature_types,
    built_graph=None,
    planned_feature_ids=None,
    *,
    completed_node_ids=None,
    planned_snapshots=None,
):
    """Reconcile planned vs built feature types with strict 1-to-1 geometric equivalences.

    Parameters
    ----------
    planned_feature_types:
        Dict of ``{feature_type: planned_count}``.
    built_feature_types:
        Dict of ``{feature_type: built_count}``.
    built_graph:
        Optional Feature Graph dict that produced ``built_feature_types``. Required to
        verify boss vs circular-cut ``extrude`` and ``rounded_rect`` / ``sketch.fillet``
        equivalences.
    planned_feature_ids:
        Optional dict of ``{feature_type: [node_id, ...]}`` copied into ``planned_ids``
        for any features that remain missing.
    completed_node_ids:
        Optional iterable of completed node IDs in ``built_graph`` (defaults to all nodes).
    planned_snapshots:
        Optional list of per-submission snapshots from ``extract_graph_feature_snapshot``.
        When provided, each submission snapshot is reconciled independently against the
        built graph so cross-attempt type replacement does not create a phantom union.

    Returns
    -------
    dict
        ``{"missing": {...}, "planned_ids": {...}, "equivalences_used": [...]}``.
    """
    built_info = _analyze_built_graph(built_graph, completed_node_ids=completed_node_ids)

    valid_snapshots = [
        snap for snap in (planned_snapshots or [])
        if isinstance(snap, dict) and isinstance(snap.get("counts"), dict)
    ]
    if not valid_snapshots:
        return _reconcile_single(
            planned_feature_types,
            built_feature_types,
            built_info,
            planned_feature_ids,
            planned_rounded_rects=0,
        )

    merged_missing = {}
    equivalences_used = []
    seen_equiv_keys = set()

    for snap in valid_snapshots:
        result = _reconcile_single(
            snap["counts"],
            built_feature_types,
            built_info,
            planned_feature_ids,
            planned_rounded_rects=snap.get("rounded_rect_count", 0),
        )
        for kind, count in result["missing"].items():
            merged_missing[kind] = max(merged_missing.get(kind, 0), count)
        for eq in result["equivalences_used"]:
            key = (eq["planned_type"], eq["built_type"], eq["satisfied"], tuple(eq["built_node_ids"]))
            if key not in seen_equiv_keys:
                seen_equiv_keys.add(key)
                equivalences_used.append(eq)

    # Preserve any feature type recorded directly in planned_feature_types that was not
    # captured in snapshots (e.g. legacy job state before snapshots were introduced).
    snapshot_max = {}
    for snap in valid_snapshots:
        for kind, count in snap["counts"].items():
            if isinstance(count, int) and count > 0:
                snapshot_max[kind] = max(snapshot_max.get(kind, 0), count)
    extra_planned = {
        kind: int(count)
        for kind, count in (planned_feature_types or {}).items()
        if isinstance(count, int) and count > snapshot_max.get(kind, 0)
    }
    if extra_planned:
        extra_res = _reconcile_single(
            extra_planned,
            built_feature_types,
            built_info,
            planned_feature_ids,
            planned_rounded_rects=0,
        )
        for kind, count in extra_res["missing"].items():
            merged_missing[kind] = max(merged_missing.get(kind, 0), count)
        for eq in extra_res["equivalences_used"]:
            key = (eq["planned_type"], eq["built_type"], eq["satisfied"], tuple(eq["built_node_ids"]))
            if key not in seen_equiv_keys:
                seen_equiv_keys.add(key)
                equivalences_used.append(eq)

    planned_ids = {
        k: (planned_feature_ids or {}).get(k)
        for k in merged_missing
    }
    return {
        "missing": merged_missing,
        "planned_ids": planned_ids,
        "equivalences_used": equivalences_used,
    }


def _node_dependencies(node):
    """Return referenced earlier node IDs (e.g. paired sketch/path/profiles) for a node."""
    if not isinstance(node, dict):
        return []
    deps = []
    for key in _SKETCH_DEPENDENCY_FIELDS:
        val = node.get(key)
        if isinstance(val, str) and val and val not in deps:
            deps.append(val)
    for key in _SKETCH_LIST_DEPENDENCY_FIELDS:
        vals = node.get(key)
        if isinstance(vals, list):
            for val in vals:
                if isinstance(val, str) and val and val not in deps:
                    deps.append(val)
    return deps


def build_prefix_salvage(graph, compiler_result, *, live_analysis=None):
    """Extract verified completed prefix metadata and actionable repair guidance on partial failure.

    Returns ``None`` when the build did not fail or completed 0 nodes.
    """
    if not isinstance(graph, dict) or not isinstance(compiler_result, dict):
        return None
    if compiler_result.get("status") != "FAILED":
        return None

    nodes = graph.get("nodes")
    if not isinstance(nodes, list) or not nodes:
        return None

    graph_node_ids = []
    node_by_id = {}
    for idx, node in enumerate(nodes):
        if isinstance(node, dict):
            nid = node.get("id") or ("node-%d" % idx)
            graph_node_ids.append(nid)
            node_by_id[nid] = node

    if not graph_node_ids:
        return None

    node_log = compiler_result.get("node_log")
    if not isinstance(node_log, list):
        node_log = []

    raw_nodes_completed = compiler_result.get("nodes_completed")
    if raw_nodes_completed is not None:
        if isinstance(raw_nodes_completed, bool) or not isinstance(raw_nodes_completed, int):
            return None
        if raw_nodes_completed <= 0:
            return None

    completed_prefix_ids = []
    failed_entry = None
    for entry in node_log:
        if not isinstance(entry, dict):
            continue
        if entry.get("status") == "COMPLETED":
            eid = entry.get("id")
            if isinstance(eid, str) and eid:
                completed_prefix_ids.append(eid)
        else:
            failed_entry = entry
            break

    if not completed_prefix_ids and isinstance(raw_nodes_completed, int) and raw_nodes_completed > 0:
        completed_prefix_ids = list(graph_node_ids[:raw_nodes_completed])

    if not completed_prefix_ids:
        return None

    error = compiler_result.get("error") if isinstance(compiler_result.get("error"), dict) else {}
    failed_node_id = None
    failed_node_type = None

    if isinstance(failed_entry, dict):
        failed_node_id = failed_entry.get("id")
        failed_node_type = failed_entry.get("type")
    if not failed_node_id and isinstance(error.get("node_id"), str) and error.get("node_id"):
        failed_node_id = error["node_id"]
    if not failed_node_type and isinstance(error.get("node_type"), str) and error.get("node_type"):
        failed_node_type = error["node_type"]

    completed_set = set(completed_prefix_ids)
    if not failed_node_id:
        for nid in graph_node_ids:
            if nid not in completed_set:
                failed_node_id = nid
                break

    if failed_node_id and not failed_node_type and failed_node_id in node_by_id:
        failed_node_type = node_by_id[failed_node_id].get("type")

    if failed_node_id and failed_node_id in graph_node_ids:
        failed_idx = graph_node_ids.index(failed_node_id)
        remaining_node_ids = [
            nid for nid in graph_node_ids[failed_idx + 1:]
            if nid not in completed_set
        ]
    else:
        remaining_node_ids = [
            nid for nid in graph_node_ids
            if nid not in completed_set and nid != failed_node_id
        ]

    total_nodes = len(graph_node_ids)
    completed_count = len(completed_prefix_ids)
    ratio = round(completed_count / float(total_nodes), 4)

    span = (
        completed_prefix_ids[0]
        if completed_count == 1
        else "%s..%s" % (completed_prefix_ids[0], completed_prefix_ids[-1])
    )
    failed_label = failed_node_id or "未知节点"
    guidance = (
        "前 %d 个节点（%s）已通过 SolidWorks 实测构建；"
        "修复时请原样保留这 %d 个已验证前置节点，"
        "仅修改失败节点 %s（及其依赖的草图/下游节点）再整图提交重放。"
        % (completed_count, span, completed_count, failed_label)
    )

    deps = _node_dependencies(node_by_id.get(failed_node_id)) if failed_node_id else []
    salvage = {
        "completed_prefix_ids": completed_prefix_ids,
        "failed_node_id": failed_node_id,
        "failed_node_type": failed_node_type,
        "remaining_node_ids": remaining_node_ids,
        "nodes_completed": completed_count,
        "nodes_total": total_nodes,
        "preserved_prefix_ratio": ratio,
        "failed_node_dependencies": deps,
        "repair_guidance": guidance,
    }
    if isinstance(live_analysis, dict) and live_analysis:
        salvage["live_analysis"] = copy.deepcopy(live_analysis)
    return salvage


def apply_tail_patch(previous_graph, patch_nodes, from_node_id):
    """Deterministically merge the preserved prefix of ``previous_graph`` with ``patch_nodes``.

    Keeps every node strictly before ``from_node_id`` verbatim and replaces ``from_node_id``
    and all subsequent nodes with ``patch_nodes``. Graph-level fields (``schema_version``,
    ``units``, ``material``, ``expect``, ``dimension_ledger``, etc.) are preserved intact.
    """
    if not isinstance(previous_graph, dict):
        raise ValueError("previous_graph must be a dict")
    prev_nodes = previous_graph.get("nodes")
    if not isinstance(prev_nodes, list):
        raise ValueError("previous_graph.nodes must be a list")
    if not isinstance(patch_nodes, list):
        raise ValueError("patch_nodes must be a list of node dicts")
    if not isinstance(from_node_id, str) or not from_node_id:
        raise ValueError("from_node_id must be a non-empty string")

    cut_idx = None
    for idx, node in enumerate(prev_nodes):
        if isinstance(node, dict) and node.get("id") == from_node_id:
            cut_idx = idx
            break
    if cut_idx is None:
        raise ValueError("from_node_id '%s' not found in previous_graph" % from_node_id)

    prefix = copy.deepcopy(prev_nodes[:cut_idx])
    seen_ids = {
        node.get("id")
        for node in prefix
        if isinstance(node, dict) and isinstance(node.get("id"), str) and node.get("id")
    }

    validated_patch = []
    for idx, node in enumerate(patch_nodes):
        if not isinstance(node, dict):
            raise ValueError("patch_nodes[%d] must be a dict" % idx)
        nid = node.get("id")
        if not isinstance(nid, str) or not nid.strip():
            raise ValueError("patch_nodes[%d].id must be a non-empty string" % idx)
        if nid in seen_ids:
            raise ValueError("patch_nodes[%d].id '%s' duplicates an existing node id" % (idx, nid))
        seen_ids.add(nid)
        validated_patch.append(copy.deepcopy(node))

    merged = copy.deepcopy(previous_graph)
    merged["nodes"] = prefix + validated_patch
    return merged


__all__ = [
    "apply_tail_patch",
    "build_prefix_salvage",
    "extract_graph_feature_snapshot",
    "reconcile_planned_vs_built",
]
