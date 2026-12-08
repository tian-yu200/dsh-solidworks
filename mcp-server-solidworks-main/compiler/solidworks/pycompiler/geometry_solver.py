"""Deterministic 2D/3D analytical geometry solvers and pre-COM validators for pycompiler.

Pure Python + stdlib ``math`` only (zero external dependencies, zero SolidWorks COM calls).
Offloads error-prone analytical geometry calculation and 3D loft guide/profile intersection
checking from the LLM planner into deterministic machine-precision math:

  A. Radius-parameterized arc center solver:
     ``solve_arc_center(x1, y1, x2, y2, radius, dir=1, large_arc=False) -> (cx, cy)``
  B. Analytical 2D tangent & 3-point arc solvers:
     ``solve_arc_through_3_points(p1, p2, p3)``
     ``solve_tangent_arc_between_circles(c1, r1, c2, r2, radius, *, mode="external", side=1)``
     ``solve_tangent_line_between_circles(c1, r1, c2, r2, *, internal=False, side=1)``
  C. Pre-COM loft guide-to-profile 3D intersection validator:
     ``check_loft_guide_intersections(nodes, tol=2.5e-4) -> list[str]``
  D. Pre-COM analytical envelope estimator & non-overlapping dry-run diagnostics:
     ``estimate_graph_envelope_mm(graph) -> dict | None``
     ``check_graph_dry_run(graph) -> dict``
"""
import math

# Default tolerances (SI metres)
LOFT_GUIDE_INTERSECTION_TOL = 2.5e-4   # 0.25 mm — guide curve must pierce each profile contour
ARC_CHORD_TOL = 1e-9                   # 1 nm — chord <= 2*R boundary tolerance
DEGENERATE_TOL = 1e-12                 # coincident point / zero-length guard
DRY_RUN_GAP_TOL = 1e-4                 # 0.1 mm — matches CONTOUR_WELD_TOL

# Canonical right-handed datum frames: datum -> (normal, xdir/u_axis, ydir/v_axis).
# Matches ir_schema.canonical_sketch_frame and feature-graph.schema.json reference_model.datum_frame.
_CANONICAL_DATUM_AXES = {
    "front": ((0.0, 0.0, 1.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0)),
    "top":   ((0.0, 1.0, 0.0), (1.0, 0.0, 0.0), (0.0, 0.0, -1.0)),
    "right": ((1.0, 0.0, 0.0), (0.0, 0.0, -1.0), (0.0, 1.0, 0.0)),
}

_ASSEMBLY_TYPES = frozenset(("component", "mate"))


# ------------------------------------------------------------------ numeric & vector helpers

def _is_finite_number(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and (not isinstance(value, float) or math.isfinite(value)))


def _require_finite(value, name):
    if not _is_finite_number(value):
        raise ValueError("%s must be a finite number (got %r)." % (name, value))
    try:
        out = float(value)
    except OverflowError as ex:
        raise ValueError("%s overflows float range (got %r)." % (name, value)) from ex
    if not math.isfinite(out):
        raise ValueError("%s must be finite (got %r)." % (name, value))
    return out


def _require_positive(value, name):
    out = _require_finite(value, name)
    if out <= 0.0:
        raise ValueError("%s must be > 0 (got %g)." % (name, out))
    return out


def _require_point2(pt, name):
    if not isinstance(pt, (list, tuple)) or len(pt) != 2:
        raise ValueError("%s must be a 2D point (x, y) (got %r)." % (name, pt))
    return (_require_finite(pt[0], "%s[0]" % name), _require_finite(pt[1], "%s[1]" % name))


def _require_sign(value, name):
    if isinstance(value, bool) or value not in (1, -1):
        raise ValueError("%s must be 1 or -1 (got %r)." % (name, value))
    return int(value)


def _dot3(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _sub3(a, b):
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _add3(a, b):
    return (a[0] + b[0], a[1] + b[1], a[2] + b[2])


def _scale3(a, s):
    return (a[0] * s, a[1] * s, a[2] * s)


def _cross3(a, b):
    return (a[1] * b[2] - a[2] * b[1],
            a[2] * b[0] - a[0] * b[2],
            a[0] * b[1] - a[1] * b[0])


def _norm3(a):
    return math.sqrt(a[0] * a[0] + a[1] * a[1] + a[2] * a[2])


def _dist3(a, b):
    return math.sqrt((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2)


def _dist3_sq(a, b):
    dx = a[0] - b[0]
    dy = a[1] - b[1]
    dz = a[2] - b[2]
    return dx * dx + dy * dy + dz * dz


# -------------------------------------------------- A. Radius-parameterized arc center solver

def solve_arc_center(x1, y1, x2, y2, radius, dir=1, large_arc=False):
    """Solve exact circle center ``(cx, cy)`` for an arc from ``(x1, y1)`` to ``(x2, y2)``.

    Parameters:
      x1, y1, x2, y2: start and end coordinates (SI metres).
      radius: positive circle radius (metres).
      dir: ``1`` for CCW sweep from start to end, ``-1`` for CW sweep.
      large_arc: ``False`` (default) for minor arc (<= 180 deg), ``True`` for major arc (> 180 deg).

    Returns ``(cx, cy)`` to machine precision (< 1e-12 m). Raises ``ValueError`` with an
    actionable message when endpoints coincide or ``chord > 2*radius + 1e-9``.
    """
    x1 = _require_finite(x1, "x1")
    y1 = _require_finite(y1, "y1")
    x2 = _require_finite(x2, "x2")
    y2 = _require_finite(y2, "y2")
    r = _require_positive(radius, "radius")
    direction = _require_sign(dir, "dir")
    if not isinstance(large_arc, bool):
        raise ValueError("large_arc must be a boolean (got %r)." % (large_arc,))

    dx = x2 - x1
    dy = y2 - y1
    chord = math.hypot(dx, dy)
    if chord <= DEGENERATE_TOL:
        raise ValueError(
            "arc endpoints (%.6g, %.6g) and (%.6g, %.6g) coincide (chord %.3g m) — "
            "cannot determine a unique circle center from endpoints and radius."
            % (x1, y1, x2, y2, chord)
        )
    if chord > 2.0 * r + ARC_CHORD_TOL:
        raise ValueError(
            "arc chord %.4f mm exceeds diameter 2*R = %.4f mm (radius = %.4f mm) — "
            "increase radius to at least %.4f mm or move endpoints closer."
            % (chord * 1000.0, 2.0 * r * 1000.0, r * 1000.0, 0.5 * chord * 1000.0)
        )

    half = 0.5 * chord
    # Semicircle boundary (within ARC_CHORD_TOL) clamps smoothly to offset = 0.
    offset = math.sqrt(max(0.0, r * r - half * half))
    mx = 0.5 * (x1 + x2)
    my = 0.5 * (y1 + y2)
    # Unit left-normal to P1 -> P2.
    nx = -dy / chord
    ny = dx / chord
    # CCW minor arc center sits left of P1->P2 (+1); CW minor sits right (-1); large_arc flips side.
    side = -direction if large_arc else direction
    cx = mx + side * offset * nx
    cy = my + side * offset * ny
    return (cx, cy)


# -------------------------------------------------- B. Analytical 2D tangent & 3-point solvers

def solve_arc_through_3_points(p1, p2, p3):
    """Solve exact circular arc starting at ``p1``, passing through ``p2``, ending at ``p3``.

    Returns ``{"cx", "cy", "x1", "y1", "x2", "y2", "dir", "radius"}`` where ``(x1, y1) = p1``,
    ``(x2, y2) = p3``, and ``dir`` is ``1`` (CCW) or ``-1`` (CW) so sweeping from ``p1`` to ``p3``
    passes through ``p2``. Raises ``ValueError`` for coincident or collinear points.
    """
    x1, y1 = _require_point2(p1, "p1")
    x2, y2 = _require_point2(p2, "p2")
    x3, y3 = _require_point2(p3, "p3")

    d12 = math.hypot(x2 - x1, y2 - y1)
    d23 = math.hypot(x3 - x2, y3 - y2)
    d13 = math.hypot(x3 - x1, y3 - y1)
    if min(d12, d23, d13) <= DEGENERATE_TOL:
        raise ValueError(
            "3-point arc requires three distinct points — got p1=(%.6g, %.6g), "
            "p2=(%.6g, %.6g), p3=(%.6g, %.6g)."
            % (x1, y1, x2, y2, x3, y3)
        )

    # Shift to p1 as origin for numerical stability (avoids catastrophic cancellation).
    ax, ay = x2 - x1, y2 - y1
    bx, by = x3 - x1, y3 - y1
    det = ax * by - ay * bx
    if abs(det) <= DEGENERATE_TOL * max(d12 * d13, DEGENERATE_TOL):
        raise ValueError(
            "3-point arc points (%.6g, %.6g), (%.6g, %.6g), (%.6g, %.6g) are collinear — "
            "use a line primitive instead of an arc."
            % (x1, y1, x2, y2, x3, y3)
        )

    d2 = 2.0 * det
    a2 = ax * ax + ay * ay
    b2 = bx * bx + by * by
    ux = (by * a2 - ay * b2) / d2
    uy = (ax * b2 - bx * a2) / d2
    cx = x1 + ux
    cy = y1 + uy
    radius = math.hypot(ux, uy)
    # On any circle, p1 -> p2 -> p3 is positively oriented iff sweeping CCW from p1 hits p2 before p3.
    direction = 1 if det > 0.0 else -1
    return {
        "cx": cx,
        "cy": cy,
        "x1": x1,
        "y1": y1,
        "x2": x3,
        "y2": y3,
        "dir": direction,
        "radius": radius,
    }


def solve_tangent_arc_between_circles(c1, r1, c2, r2, radius, *, mode="external", side=1):
    """Solve exact connecting arc of ``radius`` tangent to circles ``(c1, r1)`` and ``(c2, r2)``.

    Parameters:
      c1, r1: center ``(x, y)`` and positive radius of the first circle.
      c2, r2: center ``(x, y)`` and positive radius of the second circle.
      radius: positive radius of the bridging tangent arc.
      mode:
        - ``"external"``: arc is externally tangent to both circles (concave waist/fillet blend).
        - ``"internal"``: arc encloses and is internally tangent to both circles (convex outer arc).
      side: ``1`` (arc on the left/+normal side of ``c1 -> c2``) or ``-1`` (right/-normal side).
            As ``radius -> inf``, both modes with ``side=s`` converge to the common external
            tangent line with the same ``side=s``.

    Returns ``{"cx", "cy", "x1", "y1", "x2", "y2", "dir"}`` ready for an IR ``arc`` primitive.
    """
    c1x, c1y = _require_point2(c1, "c1")
    c2x, c2y = _require_point2(c2, "c2")
    r1 = _require_positive(r1, "r1")
    r2 = _require_positive(r2, "r2")
    r = _require_positive(radius, "radius")
    side = _require_sign(side, "side")
    if mode not in ("external", "internal"):
        raise ValueError("mode must be 'external' or 'internal' (got %r)." % (mode,))

    dx = c2x - c1x
    dy = c2y - c1y
    d = math.hypot(dx, dy)
    if d <= DEGENERATE_TOL:
        raise ValueError(
            "circles at (%.6g, %.6g) and (%.6g, %.6g) are concentric — "
            "cannot solve a unique tangent arc between them."
            % (c1x, c1y, c2x, c2y)
        )

    if mode == "external":
        big_r1 = r1 + r
        big_r2 = r2 + r
        touch_sign = 1.0    # tangent point lies toward the blend center
        center_side = side  # center on +side puts the concave blend arc on +side
    else:
        if r <= max(r1, r2) + DEGENERATE_TOL:
            raise ValueError(
                "internal tangent arc radius %.4f mm must exceed both circle radii "
                "(max(r1, r2) = %.4f mm)."
                % (r * 1000.0, max(r1, r2) * 1000.0)
            )
        big_r1 = r - r1
        big_r2 = r - r2
        touch_sign = -1.0    # tangent point lies opposite the blend center
        center_side = -side  # center on -side puts the enclosing convex arc on +side

    if d > big_r1 + big_r2 + ARC_CHORD_TOL:
        if mode == "external":
            min_r = 0.5 * (d - r1 - r2)
        else:
            min_r = 0.5 * (d + r1 + r2)
        raise ValueError(
            "no %s tangent arc of radius %.4f mm bridges circles %.4f mm apart "
            "(r1=%.4f mm, r2=%.4f mm) — minimum radius is %.4f mm."
            % (mode, r * 1000.0, d * 1000.0, r1 * 1000.0, r2 * 1000.0, min_r * 1000.0)
        )
    if d < abs(big_r1 - big_r2) - ARC_CHORD_TOL:
        raise ValueError(
            "no %s tangent arc exists because one circle lies inside the other "
            "(center distance %.4f mm < |r1 - r2| = %.4f mm)."
            % (mode, d * 1000.0, abs(r1 - r2) * 1000.0)
        )

    ux, uy = dx / d, dy / d
    nx, ny = -uy, ux
    along = (big_r1 * big_r1 - big_r2 * big_r2 + d * d) / (2.0 * d)
    h = math.sqrt(max(0.0, big_r1 * big_r1 - along * along))
    cx = c1x + along * ux + center_side * h * nx
    cy = c1y + along * uy + center_side * h * ny

    d1 = math.hypot(cx - c1x, cy - c1y)
    d2 = math.hypot(cx - c2x, cy - c2y)
    if d1 <= DEGENERATE_TOL or d2 <= DEGENERATE_TOL:
        raise ValueError("degenerate tangent arc center coincides with a circle center.")
    x1 = c1x + touch_sign * r1 * (cx - c1x) / d1
    y1 = c1y + touch_sign * r1 * (cy - c1y) / d1
    x2 = c2x + touch_sign * r2 * (cx - c2x) / d2
    y2 = c2y + touch_sign * r2 * (cy - c2y) / d2

    # Minor arc from T1 to T2 always sweeps in center_side (+1 CCW for external side=+1,
    # -1 CW for internal side=+1).
    direction = int(center_side)
    return {
        "cx": cx,
        "cy": cy,
        "x1": x1,
        "y1": y1,
        "x2": x2,
        "y2": y2,
        "dir": direction,
    }


def solve_tangent_line_between_circles(c1, r1, c2, r2, *, internal=False, side=1):
    """Solve exact common external or internal tangent line between circles ``(c1, r1)`` and ``(c2, r2)``.

    Parameters:
      c1, r1: center ``(x, y)`` and positive radius of the first circle.
      c2, r2: center ``(x, y)`` and positive radius of the second circle.
      internal: ``False`` for common external tangent (circles on same side of line),
                ``True`` for common internal/crossed tangent (circles on opposite sides).
      side: ``1`` (tangent point on circle 1 lies on left/+normal side of ``c1 -> c2``) or ``-1``.

    Returns ``{"x1", "y1", "x2", "y2"}`` ready for an IR ``line`` primitive.
    """
    c1x, c1y = _require_point2(c1, "c1")
    c2x, c2y = _require_point2(c2, "c2")
    r1 = _require_positive(r1, "r1")
    r2 = _require_positive(r2, "r2")
    if not isinstance(internal, bool):
        raise ValueError("internal must be a boolean (got %r)." % (internal,))
    side = _require_sign(side, "side")

    dx = c2x - c1x
    dy = c2y - c1y
    d = math.hypot(dx, dy)
    if d <= DEGENERATE_TOL:
        raise ValueError(
            "circles at (%.6g, %.6g) and (%.6g, %.6g) are concentric — "
            "no common tangent line exists."
            % (c1x, c1y, c2x, c2y)
        )

    ux, uy = dx / d, dy / d
    nx, ny = -uy, ux

    if not internal:
        if d <= abs(r1 - r2) + DEGENERATE_TOL:
            raise ValueError(
                "no external common tangent segment exists (center distance %.4f mm <= "
                "|r1 - r2| = %.4f mm; one circle contains or is internally tangent to the other)."
                % (d * 1000.0, abs(r1 - r2) * 1000.0)
            )
        cos_a = (r1 - r2) / d
        sin_a = math.sqrt(max(0.0, 1.0 - cos_a * cos_a))
        mx = cos_a * ux + side * sin_a * nx
        my = cos_a * uy + side * sin_a * ny
        x1, y1 = c1x + r1 * mx, c1y + r1 * my
        x2, y2 = c2x + r2 * mx, c2y + r2 * my
    else:
        if d <= r1 + r2 + DEGENERATE_TOL:
            raise ValueError(
                "no internal common tangent segment exists (center distance %.4f mm <= "
                "r1 + r2 = %.4f mm; circles overlap or touch externally)."
                % (d * 1000.0, (r1 + r2) * 1000.0)
            )
        cos_a = (r1 + r2) / d
        sin_a = math.sqrt(max(0.0, 1.0 - cos_a * cos_a))
        mx = cos_a * ux + side * sin_a * nx
        my = cos_a * uy + side * sin_a * ny
        x1, y1 = c1x + r1 * mx, c1y + r1 * my
        x2, y2 = c2x - r2 * mx, c2y - r2 * my

    return {"x1": x1, "y1": y1, "x2": x2, "y2": y2}


# ---------------------------------------------------- 3D frames & curve sampling helpers

def resolve_sketch_frame(node):
    """Resolve a sketch node's 3D world-space plane frame ``(origin, u_axis, v_axis, normal)``.

    Uses explicit ``node["frame"]`` when valid; otherwise uses canonical ``ref.datum`` +
    ``ref.offset``. Returns ``None`` when the sketch relies on a live ``ref.face`` anchor
    (unknown at plan time) or has an invalid frame/ref.
    """
    if not isinstance(node, dict):
        return None
    frame = node.get("frame")
    if frame is not None:
        if not isinstance(frame, dict):
            return None
        try:
            o = tuple(_require_finite(c, "origin") for c in frame["origin"])
            u = tuple(_require_finite(c, "xdir") for c in frame["xdir"])
            v = tuple(_require_finite(c, "ydir") for c in frame["ydir"])
        except (KeyError, TypeError, ValueError):
            return None
        if len(o) != 3 or len(u) != 3 or len(v) != 3:
            return None
        nu, nv = _norm3(u), _norm3(v)
        if abs(nu - 1.0) > 1e-6 or abs(nv - 1.0) > 1e-6 or abs(_dot3(u, v)) > 1e-6:
            return None
        n = _cross3(u, v)
        nn = _norm3(n)
        if nn <= 1e-9:
            return None
        return (o, u, v, _scale3(n, 1.0 / nn))

    ref = node.get("ref")
    if ref is None:
        ref = {}
    if not isinstance(ref, dict):
        return None
    if ref.get("face") is not None:
        return None
    datum = ref.get("datum", "top")
    axes = _CANONICAL_DATUM_AXES.get(datum)
    if axes is None:
        return None
    raw_offset = ref.get("offset", 0.0)
    if raw_offset is None:
        offset = 0.0
    elif _is_finite_number(raw_offset):
        try:
            offset = float(raw_offset)
        except OverflowError:
            return None
    else:
        return None
    normal, u_axis, v_axis = axes
    origin = _scale3(normal, offset)
    return (origin, u_axis, v_axis, normal)


def _to_world(pt2, frame):
    origin, u_axis, v_axis, _normal = frame
    u, v = pt2
    return (
        origin[0] + u * u_axis[0] + v * v_axis[0],
        origin[1] + u * u_axis[1] + v * v_axis[1],
        origin[2] + u * u_axis[2] + v * v_axis[2],
    )


def _project_to_frame(pt3, frame):
    """Project a 3D world point into ``frame`` returning ``(u, v, w_normal_offset)``."""
    origin, u_axis, v_axis, normal = frame
    rel = _sub3(pt3, origin)
    return (_dot3(rel, u_axis), _dot3(rel, v_axis), _dot3(rel, normal))


def _resolve_arc_dict(prim):
    """Return a canonical center-form arc dict if ``prim`` uses radius or 3-point mode, else ``prim``."""
    if not isinstance(prim, dict) or prim.get("kind") != "arc":
        return prim
    has_center = prim.get("cx") is not None or prim.get("cy") is not None
    has_radius = prim.get("radius") is not None
    has_mid = prim.get("xm") is not None or prim.get("ym") is not None
    if has_center:
        return prim
    if has_radius and not has_mid:
        cx, cy = solve_arc_center(
            prim.get("x1"), prim.get("y1"), prim.get("x2"), prim.get("y2"),
            prim.get("radius"), dir=prim.get("dir", 1),
            large_arc=prim.get("large_arc", False),
        )
        out = {
            "kind": "arc", "cx": cx, "cy": cy,
            "x1": float(prim["x1"]), "y1": float(prim["y1"]),
            "x2": float(prim["x2"]), "y2": float(prim["y2"]),
            "dir": int(prim["dir"]),
        }
        if prim.get("construction") is True:
            out["construction"] = True
        return out
    if has_mid and not has_radius:
        solved = solve_arc_through_3_points(
            (prim.get("x1"), prim.get("y1")),
            (prim.get("xm"), prim.get("ym")),
            (prim.get("x2"), prim.get("y2")),
        )
        out = {
            "kind": "arc",
            "cx": solved["cx"], "cy": solved["cy"],
            "x1": solved["x1"], "y1": solved["y1"],
            "x2": solved["x2"], "y2": solved["y2"],
            "dir": solved["dir"],
        }
        if prim.get("construction") is True:
            out["construction"] = True
        return out
    return prim


def _prepare_profile(profile):
    """Resolve radius/3-point arcs and sketch fillets in ``profile`` without mutating it.

    Returns ``(resolved_list, ok)``. If resolution fails (already reported by sketch validation),
    returns ``([], False)``.
    """
    if not isinstance(profile, list):
        return ([], False)
    if any(isinstance(p, dict) and p.get("kind") == "fillet" for p in profile):
        try:
            from . import contours  # local import keeps geometry_solver standalone at import time
            resolved, problems = contours.resolve_fillets(profile)
            return ([], False) if problems else (resolved, True)
        except Exception:
            return ([], False)
    resolved = []
    for prim in profile:
        if isinstance(prim, dict) and prim.get("kind") == "arc":
            try:
                resolved.append(_resolve_arc_dict(prim))
            except ValueError:
                return ([], False)
        else:
            resolved.append(prim)
    return (resolved, True)


def _solve_natural_cubic_1d(ts, ys):
    """Natural cubic spline second derivatives ``M[0..n-1]`` via the Thomas algorithm."""
    n = len(ts)
    if n <= 2:
        return [0.0] * n
    hs = [ts[i + 1] - ts[i] for i in range(n - 1)]
    m_size = n - 2
    sub = [0.0] * m_size
    diag = [0.0] * m_size
    sup = [0.0] * m_size
    rhs = [0.0] * m_size
    for k in range(m_size):
        i = k + 1
        h_prev, h_next = hs[i - 1], hs[i]
        sub[k] = h_prev
        diag[k] = 2.0 * (h_prev + h_next)
        sup[k] = h_next
        rhs[k] = 6.0 * ((ys[i + 1] - ys[i]) / h_next - (ys[i] - ys[i - 1]) / h_prev)

    # Forward sweep (strictly diagonally dominant -> always non-zero pivot)
    for k in range(1, m_size):
        factor = sub[k] / diag[k - 1]
        diag[k] -= factor * sup[k - 1]
        rhs[k] -= factor * rhs[k - 1]

    inner = [0.0] * m_size
    inner[-1] = rhs[-1] / diag[-1]
    for k in range(m_size - 2, -1, -1):
        inner[k] = (rhs[k] - sup[k] * inner[k + 1]) / diag[k]
    return [0.0] + inner + [0.0]


def _sample_spline_2d(pts, samples_per_span=24):
    """Chord-length natural cubic spline interpolating every through-point ``pts``."""
    clean = []
    for pt in pts:
        if not clean or math.hypot(pt[0] - clean[-1][0], pt[1] - clean[-1][1]) > DEGENERATE_TOL:
            clean.append(pt)
    if len(clean) <= 2:
        return clean
    ts = [0.0]
    for i in range(1, len(clean)):
        ts.append(ts[-1] + math.hypot(clean[i][0] - clean[i - 1][0],
                                      clean[i][1] - clean[i - 1][1]))
    xs = [p[0] for p in clean]
    ys = [p[1] for p in clean]
    mx = _solve_natural_cubic_1d(ts, xs)
    my = _solve_natural_cubic_1d(ts, ys)
    out = [clean[0]]
    for i in range(len(clean) - 1):
        h = ts[i + 1] - ts[i]
        if h <= DEGENERATE_TOL:
            continue
        for step in range(1, samples_per_span + 1):
            if step == samples_per_span:
                out.append(clean[i + 1])
                continue
            dt = h * step / samples_per_span
            a = (h - dt) / h
            b = dt / h
            h2_6 = (h * h) / 6.0
            px = a * xs[i] + b * xs[i + 1] + ((a * a * a - a) * mx[i] + (b * b * b - b) * mx[i + 1]) * h2_6
            py = a * ys[i] + b * ys[i + 1] + ((a * a * a - a) * my[i] + (b * b * b - b) * my[i + 1]) * h2_6
            out.append((px, py))
    return out


def _arc_sweep_info(prim):
    """Return ``(cx, cy, x1, y1, x2, y2, r1, r2, a1, sweep)`` or ``None``."""
    keys = ("cx", "cy", "x1", "y1", "x2", "y2")
    vals = []
    for k in keys:
        v = prim.get(k)
        if not _is_finite_number(v):
            return None
        try:
            vals.append(float(v))
        except OverflowError:
            return None
    d = prim.get("dir")
    if isinstance(d, bool) or d not in (1, -1):
        return None
    cx, cy, x1, y1, x2, y2 = vals
    r1 = math.hypot(x1 - cx, y1 - cy)
    r2 = math.hypot(x2 - cx, y2 - cy)
    if r1 <= DEGENERATE_TOL and r2 <= DEGENERATE_TOL:
        return None
    a1 = math.atan2(y1 - cy, x1 - cx)
    a2 = math.atan2(y2 - cy, x2 - cx)
    if d > 0:
        sweep = (a2 - a1) % (2.0 * math.pi)
        if sweep <= DEGENERATE_TOL and math.hypot(x2 - x1, y2 - y1) <= DEGENERATE_TOL:
            sweep = 2.0 * math.pi
    else:
        sweep = -((a1 - a2) % (2.0 * math.pi))
        if abs(sweep) <= DEGENERATE_TOL and math.hypot(x2 - x1, y2 - y1) <= DEGENERATE_TOL:
            sweep = -2.0 * math.pi
    return (cx, cy, x1, y1, x2, y2, r1, r2, a1, sweep)


def _adaptive_arc_steps(radius, sweep_abs, sagitta_tol=1e-5, min_steps=48, max_steps=360):
    if radius <= sagitta_tol or sweep_abs <= 1e-9:
        return min_steps
    cos_half = max(-1.0, min(1.0, 1.0 - sagitta_tol / radius))
    half_angle = math.acos(cos_half)
    if half_angle <= 1e-6:
        return max_steps
    steps = int(math.ceil(sweep_abs / (2.0 * half_angle)))
    return max(min_steps, min(max_steps, steps))


def _sample_primitive_2d(prim):
    """Sample one non-construction profile primitive into a 2D polyline ``[(u, v), ...]``.

    Closed primitives close back onto their start vertex (``pts[-1] == pts[0]``).
    Returns ``[]`` for construction or malformed primitives.
    """
    if not isinstance(prim, dict) or prim.get("construction") is True:
        return []
    kind = prim.get("kind")

    if kind == "line":
        vals = [prim.get(k) for k in ("x1", "y1", "x2", "y2")]
        if not all(_is_finite_number(v) for v in vals):
            return []
        return [(float(vals[0]), float(vals[1])), (float(vals[2]), float(vals[3]))]

    if kind == "arc":
        info = _arc_sweep_info(prim)
        if info is None:
            return []
        cx, cy, x1, y1, x2, y2, r1, r2, a1, sweep = info
        steps = _adaptive_arc_steps(max(r1, r2), abs(sweep), sagitta_tol=1e-5, min_steps=48, max_steps=360)
        pts = [(x1, y1)]
        for i in range(1, steps):
            frac = i / steps
            ang = a1 + sweep * frac
            # Linearly interpolate r1 -> r2: exact circle when r1 == r2, and still honors both
            # declared endpoints (x1, y1) / (x2, y2) when a hand-authored guide arc has slight drift.
            rad = r1 + (r2 - r1) * frac
            pts.append((cx + rad * math.cos(ang), cy + rad * math.sin(ang)))
        pts.append((x2, y2))
        return pts

    if kind == "circle":
        dia = prim.get("diameter")
        if not _is_finite_number(dia) or float(dia) <= 0.0:
            return []
        cx = float(prim.get("cx") or 0.0) if _is_finite_number(prim.get("cx") or 0.0) else None
        cy = float(prim.get("cy") or 0.0) if _is_finite_number(prim.get("cy") or 0.0) else None
        if cx is None or cy is None:
            return []
        r = 0.5 * float(dia)
        steps = _adaptive_arc_steps(r, 2.0 * math.pi, sagitta_tol=1e-5, min_steps=144, max_steps=720)
        # Ensure multiple of 4 so cardinal extremes (cx +/- r, cy +/- r) are exact vertices.
        steps = ((steps + 3) // 4) * 4
        pts = [(cx + r * math.cos(2.0 * math.pi * i / steps),
                cy + r * math.sin(2.0 * math.pi * i / steps)) for i in range(steps)]
        pts.append(pts[0])
        return pts

    if kind == "ellipse":
        vals = [prim.get(k) for k in ("cx", "cy", "x1", "y1", "x2", "y2")]
        if not all(_is_finite_number(v) for v in vals):
            return []
        cx, cy, x1, y1, x2, y2 = (float(v) for v in vals)
        ux, uy = x1 - cx, y1 - cy
        vx, vy = x2 - cx, y2 - cy
        rmax = max(math.hypot(ux, uy), math.hypot(vx, vy))
        steps = _adaptive_arc_steps(rmax, 2.0 * math.pi, sagitta_tol=1e-5, min_steps=144, max_steps=720)
        steps = ((steps + 3) // 4) * 4
        pts = [(cx + ux * math.cos(2.0 * math.pi * i / steps) + vx * math.sin(2.0 * math.pi * i / steps),
                cy + uy * math.cos(2.0 * math.pi * i / steps) + vy * math.sin(2.0 * math.pi * i / steps))
               for i in range(steps)]
        pts.append(pts[0])
        return pts

    if kind == "rectangle":
        w, h = prim.get("width"), prim.get("height")
        if not (_is_finite_number(w) and _is_finite_number(h) and float(w) > 0.0 and float(h) > 0.0):
            return []
        cx = float(prim.get("cx") or 0.0) if _is_finite_number(prim.get("cx") or 0.0) else None
        cy = float(prim.get("cy") or 0.0) if _is_finite_number(prim.get("cy") or 0.0) else None
        if cx is None or cy is None:
            return []
        hw, hh = 0.5 * float(w), 0.5 * float(h)
        return [
            (cx - hw, cy - hh), (cx + hw, cy - hh),
            (cx + hw, cy + hh), (cx - hw, cy + hh),
            (cx - hw, cy - hh),
        ]

    if kind == "rounded_rect":
        w, h, rad = prim.get("width"), prim.get("height"), prim.get("radius")
        if not (_is_finite_number(w) and _is_finite_number(h) and _is_finite_number(rad)):
            return []
        w, h, rad = float(w), float(h), float(rad)
        if w <= 0.0 or h <= 0.0 or rad <= 0.0 or 2.0 * rad >= min(w, h):
            return []
        cx = float(prim.get("cx") or 0.0) if _is_finite_number(prim.get("cx") or 0.0) else None
        cy = float(prim.get("cy") or 0.0) if _is_finite_number(prim.get("cy") or 0.0) else None
        if cx is None or cy is None:
            return []
        hw, hh = 0.5 * w, 0.5 * h
        xl, xr = cx - hw + rad, cx + hw - rad
        yb, yt = cy - hh + rad, cy + hh - rad
        corner = 24
        pts = []
        for ccx, ccy, a0, a1 in (
            (xr, yb, -0.5 * math.pi, 0.0),
            (xr, yt, 0.0, 0.5 * math.pi),
            (xl, yt, 0.5 * math.pi, math.pi),
            (xl, yb, math.pi, 1.5 * math.pi),
        ):
            for i in range(corner + 1):
                ang = a0 + (a1 - a0) * i / corner
                p = (ccx + rad * math.cos(ang), ccy + rad * math.sin(ang))
                if not pts or p != pts[-1]:
                    pts.append(p)
        pts.append(pts[0])
        return pts

    if kind == "slot":
        length, width = prim.get("length"), prim.get("width")
        if not (_is_finite_number(length) and _is_finite_number(width)):
            return []
        length, width = float(length), float(width)
        if length <= width or width <= 0.0:
            return []
        cx = float(prim.get("cx") or 0.0) if _is_finite_number(prim.get("cx") or 0.0) else None
        cy = float(prim.get("cy") or 0.0) if _is_finite_number(prim.get("cy") or 0.0) else None
        angle = float(prim.get("angle") or 0.0) if _is_finite_number(prim.get("angle") or 0.0) else None
        if cx is None or cy is None or angle is None:
            return []
        rad = 0.5 * width
        half = 0.5 * (length - width)
        caps = 48
        local = []
        for ccx, a0, a1 in (
            (half, -0.5 * math.pi, 0.5 * math.pi),
            (-half, 0.5 * math.pi, 1.5 * math.pi),
        ):
            for i in range(caps + 1):
                ang = a0 + (a1 - a0) * i / caps
                p = (ccx + rad * math.cos(ang), rad * math.sin(ang))
                if not local or p != local[-1]:
                    local.append(p)
        cos_t, sin_t = math.cos(angle), math.sin(angle)
        pts = [(cx + x * cos_t - y * sin_t, cy + x * sin_t + y * cos_t) for x, y in local]
        pts.append(pts[0])
        return pts

    if kind == "spline":
        raw = prim.get("points")
        if not (isinstance(raw, list) and len(raw) >= 4 and len(raw) % 2 == 0
                and all(_is_finite_number(v) for v in raw)):
            return []
        ctrl = [(float(raw[i]), float(raw[i + 1])) for i in range(0, len(raw), 2)]
        return _sample_spline_2d(ctrl, samples_per_span=24)

    return []


# ----------------------------------------- 3D distance & plane-intersection geometry primitives

def _closest_point_on_segment_3d(p, a, b):
    """Return ``(dist_sq, closest_point_on_ab)``."""
    ab = _sub3(b, a)
    len_sq = _dot3(ab, ab)
    if len_sq <= 1e-24:
        return (_dist3_sq(p, a), a)
    t = _dot3(_sub3(p, a), ab) / len_sq
    t = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
    q = _add3(a, _scale3(ab, t))
    return (_dist3_sq(p, q), q)


def _closest_points_segment_segment_3d(p1, q1, p2, q2):
    """Exact minimum distance between 3D segments ``p1-q1`` and ``p2-q2`` (Ericson 5.1.9).

    Returns ``(dist_sq, closest_on_seg1, closest_on_seg2)``.
    """
    d1 = _sub3(q1, p1)
    d2 = _sub3(q2, p2)
    r = _sub3(p1, p2)
    a = _dot3(d1, d1)
    e = _dot3(d2, d2)
    f = _dot3(d2, r)

    if a <= 1e-24 and e <= 1e-24:
        return (_dist3_sq(p1, p2), p1, p2)
    if a <= 1e-24:
        s = 0.0
        t = max(0.0, min(1.0, f / e))
    else:
        c = _dot3(d1, r)
        if e <= 1e-24:
            t = 0.0
            s = max(0.0, min(1.0, -c / a))
        else:
            b = _dot3(d1, d2)
            denom = a * e - b * b
            if denom != 0.0:
                s = max(0.0, min(1.0, (b * f - c * e) / denom))
            else:
                s = 0.0
            t = (b * s + f) / e
            if t < 0.0:
                t = 0.0
                s = max(0.0, min(1.0, -c / a))
            elif t > 1.0:
                t = 1.0
                s = max(0.0, min(1.0, (b - c) / a))

    c1 = _add3(p1, _scale3(d1, s))
    c2 = _add3(p2, _scale3(d2, t))
    return (_dist3_sq(c1, c2), c1, c2)


def _closest_point_on_ellipse_3d(pt3, prim, profile_frame):
    """Exact closest 3D point on an ellipse primitive (initial grid + Newton refinement)."""
    qu, qv, _qw = _project_to_frame(pt3, profile_frame)
    cx, cy = float(prim["cx"]), float(prim["cy"])
    ux, uy = float(prim["x1"]) - cx, float(prim["y1"]) - cy
    vx, vy = float(prim["x2"]) - cx, float(prim["y2"]) - cy

    def eval_2d(theta):
        ct, st = math.cos(theta), math.sin(theta)
        return (cx + ux * ct + vx * st, cy + uy * ct + vy * st)

    # Coarse grid search over 128 samples guarantees starting in the true basin.
    best_t = 0.0
    best_d2 = float("inf")
    n = 128
    step = 2.0 * math.pi / n
    for i in range(n):
        t = i * step
        ex, ey = eval_2d(t)
        d2 = (ex - qu) ** 2 + (ey - qv) ** 2
        if d2 < best_d2:
            best_d2 = d2
            best_t = t

    # Safeguarded Newton refinement on g(t) = 0.5 * |E(t) - q|^2.
    t = best_t
    for _ in range(8):
        ct, st = math.cos(t), math.sin(t)
        ex = cx + ux * ct + vx * st
        ey = cy + uy * ct + vy * st
        rx, ry = ex - qu, ey - qv
        dx = -ux * st + vx * ct
        dy = -uy * st + vy * ct
        ddx = -(ex - cx)
        ddy = -(ey - cy)
        fp = rx * dx + ry * dy
        fpp = dx * dx + dy * dy + rx * ddx + ry * ddy
        if fpp <= 1e-18:
            break
        dt = -fp / fpp
        if abs(dt) > 0.25:
            dt = 0.25 if dt > 0.0 else -0.25
        cand_t = t + dt
        cex, cey = eval_2d(cand_t)
        cand_d2 = (cex - qu) ** 2 + (cey - qv) ** 2
        if cand_d2 <= best_d2:
            t = cand_t
            best_d2 = cand_d2
            if abs(dt) < 1e-13:
                break
        else:
            break

    p3 = _to_world(eval_2d(t), profile_frame)
    return (_dist3_sq(pt3, p3), p3)


def _closest_point_on_profile_3d(pt3, profile_polylines_3d, profile_prims, profile_frame):
    """Exact closest 3D point on a profile sketch contour to query point ``pt3``."""
    best_d2 = float("inf")
    best_pt = None

    # Analytical shortcuts for circles and ellipses give machine precision at every angle.
    for prim in profile_prims:
        if not isinstance(prim, dict) or prim.get("construction") is True:
            continue
        kind = prim.get("kind")
        if kind == "circle":
            dia = prim.get("diameter")
            if not _is_finite_number(dia) or float(dia) <= 0.0:
                continue
            r = 0.5 * float(dia)
            cx = float(prim.get("cx") or 0.0)
            cy = float(prim.get("cy") or 0.0)
            qu, qv, _qw = _project_to_frame(pt3, profile_frame)
            d = math.hypot(qu - cx, qv - cy)
            if d > DEGENERATE_TOL:
                p2 = (cx + r * (qu - cx) / d, cy + r * (qv - cy) / d)
            else:
                p2 = (cx + r, cy)
            p3 = _to_world(p2, profile_frame)
            d2 = _dist3_sq(pt3, p3)
            if d2 < best_d2:
                best_d2, best_pt = d2, p3
        elif kind == "ellipse":
            vals = [prim.get(k) for k in ("cx", "cy", "x1", "y1", "x2", "y2")]
            if all(_is_finite_number(v) for v in vals):
                d2, p3 = _closest_point_on_ellipse_3d(pt3, prim, profile_frame)
                if d2 < best_d2:
                    best_d2, best_pt = d2, p3

    for poly in profile_polylines_3d:
        for i in range(len(poly) - 1):
            d2, q = _closest_point_on_segment_3d(pt3, poly[i], poly[i + 1])
            if d2 < best_d2:
                best_d2, best_pt = d2, q

    return (best_d2, best_pt)


def _angle_on_arc(theta, a1, sweep, eps=1e-9):
    """Return True if ``theta`` lies on the closed arc sweep ``[a1, a1 + sweep]``."""
    two_pi = 2.0 * math.pi
    if abs(sweep) >= two_pi - eps:
        return True
    if sweep > 0.0:
        phi = (theta - a1) % two_pi
        return phi <= sweep + eps or phi >= two_pi - eps
    phi = (a1 - theta) % two_pi
    return phi <= abs(sweep) + eps or phi >= two_pi - eps


def _guide_plane_hits_3d(guide_prims, guide_polylines_3d, guide_frame, profile_frame):
    """Analytical & polyline 3D intersection points where the guide crosses the profile plane."""
    po, _pu, _pv, pn = profile_frame
    _go, gu, gv, _gn = guide_frame
    hits = []

    # 1. Exact analytical line-plane & circular-arc-plane intersections.
    for prim in guide_prims:
        if not isinstance(prim, dict) or prim.get("construction") is True:
            continue
        kind = prim.get("kind")
        if kind == "line":
            vals = [prim.get(k) for k in ("x1", "y1", "x2", "y2")]
            if not all(_is_finite_number(v) for v in vals):
                continue
            a = _to_world((float(vals[0]), float(vals[1])), guide_frame)
            b = _to_world((float(vals[2]), float(vals[3])), guide_frame)
            da = _dot3(_sub3(a, po), pn)
            db = _dot3(_sub3(b, po), pn)
            if abs(da) <= 1e-12:
                hits.append(a)
            if abs(db) <= 1e-12:
                hits.append(b)
            if (da < 0.0 < db) or (db < 0.0 < da):
                t = -da / (db - da)
                hits.append(_add3(a, _scale3(_sub3(b, a), t)))
        elif kind == "arc":
            info = _arc_sweep_info(prim)
            if info is None:
                continue
            cx, cy, _x1, _y1, _x2, _y2, r1, r2, a1, sweep = info
            if abs(r1 - r2) <= 1e-6:
                r = 0.5 * (r1 + r2)
                c3 = _to_world((cx, cy), guide_frame)
                ca = r * _dot3(gu, pn)
                cb = r * _dot3(gv, pn)
                ck = -_dot3(_sub3(c3, po), pn)
                mag = math.hypot(ca, cb)
                if mag > 1e-12 and abs(ck) <= mag + 1e-9:
                    ratio = max(-1.0, min(1.0, ck / mag))
                    phi = math.atan2(cb, ca)
                    delta = math.acos(ratio)
                    for theta in (phi + delta, phi - delta):
                        if _angle_on_arc(theta, a1, sweep):
                            pt2 = (cx + r * math.cos(theta), cy + r * math.sin(theta))
                            hits.append(_to_world(pt2, guide_frame))

    # 2. Polyline segment crossings (covers splines, drifted arcs, and endpoints).
    for poly in guide_polylines_3d:
        if not poly:
            continue
        hits.append(poly[0])
        if len(poly) > 1:
            hits.append(poly[-1])
        for i in range(len(poly) - 1):
            a, b = poly[i], poly[i + 1]
            da = _dot3(_sub3(a, po), pn)
            db = _dot3(_sub3(b, po), pn)
            if (da <= 0.0 <= db) or (db <= 0.0 <= da):
                denom = db - da
                if abs(denom) > 1e-15:
                    t = max(0.0, min(1.0, -da / denom))
                    hits.append(_add3(a, _scale3(_sub3(b, a), t)))
                else:
                    hits.append(a)
    return hits


def _seg_aabb_dist_sq(box_a, box_b):
    """Squared distance between two 3D AABBs ``(x0, y0, z0, x1, y1, z1)`` (0 if overlapping)."""
    dx = max(0.0, box_a[0] - box_b[3], box_b[0] - box_a[3])
    dy = max(0.0, box_a[1] - box_b[4], box_b[1] - box_a[4])
    dz = max(0.0, box_a[2] - box_b[5], box_b[2] - box_a[5])
    return dx * dx + dy * dy + dz * dz


def _min_distance_guide_to_profile_3d(
    guide_prims, guide_polylines_3d, guide_frame,
    profile_prims, profile_polylines_3d, profile_frame,
    tol,
):
    """Compute ``(min_dist, closest_on_guide_3d, closest_on_profile_3d)``."""
    tol_sq = tol * tol
    best_d2 = float("inf")
    best_g = None
    best_p = None

    # Fast path: analytical plane crossings and guide endpoints hit 95%+ of valid lofts directly.
    hits = _guide_plane_hits_3d(guide_prims, guide_polylines_3d, guide_frame, profile_frame)
    for g_pt in hits:
        d2, p_pt = _closest_point_on_profile_3d(g_pt, profile_polylines_3d, profile_prims, profile_frame)
        if p_pt is not None and d2 < best_d2:
            best_d2, best_g, best_p = d2, g_pt, p_pt
            if best_d2 <= tol_sq:
                return (math.sqrt(best_d2), best_g, best_p)

    # Full path: AABB-pruned exact 3D segment-to-segment minimum distance.
    p_segs = []
    for poly in profile_polylines_3d:
        for i in range(len(poly) - 1):
            a, b = poly[i], poly[i + 1]
            p_segs.append((
                a, b,
                (min(a[0], b[0]), min(a[1], b[1]), min(a[2], b[2]),
                 max(a[0], b[0]), max(a[1], b[1]), max(a[2], b[2])),
            ))

    for poly in guide_polylines_3d:
        for i in range(len(poly) - 1):
            ga, gb = poly[i], poly[i + 1]
            g_box = (min(ga[0], gb[0]), min(ga[1], gb[1]), min(ga[2], gb[2]),
                     max(ga[0], gb[0]), max(ga[1], gb[1]), max(ga[2], gb[2]))
            for pa, pb, p_box in p_segs:
                if _seg_aabb_dist_sq(g_box, p_box) >= best_d2:
                    continue
                d2, cg, cp = _closest_points_segment_segment_3d(ga, gb, pa, pb)
                if d2 < best_d2:
                    best_d2, best_g, best_p = d2, cg, cp

    # Refine against analytical circle/ellipse profile primitives at the winning guide point.
    if best_g is not None:
        d2, p_pt = _closest_point_on_profile_3d(best_g, profile_polylines_3d, profile_prims, profile_frame)
        if p_pt is not None and d2 < best_d2:
            best_d2, best_p = d2, p_pt

    return (math.sqrt(best_d2) if best_g is not None else float("inf"), best_g, best_p)


# ----------------------------------------- C0. Pre-COM projected_curve validator & 3D sampler

def _polyline_crossings_along_axis(polys_3d, axis_hat, t_val, eps=1e-9):
    """Return 3D points on ``polys_3d`` whose projection onto ``axis_hat`` equals ``t_val``."""
    hits = []
    for poly in polys_3d:
        for i in range(len(poly) - 1):
            a, b = poly[i], poly[i + 1]
            ta = _dot3(a, axis_hat) - t_val
            tb = _dot3(b, axis_hat) - t_val
            if abs(ta) <= eps and abs(tb) <= eps:
                hits.append(a)
                hits.append(b)
            elif (ta <= eps and tb >= -eps) or (tb <= eps and ta >= -eps):
                denom = tb - ta
                if abs(denom) > 1e-15:
                    alpha = max(0.0, min(1.0, -ta / denom))
                    hits.append(_add3(a, _scale3(_sub3(b, a), alpha)))
                else:
                    hits.append(a)
    # Deduplicate near-identical points.
    uniq = []
    for pt in hits:
        if not any(_dist3_sq(pt, u) <= 1e-14 for u in uniq):
            uniq.append(pt)
    return uniq


def sample_projected_curve_3d(proj_node, sketches_by_id, samples=64):
    """Analytically sample 3D polylines of a ``sketch_on_sketch`` ``projected_curve`` node.

    Returns ``(polylines_3d, problem_message_or_none)``. Returns ``(None, None)`` when either
    source sketch is hosted on a live face anchor (3D plane unknown at plan time).
    """
    if not isinstance(proj_node, dict):
        return (None, None)
    if proj_node.get("mode", "sketch_on_sketch") != "sketch_on_sketch":
        return (None, None)
    sk_ids = proj_node.get("sketches")
    if not (isinstance(sk_ids, list) and len(sk_ids) == 2):
        return (None, None)
    s1 = sketches_by_id.get(sk_ids[0])
    s2 = sketches_by_id.get(sk_ids[1])
    if s1 is None or s2 is None:
        return (None, None)
    f1 = resolve_sketch_frame(s1)
    f2 = resolve_sketch_frame(s2)
    if f1 is None or f2 is None:
        return (None, None)

    n1, n2 = f1[3], f2[3]
    cross = _cross3(n1, n2)
    cnorm = _norm3(cross)
    if cnorm <= 1e-3:
        return (
            None,
            "sketches '%s' and '%s' lie on parallel planes (|n1 x n2| = %.4g) — "
            "SolidWorks InsertProjectedSketch2 requires two non-parallel sketch planes."
            % (sk_ids[0], sk_ids[1], cnorm),
        )

    d_hat = _scale3(cross, 1.0 / cnorm)
    p1_prims, ok1 = _prepare_profile(s1.get("profile"))
    p2_prims, ok2 = _prepare_profile(s2.get("profile"))
    if not (ok1 and ok2):
        return (None, None)

    polys1 = []
    for prim in p1_prims:
        pts2 = _sample_primitive_2d(prim)
        if len(pts2) >= 2:
            polys1.append([_to_world(pt, f1) for pt in pts2])
    polys2 = []
    for prim in p2_prims:
        pts2 = _sample_primitive_2d(prim)
        if len(pts2) >= 2:
            polys2.append([_to_world(pt, f2) for pt in pts2])
    if not polys1 or not polys2:
        return (None, None)

    t1s = [_dot3(pt, d_hat) for poly in polys1 for pt in poly]
    t2s = [_dot3(pt, d_hat) for poly in polys2 for pt in poly]
    a1, b1 = min(t1s), max(t1s)
    a2, b2 = min(t2s), max(t2s)
    lo = max(a1, a2)
    hi = min(b1, b2)
    if hi < lo - 1e-6:
        gap_mm = (lo - hi) * 1000.0
        return (
            None,
            "sketches '%s' and '%s' do not overlap along the plane intersection axis "
            "([%.2f, %.2f] mm vs [%.2f, %.2f] mm; gap %.2f mm) — their projections cannot intersect."
            % (sk_ids[0], sk_ids[1], a1 * 1000.0, b1 * 1000.0, a2 * 1000.0, b2 * 1000.0, gap_mm),
        )

    # Exact closed-form 3D intersection of projection rays q1 + s*n1 == q2 + u*n2 for shared t = q.d.
    c = _dot3(n1, n2)
    denom = 1.0 - c * c
    if abs(denom) <= 1e-9:
        return (None, None)

    ts = [lo + (hi - lo) * i / max(1, int(samples)) for i in range(max(2, int(samples) + 1))]
    # Include exact endpoints/vertices within [lo, hi] so sharp corners are preserved.
    for tv in t1s + t2s:
        if lo - 1e-9 <= tv <= hi + 1e-9:
            ts.append(max(lo, min(hi, tv)))
    ts.sort()
    dedup_ts = []
    for tv in ts:
        if not dedup_ts or tv - dedup_ts[-1] > 1e-9:
            dedup_ts.append(tv)

    # Build continuous 3D branch polylines by nearest-neighbor chaining across slices.
    branches = []
    for tv in dedup_ts:
        h1 = _polyline_crossings_along_axis(polys1, d_hat, tv)
        h2 = _polyline_crossings_along_axis(polys2, d_hat, tv)
        if not h1 or not h2:
            continue
        slice_pts = []
        for q1 in h1:
            for q2 in h2:
                diff = _sub3(q2, q1)
                rhs1 = _dot3(diff, n1)
                rhs2 = _dot3(diff, n2)
                s = (rhs1 - c * rhs2) / denom
                slice_pts.append(_add3(q1, _scale3(n1, s)))
        if not branches:
            branches = [[pt] for pt in slice_pts]
        elif len(slice_pts) == len(branches):
            # Greedy nearest-point assignment to keep branch continuity.
            used = set()
            for br in branches:
                last = br[-1]
                best_j = None
                best_d2 = float("inf")
                for j, pt in enumerate(slice_pts):
                    if j in used:
                        continue
                    d2 = _dist3_sq(last, pt)
                    if d2 < best_d2:
                        best_d2 = d2
                        best_j = j
                if best_j is not None:
                    used.add(best_j)
                    br.append(slice_pts[best_j])
        else:
            # Multiplicity change (e.g. closed contour meeting open curve): start fresh sub-branches.
            for pt in slice_pts:
                branches.append([pt])

    valid_polys = [br for br in branches if len(br) >= 2]
    return (valid_polys if valid_polys else None, None)


def check_projected_curve_intersections(nodes):
    """Pre-COM validation for ``projected_curve`` (sketch_on_sketch): rejects parallel planes
    and non-overlapping sketch projections along the plane intersection axis."""
    if not isinstance(nodes, list):
        return []
    errors = []
    sketches_by_id = {}
    for pos, node in enumerate(nodes):
        if not isinstance(node, dict):
            continue
        nid = node.get("id")
        ntype = node.get("type")
        if ntype == "sketch" and isinstance(nid, str) and nid:
            sketches_by_id[nid] = node
            continue
        if ntype != "projected_curve":
            continue
        _polys, problem = sample_projected_curve_3d(node, sketches_by_id, samples=16)
        if problem:
            errors.append("nodes[%d] (projected_curve '%s'): %s" % (pos, nid, problem))
    return errors


# ----------------------------------------- C. Pre-COM loft guide-to-profile 3D validator

def check_loft_guide_intersections(nodes, tol=LOFT_GUIDE_INTERSECTION_TOL):
    """Validate that every loft guide curve intersects every loft profile contour in 3D space.

    SolidWorks ``InsertProtrusionBlend2`` / ``InsertCutBlend`` silently returns null whenever any
    guide curve fails to pierce every profile sketch contour. For each ``loft`` node with
    ``guides``, checks every ``(guide, profile)`` pair whose 3D geometry is known at plan time
    (2D sketches on canonical/explicit frames AND ``sketch_on_sketch`` ``projected_curve`` nodes);
    live ``face``-anchored sketches, ``sketch_on_face`` curves, and ``helix`` guides are gracefully
    skipped so valid lofts are never falsely rejected.

    Returns a list of actionable human-readable error strings (``[]`` when valid).
    """
    if not isinstance(nodes, list):
        return []
    tol = float(tol)
    errors = []
    sketches_by_id = {}
    projected_by_id = {}

    for pos, node in enumerate(nodes):
        if not isinstance(node, dict):
            continue
        nid = node.get("id")
        ntype = node.get("type")
        if ntype == "sketch" and isinstance(nid, str) and nid:
            sketches_by_id[nid] = node
            continue
        if ntype == "projected_curve" and isinstance(nid, str) and nid:
            projected_by_id[nid] = node
            continue
        if ntype != "loft":
            continue

        guides = node.get("guides")
        profiles = node.get("profiles")
        if not (isinstance(guides, list) and guides and isinstance(profiles, list) and len(profiles) >= 2):
            continue

        label = "nodes[%d] (loft '%s')" % (pos, nid)
        profile_set = set(p for p in profiles if isinstance(p, str))

        # Pre-sample each known-frame profile sketch once for this loft.
        profile_data = {}
        for pid in profiles:
            if not isinstance(pid, str) or pid not in sketches_by_id:
                continue
            pnode = sketches_by_id[pid]
            pframe = resolve_sketch_frame(pnode)
            if pframe is None:
                continue  # live face anchor — 3D plane unknown at plan time, skip gracefully
            p_prims, ok = _prepare_profile(pnode.get("profile"))
            if not ok:
                continue
            p_polys_3d = []
            for prim in p_prims:
                pts2 = _sample_primitive_2d(prim)
                if len(pts2) >= 2:
                    p_polys_3d.append([_to_world(pt, pframe) for pt in pts2])
            if p_polys_3d:
                profile_data[pid] = (pframe, p_prims, p_polys_3d)

        if not profile_data:
            continue

        seen_guides = set()
        for gid in guides:
            if not isinstance(gid, str) or gid in profile_set or gid in seen_guides:
                continue
            seen_guides.add(gid)

            if gid in projected_by_id:
                g_polys_3d, problem = sample_projected_curve_3d(projected_by_id[gid], sketches_by_id)
                if problem or not g_polys_3d:
                    continue
                # 3D projected curve has no single 2D guide frame — pass a dummy frame for plane hits.
                dummy_frame = ((0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0))
                for pid in profiles:
                    pdata = profile_data.get(pid)
                    if pdata is None:
                        continue
                    pframe, p_prims, p_polys_3d = pdata
                    dist, g_pt, p_pt = _min_distance_guide_to_profile_3d(
                        [], g_polys_3d, dummy_frame,
                        p_prims, p_polys_3d, pframe,
                        tol,
                    )
                    if dist <= tol or g_pt is None or p_pt is None:
                        continue
                    errors.append(
                        "%s: 3D projected_curve guide '%s' misses profile sketch '%s' by %.3f mm "
                        "(tolerance %.2f mm) — every guide curve must pierce every profile contour. "
                        "Closest guide point: 3D (%.6f, %.6f, %.6f) m; closest profile point: "
                        "3D (%.6f, %.6f, %.6f) m."
                        % (
                            label, gid, pid, dist * 1000.0, tol * 1000.0,
                            g_pt[0], g_pt[1], g_pt[2],
                            p_pt[0], p_pt[1], p_pt[2],
                        )
                    )
                continue

            if gid not in sketches_by_id:
                continue
            gnode = sketches_by_id[gid]
            gframe = resolve_sketch_frame(gnode)
            if gframe is None:
                continue  # live face anchor — skip gracefully
            g_prims, ok = _prepare_profile(gnode.get("profile"))
            if not ok:
                continue
            g_polys_3d = []
            for prim in g_prims:
                pts2 = _sample_primitive_2d(prim)
                if len(pts2) >= 2:
                    g_polys_3d.append([_to_world(pt, gframe) for pt in pts2])
            if not g_polys_3d:
                errors.append(
                    "%s: guide sketch '%s' has no non-construction curve entities to guide the loft."
                    % (label, gid)
                )
                continue

            for pid in profiles:
                pdata = profile_data.get(pid)
                if pdata is None:
                    continue
                pframe, p_prims, p_polys_3d = pdata
                dist, g_pt, p_pt = _min_distance_guide_to_profile_3d(
                    g_prims, g_polys_3d, gframe,
                    p_prims, p_polys_3d, pframe,
                    tol,
                )
                if dist <= tol or g_pt is None or p_pt is None:
                    continue

                gu, gv, _gw = _project_to_frame(g_pt, gframe)
                pu, pv, pw = _project_to_frame(p_pt, gframe)
                du, dv = pu - gu, pv - gv
                plane_note = ""
                if abs(pw) > 1e-4:
                    plane_note = (
                        " (out-of-plane offset dw=%+.3f mm from guide sketch plane — "
                        "shift the guide plane offset or choose a profile point on the guide plane)"
                        % (pw * 1000.0,)
                    )
                errors.append(
                    "%s: guide sketch '%s' misses profile sketch '%s' by %.3f mm "
                    "(tolerance %.2f mm) — SolidWorks InsertProtrusionBlend2 returns null unless "
                    "every guide curve pierces every profile contour. Closest guide point: "
                    "3D (%.6f, %.6f, %.6f) m [guide 2D u=%.3f mm, v=%.3f mm]; closest profile point: "
                    "3D (%.6f, %.6f, %.6f) m [guide 2D u=%.3f mm, v=%.3f mm, delta du=%+.3f mm, "
                    "dv=%+.3f mm]%s. Adjust the guide curve to pass through (u=%.6g, v=%.6g) m."
                    % (
                        label, gid, pid, dist * 1000.0, tol * 1000.0,
                        g_pt[0], g_pt[1], g_pt[2], gu * 1000.0, gv * 1000.0,
                        p_pt[0], p_pt[1], p_pt[2], pu * 1000.0, pv * 1000.0,
                        du * 1000.0, dv * 1000.0, plane_note,
                        round(pu, 6), round(pv, 6),
                    )
                )

    return errors


# ------------------------------------ D. Pre-COM analytical envelope & dry-run diagnostics

def _bbox_from_points(points):
    if not points:
        return None
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    zs = [p[2] for p in points]
    return [min(xs), min(ys), min(zs), max(xs), max(ys), max(zs)]


def _bbox_union(a, b):
    if a is None:
        return list(b) if b is not None else None
    if b is None:
        return list(a)
    return [
        min(a[0], b[0]), min(a[1], b[1]), min(a[2], b[2]),
        max(a[3], b[3]), max(a[4], b[4]), max(a[5], b[5]),
    ]


def _bbox_separation(a, b):
    """Per-axis gap (> 0 = disjoint, <= 0 = overlapping) and max gap across X/Y/Z."""
    gaps = [
        max(a[0] - b[3], b[0] - a[3]),
        max(a[1] - b[4], b[1] - a[4]),
        max(a[2] - b[5], b[2] - a[5]),
    ]
    return gaps, max(gaps)


def _sketch_points_2d(sketch_node):
    """Sampled 2D points of all non-construction primitives in a sketch node, or ``None``."""
    prims, ok = _prepare_profile(sketch_node.get("profile"))
    if not ok:
        return None
    pts = []
    for prim in prims:
        pts.extend(_sample_primitive_2d(prim))
    return pts if pts else None


def _box_node_bbox(node):
    """Exact 3D AABB for a canonical ``box`` node, or ``None`` if live-face / malformed."""
    ref = node.get("ref") or {}
    if isinstance(ref, dict) and ref.get("face") is not None:
        return None
    # lower_box sketches directly on the canonical datum plane (offset 0).
    datum = ref.get("datum", "top") if isinstance(ref, dict) else "top"
    axes = _CANONICAL_DATUM_AXES.get(datum)
    if axes is None:
        return None
    w, d, h = node.get("width"), node.get("depth"), node.get("height")
    if not (_is_finite_number(w) and _is_finite_number(d) and _is_finite_number(h)):
        return None
    w, d, h = float(w), float(d), float(h)
    if w <= 0.0 or d <= 0.0 or h <= 0.0:
        return None
    normal, u_axis, v_axis = axes
    hw, hd = 0.5 * w, 0.5 * d
    corners = []
    for su in (-hw, hw):
        for sv in (-hd, hd):
            for sn in (0.0, h):
                corners.append((
                    su * u_axis[0] + sv * v_axis[0] + sn * normal[0],
                    su * u_axis[1] + sv * v_axis[1] + sn * normal[1],
                    su * u_axis[2] + sv * v_axis[2] + sn * normal[2],
                ))
    return _bbox_from_points(corners)


def _extrude_swept_bbox(node, sketch_node, infinite_through=False):
    """3D AABB of an extrude node's swept volume, or ``None`` when unknowable at plan time."""
    frame = resolve_sketch_frame(sketch_node)
    if frame is None:
        return None
    pts2 = _sketch_points_2d(sketch_node)
    if not pts2:
        return None
    end = node.get("end")
    is_through = (
        end == "through_all"
        or node.get("through") is True
        or node.get("depth") in ("through_all", "through")
    )
    if end == "up_to_surface":
        return None
    if is_through:
        if not infinite_through:
            return None
        d_lo, d_hi = -1e6, 1e6
    elif end == "mid_plane":
        depth = node.get("depth")
        if not _is_finite_number(depth) or float(depth) <= 0.0:
            return None
        half = 0.5 * float(depth)
        d_lo, d_hi = -half, half
    else:
        depth = node.get("depth")
        if not _is_finite_number(depth) or float(depth) <= 0.0:
            return None
        depth = float(depth)
        if node.get("reversed") is True:
            d_lo, d_hi = -depth, 0.0
        else:
            d_lo, d_hi = 0.0, depth

    _origin, _u, _v, normal = frame
    pts3 = []
    for pt in pts2:
        base = _to_world(pt, frame)
        pts3.append(_add3(base, _scale3(normal, d_lo)))
        pts3.append(_add3(base, _scale3(normal, d_hi)))
    return _bbox_from_points(pts3)


def _revolve_node_bbox(node, sketch_node):
    """Exact 3D AABB for a full 360-deg canonical ``revolve`` node.

    Returns ``(bbox, exact_flag, cyl_info)`` where ``exact_flag`` is False for partial revolves
    (< 2*pi) and ``cyl_info`` records ``(axis_origin, axis_dir, max_radius)`` for tangent-boss
    diagnostics.
    """
    frame = resolve_sketch_frame(sketch_node)
    if frame is None:
        return (None, False, None)
    pts2 = _sketch_points_2d(sketch_node)
    if not pts2:
        return (None, False, None)
    axis = node.get("axis")
    if not isinstance(axis, dict):
        return (None, False, None)
    avals = [axis.get(k) for k in ("x1", "y1", "x2", "y2")]
    if not all(_is_finite_number(v) for v in avals):
        return (None, False, None)
    ax1, ay1, ax2, ay2 = (float(v) for v in avals)
    a0 = _to_world((ax1, ay1), frame)
    a1 = _to_world((ax2, ay2), frame)
    k_vec = _sub3(a1, a0)
    k_len = _norm3(k_vec)
    if k_len <= DEGENERATE_TOL:
        return (None, False, None)
    k_hat = _scale3(k_vec, 1.0 / k_len)

    angle_raw = node.get("angle")
    angle = 2.0 * math.pi if angle_raw is None else (
        float(angle_raw) if _is_finite_number(angle_raw) else None
    )
    if angle is None or angle <= 0.0:
        return (None, False, None)
    is_full = angle >= 2.0 * math.pi - 1e-3

    # Exact radial projection scale along each world axis: sqrt(1 - k_j^2).
    rad_scale = (
        math.sqrt(max(0.0, 1.0 - k_hat[0] * k_hat[0])),
        math.sqrt(max(0.0, 1.0 - k_hat[1] * k_hat[1])),
        math.sqrt(max(0.0, 1.0 - k_hat[2] * k_hat[2])),
    )
    xmin = ymin = zmin = float("inf")
    xmax = ymax = zmax = float("-inf")
    max_radius = 0.0

    for pt in pts2:
        p3 = _to_world(pt, frame)
        rel = _sub3(p3, a0)
        z_ax = _dot3(rel, k_hat)
        ca = _add3(a0, _scale3(k_hat, z_ax))
        r_vec = _sub3(p3, ca)
        r = _norm3(r_vec)
        if r > max_radius:
            max_radius = r
        xmin = min(xmin, ca[0] - r * rad_scale[0])
        xmax = max(xmax, ca[0] + r * rad_scale[0])
        ymin = min(ymin, ca[1] - r * rad_scale[1])
        ymax = max(ymax, ca[1] + r * rad_scale[1])
        zmin = min(zmin, ca[2] - r * rad_scale[2])
        zmax = max(zmax, ca[2] + r * rad_scale[2])

    bbox = [xmin, ymin, zmin, xmax, ymax, zmax]
    return (bbox, is_full, (a0, k_hat, max_radius))


def _loft_node_bbox(node, sketches_by_id):
    """Conservative 3D AABB for a canonical ``loft`` node (profiles + optional guides)."""
    profiles = node.get("profiles")
    if not isinstance(profiles, list) or len(profiles) < 2:
        return None
    pts3 = []
    for sid in list(profiles) + list(node.get("guides") or []):
        snode = sketches_by_id.get(sid)
        if snode is None:
            return None
        frame = resolve_sketch_frame(snode)
        if frame is None:
            return None
        pts2 = _sketch_points_2d(snode)
        if not pts2:
            return None
        pts3.extend(_to_world(pt, frame) for pt in pts2)
    return _bbox_from_points(pts3)


def _mirror_bbox(bbox, datum):
    axes = _CANONICAL_DATUM_AXES.get(datum)
    if axes is None or bbox is None:
        return None
    n = axes[0]
    if abs(n[0]) > 0.5:
        return [-bbox[3], bbox[1], bbox[2], -bbox[0], bbox[4], bbox[5]]
    if abs(n[1]) > 0.5:
        return [bbox[0], -bbox[4], bbox[2], bbox[3], -bbox[1], bbox[5]]
    return [bbox[0], bbox[1], -bbox[5], bbox[3], bbox[4], -bbox[2]]


def _linear_pattern_bbox(seed_bbox, direction, spacing, count, flip=False):
    if seed_bbox is None:
        return None
    axis_idx = {"x": 0, "y": 1, "z": 2}.get(direction)
    if axis_idx is None:
        return None
    shift = (-1.0 if flip else 1.0) * float(spacing) * (int(count) - 1)
    out = list(seed_bbox)
    if shift >= 0.0:
        out[axis_idx + 3] += shift
    else:
        out[axis_idx] += shift
    return out


def _circular_pattern_bbox(seed_bbox, datums, count, angle_deg, equal_spacing=True):
    if seed_bbox is None or not isinstance(datums, list) or len(datums) != 2:
        return None
    a1 = _CANONICAL_DATUM_AXES.get(datums[0])
    a2 = _CANONICAL_DATUM_AXES.get(datums[1])
    if a1 is None or a2 is None:
        return None
    k = _cross3(a1[0], a2[0])
    kn = _norm3(k)
    if kn <= 1e-9:
        return None
    kx, ky, kz = k[0] / kn, k[1] / kn, k[2] / kn
    corners = [
        (x, y, z)
        for x in (seed_bbox[0], seed_bbox[3])
        for y in (seed_bbox[1], seed_bbox[4])
        for z in (seed_bbox[2], seed_bbox[5])
    ]
    n_inst = int(count)
    if n_inst < 2:
        return list(seed_bbox)
    ang_rad = math.radians(float(angle_deg))
    if equal_spacing:
        step = ang_rad / n_inst if abs(float(angle_deg) - 360.0) < 1e-6 else ang_rad / (n_inst - 1)
    else:
        step = ang_rad
    all_pts = []
    for idx in range(n_inst):
        th = idx * step
        ct, st = math.cos(th), math.sin(th)
        one_c = 1.0 - ct
        for x, y, z in corners:
            # Rodrigues rotation about origin-passing unit axis (kx, ky, kz).
            dot = kx * x + ky * y + kz * z
            rx = x * ct + (ky * z - kz * y) * st + kx * dot * one_c
            ry = y * ct + (kz * x - kx * z) * st + ky * dot * one_c
            rz = z * ct + (kx * y - ky * x) * st + kz * dot * one_c
            all_pts.append((rx, ry, rz))
    return _bbox_from_points(all_pts)


def _is_tangent_to_revolve_cylinder(sketch_node, extrude_node, revolve_cyls):
    """Detect the 'side boss sketched on a plane tangent to a cylinder' failure class."""
    frame = resolve_sketch_frame(sketch_node)
    if frame is None:
        return None
    origin, _u, _v, normal = frame
    # Extrude direction vector (inward into +normal unless reversed; mid_plane penetrates both sides).
    if extrude_node.get("end") == "mid_plane":
        return None
    grow_dir = _scale3(normal, -1.0) if extrude_node.get("reversed") is True else normal

    for rev_id, (a0, k_hat, max_r) in revolve_cyls:
        if max_r <= DRY_RUN_GAP_TOL:
            continue
        # Tangent plane to a cylinder is parallel to the cylinder axis: normal . k_hat == 0.
        if abs(_dot3(normal, k_hat)) > 1e-4:
            continue
        # Signed distance from cylinder axis to sketch plane along plane normal.
        signed_dist = _dot3(_sub3(origin, a0), normal)
        if abs(abs(signed_dist) - max_r) > DRY_RUN_GAP_TOL:
            continue
        # Outward radial direction from axis toward sketch plane.
        outward = normal if signed_dist >= 0.0 else _scale3(normal, -1.0)
        # If boss grows OUTWARD away from the cylinder, it touches ONLY along a tangent line!
        if _dot3(grow_dir, outward) > 0.5:
            return rev_id
    return None


def _analyze_graph_dry_run(graph):
    """Internal single-pass analytical dry-run returning ``(envelope_dict_or_none, warnings)``."""
    if not isinstance(graph, dict):
        return (None, [])
    nodes = graph.get("nodes")
    if not isinstance(nodes, list) or not nodes:
        return (None, [])
    if any(isinstance(n, dict) and n.get("type") in _ASSEMBLY_TYPES for n in nodes):
        return (None, [])

    sketches_by_id = {}
    node_bboxes = {}
    revolve_cyls = []  # [(node_id, (axis_origin, axis_dir, max_r))]
    solid_bbox = None
    partial = False
    has_cuts = False
    covered_nodes = []
    skipped_nodes = []
    warnings = []

    for node in nodes:
        if not isinstance(node, dict):
            continue
        nid = node.get("id")
        ntype = node.get("type")

        if ntype == "sketch":
            if isinstance(nid, str) and nid:
                sketches_by_id[nid] = node
            continue

        if ntype == "box":
            bb = _box_node_bbox(node)
            if bb is None:
                partial = True
                if nid:
                    skipped_nodes.append(nid)
                continue
            if solid_bbox is not None and not partial:
                gaps, max_gap = _bbox_separation(bb, solid_bbox)
                if max_gap > DRY_RUN_GAP_TOL:
                    axis_name = ("X", "Y", "Z")[gaps.index(max_gap)]
                    warnings.append({
                        "code": "DRY_RUN_DISJOINT_BOSS",
                        "node_id": nid,
                        "node_type": ntype,
                        "step": "dry_run",
                        "message": (
                            "box '%s' is separated from existing solid by %.2f mm along %s — "
                            "verify datum/dimensions so the part stays a single connected body."
                            % (nid, max_gap * 1000.0, axis_name)
                        ),
                    })
            solid_bbox = _bbox_union(solid_bbox, bb)
            if nid:
                node_bboxes[nid] = bb
                covered_nodes.append(nid)
            continue

        if ntype == "extrude":
            op = node.get("operation")
            sk = sketches_by_id.get(node.get("sketch"))
            if op == "boss":
                bb = _extrude_swept_bbox(node, sk, infinite_through=False) if sk else None
                if bb is None:
                    partial = True
                    if nid:
                        skipped_nodes.append(nid)
                    continue
                if solid_bbox is not None and not partial:
                    gaps, max_gap = _bbox_separation(bb, solid_bbox)
                    if max_gap > DRY_RUN_GAP_TOL:
                        axis_name = ("X", "Y", "Z")[gaps.index(max_gap)]
                        warnings.append({
                            "code": "DRY_RUN_DISJOINT_BOSS",
                            "node_id": nid,
                            "node_type": ntype,
                            "step": "dry_run",
                            "message": (
                                "extrude boss '%s' is separated from existing solid by %.2f mm "
                                "along %s — check sketch datum/offset and extrude 'reversed'."
                                % (nid, max_gap * 1000.0, axis_name)
                            ),
                        })
                    elif sk is not None and revolve_cyls:
                        tang_rev = _is_tangent_to_revolve_cylinder(sk, node, revolve_cyls)
                        if tang_rev is not None:
                            warnings.append({
                                "code": "DRY_RUN_TANGENT_BOSS",
                                "node_id": nid,
                                "node_type": ntype,
                                "step": "dry_run",
                                "message": (
                                    "extrude boss '%s' starts on a plane tangent to revolved "
                                    "cylinder '%s' and grows outward with zero radial overlap — "
                                    "SolidWorks may return EXTRUSION_FAILED; sketch on a plane "
                                    "through the cylinder axis instead."
                                    % (nid, tang_rev)
                                ),
                            })
                solid_bbox = _bbox_union(solid_bbox, bb)
                if nid:
                    node_bboxes[nid] = bb
                    covered_nodes.append(nid)
            elif op == "cut":
                has_cuts = True
                if solid_bbox is not None and not partial and sk is not None:
                    cut_bb = _extrude_swept_bbox(node, sk, infinite_through=True)
                    if cut_bb is not None:
                        gaps, max_gap = _bbox_separation(cut_bb, solid_bbox)
                        if max_gap > DRY_RUN_GAP_TOL:
                            axis_name = ("X", "Y", "Z")[gaps.index(max_gap)]
                            warnings.append({
                                "code": "DRY_RUN_FLOATING_CUT",
                                "node_id": nid,
                                "node_type": ntype,
                                "step": "dry_run",
                                "message": (
                                    "extrude cut '%s' misses the predicted solid by %.2f mm "
                                    "along %s — check sketch datum/offset and extrude 'reversed'."
                                    % (nid, max_gap * 1000.0, axis_name)
                                ),
                            })
            continue

        if ntype == "revolve":
            op = node.get("operation", "boss")
            sk = sketches_by_id.get(node.get("sketch"))
            if op == "boss":
                if sk is None:
                    partial = True
                    if nid:
                        skipped_nodes.append(nid)
                    continue
                bb, is_exact, cyl_info = _revolve_node_bbox(node, sk)
                if bb is None:
                    partial = True
                    if nid:
                        skipped_nodes.append(nid)
                    continue
                if not is_exact:
                    partial = True
                if solid_bbox is not None and not partial:
                    gaps, max_gap = _bbox_separation(bb, solid_bbox)
                    if max_gap > DRY_RUN_GAP_TOL:
                        axis_name = ("X", "Y", "Z")[gaps.index(max_gap)]
                        warnings.append({
                            "code": "DRY_RUN_DISJOINT_BOSS",
                            "node_id": nid,
                            "node_type": ntype,
                            "step": "dry_run",
                            "message": (
                                "revolve boss '%s' is separated from existing solid by %.2f mm "
                                "along %s — check sketch plane/axis position."
                                % (nid, max_gap * 1000.0, axis_name)
                            ),
                        })
                solid_bbox = _bbox_union(solid_bbox, bb)
                if nid:
                    node_bboxes[nid] = bb
                    covered_nodes.append(nid)
                    if cyl_info is not None:
                        revolve_cyls.append((nid, cyl_info))
            else:
                has_cuts = True
            continue

        if ntype == "loft":
            op = node.get("operation", "boss")
            bb = _loft_node_bbox(node, sketches_by_id)
            if op == "cut":
                has_cuts = True
                if solid_bbox is not None and not partial and bb is not None:
                    gaps, max_gap = _bbox_separation(bb, solid_bbox)
                    if max_gap > DRY_RUN_GAP_TOL:
                        axis_name = ("X", "Y", "Z")[gaps.index(max_gap)]
                        warnings.append({
                            "code": "DRY_RUN_FLOATING_CUT",
                            "node_id": nid,
                            "node_type": ntype,
                            "step": "dry_run",
                            "message": (
                                "loft cut '%s' misses the predicted solid by %.2f mm along %s — "
                                "check profile sketch planes/coordinates."
                                % (nid, max_gap * 1000.0, axis_name)
                            ),
                        })
                continue
            if bb is None:
                partial = True
                if nid:
                    skipped_nodes.append(nid)
                continue
            if solid_bbox is not None and not partial:
                gaps, max_gap = _bbox_separation(bb, solid_bbox)
                if max_gap > DRY_RUN_GAP_TOL:
                    axis_name = ("X", "Y", "Z")[gaps.index(max_gap)]
                    warnings.append({
                        "code": "DRY_RUN_DISJOINT_BOSS",
                        "node_id": nid,
                        "node_type": ntype,
                        "step": "dry_run",
                        "message": (
                            "loft '%s' is separated from existing solid by %.2f mm along %s."
                            % (nid, max_gap * 1000.0, axis_name)
                        ),
                    })
            solid_bbox = _bbox_union(solid_bbox, bb)
            if nid:
                node_bboxes[nid] = bb
                covered_nodes.append(nid)
            continue

        if ntype == "mirror":
            datum = (node.get("plane") or {}).get("datum")
            mirrored_any = False
            all_known = True
            m_bb = None
            for fid in node.get("features") or []:
                fbb = node_bboxes.get(fid)
                if fbb is None:
                    all_known = False
                    continue
                mb = _mirror_bbox(fbb, datum)
                if mb is not None:
                    m_bb = _bbox_union(m_bb, mb)
                    mirrored_any = True
            if not all_known or not mirrored_any:
                partial = True
                if nid:
                    skipped_nodes.append(nid)
            else:
                solid_bbox = _bbox_union(solid_bbox, m_bb)
                if nid:
                    node_bboxes[nid] = m_bb
                    covered_nodes.append(nid)
            continue

        if ntype == "linear_pattern":
            seed_bb = node_bboxes.get(node.get("feature"))
            if seed_bb is None:
                # Pattern of a cut/hole does not grow outer boss envelope.
                if node.get("feature") not in skipped_nodes:
                    continue
                partial = True
                if nid:
                    skipped_nodes.append(nid)
                continue
            p_bb = _linear_pattern_bbox(
                seed_bb, node.get("direction"), node.get("spacing"),
                node.get("count"), flip=node.get("flip") is True,
            )
            if p_bb is None:
                partial = True
                if nid:
                    skipped_nodes.append(nid)
            else:
                solid_bbox = _bbox_union(solid_bbox, p_bb)
                if nid:
                    node_bboxes[nid] = p_bb
                    covered_nodes.append(nid)
            continue

        if ntype == "circular_pattern":
            seed_bb = node_bboxes.get(node.get("feature"))
            if seed_bb is None:
                if node.get("feature") not in skipped_nodes:
                    continue
                partial = True
                if nid:
                    skipped_nodes.append(nid)
                continue
            p_bb = _circular_pattern_bbox(
                seed_bb, (node.get("axis") or {}).get("datums"),
                node.get("count"), node.get("angle_deg"),
                equal_spacing=node.get("equal_spacing", True) is not False,
            )
            if p_bb is None:
                partial = True
                if nid:
                    skipped_nodes.append(nid)
            else:
                solid_bbox = _bbox_union(solid_bbox, p_bb)
                if nid:
                    node_bboxes[nid] = p_bb
                    covered_nodes.append(nid)
            continue

        if ntype in ("hole", "fillet", "chamfer", "cosmetic_thread"):
            if ntype == "hole":
                has_cuts = True
            continue

        if ntype == "shell":
            if node.get("outward") is True:
                partial = True
                if nid:
                    skipped_nodes.append(nid)
            continue

        # Sweep, helix, projected_curve, rib, sheet_metal, sketched_bend, edge_flange, draft:
        # cannot predict exact outer envelope purely from canonical datum geometry.
        if ntype not in ("helix", "projected_curve"):
            partial = True
            if nid:
                skipped_nodes.append(nid)

    if solid_bbox is None:
        return (None, warnings)

    dx_mm = round((solid_bbox[3] - solid_bbox[0]) * 1000.0, 3)
    dy_mm = round((solid_bbox[4] - solid_bbox[1]) * 1000.0, 3)
    dz_mm = round((solid_bbox[5] - solid_bbox[2]) * 1000.0, 3)
    extents = [dx_mm, dy_mm, dz_mm]
    sorted_extents = sorted(extents)
    envelope = {
        "bbox_min_m": [round(solid_bbox[0], 9), round(solid_bbox[1], 9), round(solid_bbox[2], 9)],
        "bbox_max_m": [round(solid_bbox[3], 9), round(solid_bbox[4], 9), round(solid_bbox[5], 9)],
        "extents_mm": extents,
        "sorted_extents_mm": sorted_extents,
        "partial": partial,
        "covered_nodes": covered_nodes,
        "skipped_nodes": skipped_nodes,
    }

    # Check graph.expect.bbox_mm when envelope is fully deterministic.
    expect = graph.get("expect")
    exp_bbox = expect.get("bbox_mm") if isinstance(expect, dict) else None
    if (not partial and isinstance(exp_bbox, list) and len(exp_bbox) == 3
            and all(_is_finite_number(v) and float(v) > 0.0 for v in exp_bbox)):
        exp_sorted = sorted(float(v) for v in exp_bbox)
        mismatch = False
        for pred, want in zip(sorted_extents, exp_sorted):
            band = max(1.0, 0.02 * want)
            if has_cuts:
                # Cuts can only shrink outer dimensions, never grow them.
                if pred < want - band:
                    mismatch = True
                    break
            else:
                if abs(pred - want) > band:
                    mismatch = True
                    break
        if mismatch:
            warnings.append({
                "code": "DRY_RUN_ENVELOPE_MISMATCH",
                "node_id": "_expect",
                "node_type": "expect",
                "step": "dry_run",
                "message": (
                    "predicted canonical boss envelope %s mm (sorted %s mm) disagrees with "
                    "expect.bbox_mm %s mm (sorted %s mm) — verify sketch coordinates/depths "
                    "before relying on the build."
                    % (extents, sorted_extents, exp_bbox, [round(v, 3) for v in exp_sorted])
                ),
            })

    return (envelope, warnings)


def estimate_graph_envelope_mm(graph):
    """Estimate conservative 3D axis-aligned bounding box in millimetres from canonical nodes.

    Covers canonical datum-based ``box``, ``sketch+extrude(boss)``, ``revolve(boss)``,
    ``loft``, and canonical ``mirror``/``linear_pattern``/``circular_pattern`` over them.
    Returns ``None`` when no boss extent is knowable at plan time (e.g., all features use
    live ``face`` anchors or ``up_to_surface``, or assembly graphs). When some features cannot
    be estimated statically, returns a dict with ``"partial": True``.
    """
    envelope, _warnings = _analyze_graph_dry_run(graph)
    return envelope


def check_graph_dry_run(graph):
    """Run non-fatal pre-COM analytical dry-run checks on a validated Feature Graph.

    Returns ``{"envelope_mm": dict | None, "warnings": list[dict]}``. Never raises and never
    rejects live-face graphs.
    """
    try:
        envelope, warnings = _analyze_graph_dry_run(graph)
        return {"envelope_mm": envelope, "warnings": warnings}
    except Exception:
        return {"envelope_mm": None, "warnings": []}
