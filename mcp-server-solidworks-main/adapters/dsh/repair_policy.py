"""Bounded automatic placement repairs; other changes require explicit user approval."""
import copy
import json
import math

from policy import payload_hash

DIMENSION_TOLERANCE = 1e-9
DESCRIPTIVE = {"description", "hint", "comment", "metadata", "plan_version"}
POSITION_FIELDS = {"ref", "frame", "reversed", "reverse", "flip", "axis", "direction", "origin", "position", "transform", "placement", "plane"}
REFERENCE_FIELDS = {"node", "sketch", "seed", "body", "path", "profiles", "guides", "feature", "features"}


def _normalize_arc_primitive(p):
    """Resolve radius-form or 3-point arc primitives to canonical (cx, cy, dir) form."""
    if not isinstance(p, dict) or p.get("kind") != "arc":
        return p
    if "cx" in p and "cy" in p:
        return p
    try:
        from pycompiler import geometry_solver
        if "xm" in p and "ym" in p:
            solved = geometry_solver.solve_arc_through_3_points(
                (p["x1"], p["y1"]), (p["xm"], p["ym"]), (p["x2"], p["y2"])
            )
            out = dict(p)
            out["cx"], out["cy"], out["dir"] = solved["cx"], solved["cy"], solved["dir"]
            for k in ("xm", "ym", "radius", "large_arc"):
                out.pop(k, None)
            return out
        if "radius" in p and "dir" in p:
            cx, cy = geometry_solver.solve_arc_center(
                p["x1"], p["y1"], p["x2"], p["y2"],
                p["radius"], p["dir"], bool(p.get("large_arc", False)),
            )
            out = dict(p)
            out["cx"], out["cy"] = cx, cy
            for k in ("radius", "large_arc"):
                out.pop(k, None)
            return out
    except Exception:  # noqa: BLE001 - fall back safely if invalid/unresolvable
        return p
    return p


def _profile_contract(profile):
    """Keep primitive dimensions and points for whole-sketch rigid congruence."""
    geometry = []
    for raw_p in profile:
        p = _normalize_arc_primitive(raw_p)
        kind = p["kind"]
        center = (p.get("cx", 0), p.get("cy", 0))
        coord = {"cx", "cy", "x1", "y1", "x2", "y2", "xm", "ym", "points", "angle", "dir"}
        item = {k: v for k, v in p.items() if k not in coord | DESCRIPTIVE}
        item.setdefault("construction", False)
        pts = []
        if kind == "circle":
            pts = [center]
        elif kind in ("rectangle", "rounded_rect"):
            w, h = p["width"] / 2, p["height"] / 2
            item.pop("width")
            item.pop("height")
            item["sides"] = sorted([p["width"], p["height"]])
            pts = [(center[0]+x*w, center[1]+y*h) for x,y in ((-1,-1),(1,-1),(1,1),(-1,1))]
        elif kind == "slot":
            a = p.get("angle", 0)
            c, s = math.cos(a), math.sin(a)
            pts = [(center[0]+x*c-y*s, center[1]+x*s+y*c)
                   for x,y in ((-p["length"]/2,0),(p["length"]/2,0),(0,-p["width"]/2),(0,p["width"]/2))]
        elif kind in ("line", "arc", "ellipse"):
            a, b = (p["x1"],p["y1"]), (p["x2"],p["y2"])
            pts = [a,b]
            if kind == "line":
                item["length"] = math.dist(a,b)
            else:
                pts = [center,a,b]
                u,v = (a[0]-center[0],a[1]-center[1]), (b[0]-center[0],b[1]-center[1])
                item["radii"] = [math.hypot(*u),math.hypot(*v)]
                if kind == "arc" and "dir" in p:
                    item["sweep"] = (math.atan2(u[0]*v[1]-u[1]*v[0],u[0]*v[0]+u[1]*v[1])*p["dir"]) % (2*math.pi)
        elif kind == "spline":
            pts = list(zip(p["points"][::2],p["points"][1::2]))
            item["point_count"] = len(pts)
        else:
            # Validation owns the grammar; future primitives must not silently lose dimensions.
            item = copy.deepcopy(p)
        geometry.append({"dimensions": item, "points": pts})
    return {"_rigid_profile": geometry}


def _profile_equal(left, right):
    """Match whole primitives under one 2-D isometry, never separate local moves.

    A distance multiset alone admits non-congruent point sets and loses spline order.
    Candidate transforms map one spanning pair onto an equal-length pair, in both
    orientations. Bipartite matching permits primitive reordering without losing
    the association between a primitive's size, flags and its position.
    """
    if len(left) != len(right):
        return False
    points = [p for primitive in left for p in primitive["points"]]
    targets = [p for primitive in right for p in primitive["points"]]
    if len(points) != len(targets):
        return False

    def same_primitive(a, b, transform):
        if not dimensions_equal(a["dimensions"], b["dimensions"]):
            return False
        ap = [transform(p) for p in a["points"]]
        bp = b["points"]
        if len(ap) != len(bp):
            return False
        def near(p, q):
            return math.dist(p, q) <= DIMENSION_TOLERANCE
        kind = a["dimensions"]["kind"]
        if kind in ("rectangle", "rounded_rect", "slot", "line"):
            # Corners/endpoints have no start label. Keep multiplicities.
            remaining = list(bp)
            for p in ap:
                j = next((j for j,q in enumerate(remaining) if near(p,q)), None)
                if j is None:return False
                remaining.pop(j)
            return True
        if all(near(p,q) for p,q in zip(ap,bp)):
            return True
        return kind == "spline" and all(near(p,q) for p,q in zip(ap,reversed(bp)))

    def matches(transform):
        candidates = [[j for j,b in enumerate(right) if same_primitive(a,b,transform)] for a in left]
        assigned = {}
        def assign(i, seen):
            for j in candidates[i]:
                if j in seen:continue
                seen.add(j)
                if j not in assigned or assign(assigned[j],seen):
                    assigned[j] = i
                    return True
            return False
        return all(assign(i,set()) for i in sorted(range(len(left)),key=lambda i:len(candidates[i])))

    if not points:
        return matches(lambda p:p)
    a = points[0]
    b = max(points,key=lambda p:math.dist(a,p))
    length = math.dist(a,b)
    if length <= DIMENSION_TOLERANCE:
        return any(matches(lambda p, c=c:(p[0]-a[0]+c[0],p[1]-a[1]+c[1])) for c in targets)
    ux,uy = (b[0]-a[0])/length,(b[1]-a[1])/length
    for c in targets:
        for d in targets:
            distance = math.dist(c,d)
            if distance == 0 or abs(distance-length) > DIMENSION_TOLERANCE:continue
            vx,vy = (d[0]-c[0])/distance,(d[1]-c[1])/distance
            for sign in (1,-1):
                def transform(p):
                    x,y = p[0]-a[0],p[1]-a[1]
                    along,across = x*ux+y*uy,sign*(-x*uy+y*ux)
                    return (c[0]+along*vx-across*vy,c[1]+along*vy+across*vx)
                if matches(transform):return True
    return False


_IDENTITY_AND_IGNORED_FIELDS = frozenset({"id", "name"}) | DESCRIPTIVE | POSITION_FIELDS
_BOX_ALLOWED_FIELDS = _IDENTITY_AND_IGNORED_FIELDS | frozenset({"type", "width", "depth", "height"})
_HOLE_ALLOWED_FIELDS = _IDENTITY_AND_IGNORED_FIELDS | frozenset({"type", "diameter", "depth"})


def _is_finite_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _canonicalize_design_nodes(nodes):
    """Expand pure convenience nodes into canonical sketch+extrude pairs for design comparison.

    - ``box(width, depth, height)`` -> ``[sketch(rectangle width x depth), extrude(boss, blind, height)]``
    - ``hole(diameter, depth)`` (without counterbore/thread/extra fields)
      -> ``[sketch(circle diameter), extrude(cut, through_all | blind depth)]``

    Only applied when ``design=True`` so representation fingerprints stay distinct while
    geometrically identical repairs are admitted without blocking for confirmation.
    """
    existing_ids = {
        n["id"] for n in nodes if isinstance(n, dict) and isinstance(n.get("id"), str)
    }
    counter = 0

    def next_sketch_id(base):
        nonlocal counter
        while True:
            candidate = "__canon_sketch_%d_%s" % (counter, base)
            counter += 1
            if candidate not in existing_ids:
                existing_ids.add(candidate)
                return candidate

    expanded = []
    for idx, node in enumerate(nodes):
        if not isinstance(node, dict):
            expanded.append(node)
            continue
        ntype = node.get("type")
        orig_id = node.get("id", "node-%d" % idx)
        if (
            ntype == "box"
            and set(node.keys()).issubset(_BOX_ALLOWED_FIELDS)
            and _is_finite_number(node.get("width"))
            and _is_finite_number(node.get("depth"))
            and _is_finite_number(node.get("height"))
        ):
            sk_id = next_sketch_id(orig_id)
            expanded.append({
                "id": sk_id,
                "type": "sketch",
                "profile": [{"kind": "rectangle", "width": node["width"], "height": node["depth"]}],
            })
            expanded.append({
                "id": orig_id,
                "type": "extrude",
                "sketch": sk_id,
                "operation": "boss",
                "end": "blind",
                "depth": node["height"],
            })
            continue
        if (
            ntype == "hole"
            and set(node.keys()).issubset(_HOLE_ALLOWED_FIELDS)
            and _is_finite_number(node.get("diameter"))
            and (
                node.get("depth") in ("through_all", "through")
                or _is_finite_number(node.get("depth"))
            )
        ):
            sk_id = next_sketch_id(orig_id)
            depth = node["depth"]
            extrude = {
                "id": orig_id,
                "type": "extrude",
                "sketch": sk_id,
                "operation": "cut",
            }
            if depth in ("through_all", "through"):
                extrude["end"] = "through_all"
            else:
                extrude["end"] = "blind"
                extrude["depth"] = depth
            expanded.append({
                "id": sk_id,
                "type": "sketch",
                "profile": [{"kind": "circle", "diameter": node["diameter"]}],
            })
            expanded.append(extrude)
            continue
        expanded.append(node)
    return expanded


def _normalized_graph(graph, *, design):
    working = copy.deepcopy(graph)
    nodes = working.get("nodes") or []
    if design and isinstance(working.get("nodes"), list):
        nodes = _canonicalize_design_nodes(nodes)
        working["nodes"] = nodes
    ids = {n["id"]: "node-%s" % i for i,n in enumerate(nodes) if isinstance(n, dict) and "id" in n}

    def clean(value, key=""):
        if isinstance(value,dict):
            return {k:clean(v,k) for k,v in value.items()
                    if k not in DESCRIPTIVE and not (design and k in {"near", "at"})}
        if isinstance(value,list):
            return [clean(v,key) for v in value]
        if isinstance(value,str) and key in REFERENCE_FIELDS:
            return ids.get(value,value)
        return value

    result = clean(working)
    result.pop("id",None)
    result.pop("name",None)
    for node in result["nodes"]:
        node.pop("id",None)
        node.pop("name",None)
        if not design:
            continue
        for key in POSITION_FIELDS:
            node.pop(key,None)
        if isinstance(node.get("profile"),list):
            node["profile"] = _profile_contract(node["profile"])
        if node["type"] == "extrude":
            node.setdefault("operation", "boss")
            end = node.get("end") or ("through_all" if node.get("through") or node.get("depth") in ("through","through_all") else "blind")
            node["end"] = end
            node.pop("through",None)
            if end == "through_all":
                node.pop("depth",None)
    return result


def design_contract(graph):
    return _normalized_graph(graph,design=True)


def dimensions_equal(left,right):
    if isinstance(left,bool) or isinstance(right,bool):
        return type(left) is type(right) and left == right
    if isinstance(left,(float,int)) and isinstance(right,(float,int)):
        return math.isfinite(left) and math.isfinite(right) and math.isclose(left,right,rel_tol=0,abs_tol=DIMENSION_TOLERANCE)
    if isinstance(left,dict) and isinstance(right,dict):
        if "_rigid_profile" in left and "_rigid_profile" in right:
            return _profile_equal(left["_rigid_profile"], right["_rigid_profile"])
        return left.keys() == right.keys() and all(dimensions_equal(left[k],right[k]) for k in left)
    if isinstance(left,list) and isinstance(right,list):
        return len(left) == len(right) and all(dimensions_equal(a,b) for a,b in zip(left,right))
    return left == right


def graph_fingerprints(graph):
    return payload_hash(design_contract(graph)),payload_hash(_normalized_graph(graph,design=False))


def design_change_description(old,new):
    def first(a,b,path=""):
        if isinstance(a,dict) and isinstance(b,dict):
            for k in sorted(a.keys()|b.keys()):
                if k not in a or k not in b:return path+"."+k,a.get(k),b.get(k)
                if not dimensions_equal(a[k],b[k]):return first(a[k],b[k],path+"."+k)
        if isinstance(a,list) and isinstance(b,list):
            if len(a)!=len(b):return path+".数量",len(a),len(b)
            for i,(x,y) in enumerate(zip(a,b)):
                if not dimensions_equal(x,y):return first(x,y,path+"[%s]"%i)
        return path,a,b
    path,a,b=first(old,new)
    if path.endswith("diameter") and isinstance(a,(int,float)) and isinstance(b,(int,float)):
        return "设计有改动：Ø%g→Ø%g mm" % (a*1000,b*1000)
    return "设计有改动：%s %s→%s" % (path,a,b)


def repair_evidence(raw):
    evidence=json.loads(raw or "{}") if isinstance(raw,str) else raw
    if not isinstance(evidence,dict):raise ValueError("repair_evidence_json must be an object")
    return evidence


# Rejected before anything runs, so it never becomes an attempt; a model that fixes one between
# two executed attempts cites it. Admitted only when the orchestrator recorded such a rejection
# on the last attempt (validation_failures), so the code is never a free pass.
PRE_EXECUTION_CODES = {"VALIDATION_FAILED"}
TRANSIENT_REPLAY_ERROR_CODES = frozenset({
    "EXECUTION_TIMEOUT",
    "EXECUTION_UNCERTAIN",
    "EXECUTION_LAYER_ERROR",
    "EXECUTION_UNAVAILABLE",
})


class IdenticalReplayError(RuntimeError):
    """A duplicate graph was rejected before execution and must not queue confirmation."""


def _stated(value):
    """Evidence text, or a non-empty object/list. Models write readback as the node log they read
    ({"completed_nodes": [...], "failed_node": ...}); refusing that as "incomplete" turned 4 of 5
    automatic repairs on the 2026-11-08 bench into a confirmation round trip (findings H13)."""
    if isinstance(value,str):
        return bool(value.strip())
    return isinstance(value,(dict,list)) and bool(value)


def admit(chain,graph,evidence):
    design,representation=graph_fingerprints(graph)
    if not chain:
        # Evidence for a graph that never executed (it failed validation) has nothing to repair:
        # this is simply the first execution (2026-11-01: it used to stop for a confirmation).
        return design,representation
    if not chain.get("attempts"):
        raise RuntimeError("REPAIR_INCOMPLETE_CHAIN: 上次执行账本不完整，需用户确认后开始新执行")
    last=chain["attempts"][-1]
    if last.get("recovery_status") != "discarded":
        raise RuntimeError("REPAIR_RECOVERY_UNVERIFIED: 上次执行或恢复未验证，新建文档可能未关闭")
    if len(chain["attempts"])>=3:
        raise RuntimeError("REPAIR_LIMIT_REACHED: 已自动修复 2 次仍失败")
    previous=chain.get("design_contract")
    if previous is None:
        raise RuntimeError("REPAIR_LEGACY_CONTRACT: 上次为旧版恢复账本，需确认后采用新规则")
    current=design_contract(graph)
    if last.get("error_code")=="PLAN_MISMATCH":
        # The graph did not build the approved plan, so its fix changes dimensions or features by
        # definition. What the user approved is graph.expect; that stays locked instead.
        if not dimensions_equal(previous.get("expect"),current.get("expect")):
            raise RuntimeError("REPAIR_DESIGN_CHANGED: 批准的计划 expect 有改动：%s→%s"
                               % (previous.get("expect"),current.get("expect")))
    elif not dimensions_equal(previous,current):
        raise RuntimeError("REPAIR_DESIGN_CHANGED: "+design_change_description(previous,current))
    replayed_before = any(a.get("representation") == representation for a in chain["attempts"])
    transient_replay = (last.get("representation") == representation
                        and last.get("error_code") in TRANSIENT_REPLAY_ERROR_CODES)
    if replayed_before and not transient_replay:
        # zhijia_2_25 2026-11-09: an unchanged graph after an extrude failure; the model read the
        # confirmation as "disabled" and stopped. The reason now says what to do instead.
        raise IdenticalReplayError(
            "REPAIR_IDENTICAL_REPLAY: 上次错误 %s 不属于可原样重试的偶发错误码 %s；"
            "原样重放不会执行，也不会创建待确认操作。先改失败节点，带 repair_evidence_json 重新提交。"
            % (last.get("error_code"), ", ".join(sorted(TRANSIENT_REPLAY_ERROR_CODES)))
        )
    citable={last.get("error_code")} | (PRE_EXECUTION_CODES if last.get("validation_failures") else set())
    if (not isinstance(evidence.get("error_code"),str) or evidence["error_code"] not in citable
            or not all(_stated(evidence.get(k)) for k in ("cause","readback","change"))):
        raise RuntimeError("REPAIR_EVIDENCE_REQUIRED: 修复证据须完整且对应上次错误")
    digest=payload_hash(evidence)
    if any(a.get("evidence_hash")==digest for a in chain["attempts"]):
        raise RuntimeError("REPAIR_NEW_EVIDENCE_REQUIRED: 第二次修复需要新的证据")
    return design,representation
