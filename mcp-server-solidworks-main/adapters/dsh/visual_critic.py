"""Independent stateless visual critic, deterministic 2D silhouette sentinel, and adversarial checklist.

Designed to break the "self-consistent hallucination" blind spot where the same planning session
misreads an engineering drawing (e.g., turning a 4-ear flange into a full round disk, ignoring a
chord/sloped cut on a circular flange, or reversing an internal step direction) and then passes
its own ``view_review_json``.

Three layered defenses (zero new third-party dependencies — stdlib + Pillow + httpx only):
  1. ``analyze_view_silhouettes``: fast (~15-40 ms), deterministic, offline 2D silhouette metrics
     (bbox, aspect ratio, fill ratio, circularity, mirror symmetries) and anomaly warnings.
  2. ``build_adversarial_view_checklist``: deterministic cross-examination checklist tailored to the
     built Feature Graph nodes and silhouette warnings.
  3. ``run_independent_visual_critic``: opt-in, stateless, zero-history multimodal critic client
     that inspects ONLY the side-by-side comparison PNG and neutral checklist (never Feature Graph
     JSON or planner conversation history).
"""

from __future__ import annotations

import base64
import json
import math
import os
import re
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from PIL import Image, ImageChops, ImageFilter, ImageOps

from drawing_comparison import INK_LUMINANCE, extract_foreground_mask

ORTHOGRAPHIC_VIEWS: tuple[str, ...] = ("front", "top", "left", "right", "back", "bottom")

MAX_ANALYSIS_SIDE = 160
EMPTY_INK_THRESHOLD = 0.001  # 0.1% of frame area
ASPECT_RATIO_TOLERANCE = 0.15  # 15% relative tolerance against expected 3D bbox pair ratios

FULL_CIRCLE_CIRCULARITY_MIN = 0.90
FULL_CIRCLE_ASPECT_MIN = 0.92
FULL_CIRCLE_ASPECT_MAX = 1.08
FULL_CIRCLE_SYMMETRY_MIN = 0.90
FULL_CIRCLE_FILL_MIN = 0.68
FULL_CIRCLE_FILL_MAX = 0.88

DEFAULT_CRITIC_TIMEOUT_S = 45.0
VALID_VERDICTS = frozenset({"PASS", "FAIL", "UNCERTAIN"})
VALID_FINDING_CATEGORIES = frozenset({
    "outline",
    "hole",
    "step_direction",
    "ear_or_lug",
    "cavity",
    "surface",
    "other",
})

# Keywords indicating an outline that intentionally breaks a full circular profile.
_BREAKING_CIRCLE_ZH: tuple[str, ...] = (
    "四耳",
    "两耳",
    "双耳",
    "三耳",
    "耳板",
    "凸耳",
    "吊耳",
    "安装耳",
    "法兰耳",
    "耳座",
    "斜切",
    "切平",
    "平切",
    "扁方",
    "削平",
    "铣扁",
    "叉座",
    "缺口法兰",
    "切边",
)
_BREAKING_CIRCLE_EN_RE = re.compile(
    r"(?<![A-Za-z])("
    r"ears?|lugs?|"
    r"flat[\s_-]+cuts?|chord[\s_-]+cuts?|sloped?[\s_-]+cuts?|"
    r"d[\s_-]?cut|d[\s_-]?flat|wrench[\s_-]+flats?|"
    r"flange[\s_-]+ears?|mounting[\s_-]+(?:ears?|lugs?)"
    r")(?![A-Za-z])",
    re.IGNORECASE,
)

_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)

_CRITIC_SYSTEM_PROMPT = (
    "You are an independent mechanical engineering drawing QA inspector. "
    "You have NO prior modeling context and MUST judge ONLY from the provided comparison image. "
    "The image contains the source engineering drawing alongside rendered 3D CAD views "
    "(and optional section views). "
    "Assume the 3D model may contain subtle or major errors (missing ears/lugs, omitted chord/flat "
    "cuts, reversed step/stop direction, wrong hole count or position, missing cavities, "
    "incorrect projection orientation, or surface seams). "
    "Ignore minor drafting conventions such as un-dimensioned casting fillets, cosmetic thread "
    "representation, or title-block notes unless they represent missing structural geometry. "
    "Respond with STRICT JSON ONLY — no markdown commentary outside the JSON object."
)


def _is_positive_finite(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and float(value) > 0.0
    )


def _normalize_graph(graph: Any) -> dict[str, Any] | None:
    if isinstance(graph, Mapping):
        return dict(graph)
    if isinstance(graph, str) and graph.strip():
        try:
            parsed = json.loads(graph)
        except ValueError:
            return None
        if isinstance(parsed, dict):
            return parsed
    return None


def _extract_graph_text(graph: Mapping[str, Any] | None) -> str:
    """Collect human-readable labels/notes/descriptions from a Feature Graph for intent cues."""
    if not isinstance(graph, Mapping):
        return ""
    parts: list[str] = []
    for key in ("title", "name", "description", "intent", "notes", "summary"):
        val = graph.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(val.strip())
    ledger = graph.get("dimension_ledger")
    if isinstance(ledger, list):
        for entry in ledger:
            if not isinstance(entry, Mapping):
                continue
            for key in ("label", "notes", "description"):
                val = entry.get(key)
                if isinstance(val, str) and val.strip():
                    parts.append(val.strip())
    nodes = graph.get("nodes")
    if isinstance(nodes, list):
        for node in nodes:
            if not isinstance(node, Mapping):
                continue
            for key in ("id", "name", "label", "comment", "notes"):
                val = node.get(key)
                if isinstance(val, str) and val.strip():
                    parts.append(val.strip())
    return " ".join(parts)


def _find_breaking_circle_terms(text: str) -> list[str]:
    if not text:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for term in _BREAKING_CIRCLE_ZH:
        if term in text and term not in seen:
            seen.add(term)
            found.append(term)
    for match in _BREAKING_CIRCLE_EN_RE.finditer(text):
        token = match.group(1).strip().lower()
        if token and token not in seen:
            seen.add(token)
            found.append(token)
    return found


def _fill_exterior_silhouette(mask: Image.Image, max_side: int = MAX_ANALYSIS_SIDE) -> Image.Image:
    """Fill the exterior silhouette of a cropped binary mask (mode 'L', 0/255).

    Uses conservative BOX max-pooling downsampling (so 1px wireframe contours never break),
    1px dilation + scanline flood-fill from the zero-padded border + 1px erosion. By basic
    mathematical morphology (A <= erode(fill(dilate(A)))), thin edges are preserved while
    enclosed interiors of CAD wireframes / hidden-line renders become solid silhouettes.
    """
    w, h = mask.size
    if max(w, h) > max_side:
        scale = max_side / float(max(w, h))
        nw = max(1, round(w * scale))
        nh = max(1, round(h * scale))
        work = mask.resize((nw, nh), Image.Resampling.BOX).point(lambda v: 255 if v > 0 else 0)
    else:
        work = mask.copy()

    ww, wh = work.size
    padded = Image.new("L", (ww + 4, wh + 4), 0)
    padded.paste(work, (2, 2))
    dilated = padded.filter(ImageFilter.MaxFilter(3))

    pw, ph = dilated.size
    buf = bytearray(dilated.tobytes())
    if buf[0] == 0:
        stack = [(0, 0)]
        while stack:
            x, y = stack.pop()
            row = y * pw
            if buf[row + x] != 0:
                continue
            lx = x
            while lx > 0 and buf[row + lx - 1] == 0:
                lx -= 1
            rx = x
            while rx + 1 < pw and buf[row + rx + 1] == 0:
                rx += 1
            buf[row + lx : row + rx + 1] = b"\x80" * (rx - lx + 1)
            if y > 0:
                prow = row - pw
                in_span = False
                for cx in range(lx, rx + 1):
                    if buf[prow + cx] == 0:
                        if not in_span:
                            stack.append((cx, y - 1))
                            in_span = True
                    else:
                        in_span = False
            if y + 1 < ph:
                nrow = row + pw
                in_span = False
                for cx in range(lx, rx + 1):
                    if buf[nrow + cx] == 0:
                        if not in_span:
                            stack.append((cx, y + 1))
                            in_span = True
                    else:
                        in_span = False

    solid_pad = Image.frombytes("L", (pw, ph), bytes(buf)).point(lambda v: 0 if v == 128 else 255)
    solid_pad = solid_pad.filter(ImageFilter.MinFilter(3))
    return solid_pad.crop((2, 2, ww + 2, wh + 2))


def _crofton4_perimeter(solid: Image.Image) -> float:
    """4-direction Cauchy-Crofton perimeter estimator using Pillow C-level ops."""
    ww, wh = solid.size
    sp = Image.new("L", (ww + 2, wh + 2), 0)
    sp.paste(solid, (1, 1))
    sw, sh = sp.size
    nh = ImageChops.difference(sp.crop((0, 0, sw - 1, sh)), sp.crop((1, 0, sw, sh))).histogram()[255]
    nv = ImageChops.difference(sp.crop((0, 0, sw, sh - 1)), sp.crop((0, 1, sw, sh))).histogram()[255]
    nd1 = ImageChops.difference(sp.crop((0, 0, sw - 1, sh - 1)), sp.crop((1, 1, sw, sh))).histogram()[255]
    nd2 = ImageChops.difference(sp.crop((1, 0, sw, sh - 1)), sp.crop((0, 1, sw - 1, sh))).histogram()[255]
    return (math.pi / 8.0) * (nh + nv + (nd1 + nd2) / math.sqrt(2.0))


def _moore_smoothed_perimeter(solid: Image.Image) -> float:
    """Trace exterior contour via Moore-Neighbor tracing and compute 3-point smoothed perimeter."""
    w, h = solid.size
    sp = Image.new("L", (w + 2, h + 2), 0)
    sp.paste(solid, (1, 1))
    sw, sh = sp.size
    data = sp.tobytes()
    idx = data.find(255)
    if idx < 0:
        return 0.0
    sy, sx = divmod(idx, sw)

    # 8-neighbor clockwise offsets starting from West (-1, 0).
    dirs = ((-1, 0), (-1, -1), (0, -1), (1, -1), (1, 0), (1, 1), (0, 1), (-1, 1))
    contour: list[tuple[int, int]] = [(sx, sy)]
    cx, cy = sx, sy
    back_dir = 0  # West is guaranteed 0 because (sx, sy) is top-most, left-most foreground pixel.
    max_steps = 4 * (sw + sh) + 128

    for _ in range(max_steps):
        start_d = (back_dir + 1) & 7
        found = False
        for k in range(8):
            d = (start_d + k) & 7
            dx, dy = dirs[d]
            nx, ny = cx + dx, cy + dy
            if data[ny * sw + nx] == 255:
                cx, cy = nx, ny
                back_dir = (d + 6) & 7 if (d & 1) == 0 else (d + 5) & 7
                found = True
                break
        if not found:
            break
        if cx == sx and cy == sy and len(contour) > 2:
            break
        contour.append((cx, cy))

    n = len(contour)
    if n < 3:
        return 0.0
    if n >= 12:
        pts = [
            (
                (contour[(i - 1) % n][0] + contour[i][0] + contour[(i + 1) % n][0]) / 3.0,
                (contour[(i - 1) % n][1] + contour[i][1] + contour[(i + 1) % n][1]) / 3.0,
            )
            for i in range(n)
        ]
    else:
        pts = [(float(x), float(y)) for x, y in contour]

    perim = 0.0
    m = len(pts)
    for i in range(m):
        x0, y0 = pts[i]
        x1, y1 = pts[(i + 1) % m]
        perim += math.hypot(x1 - x0, y1 - y0)
    return perim


def _mirror_iou(solid: Image.Image, mirrored: Image.Image) -> float:
    union = ImageChops.lighter(solid, mirrored).histogram()[255]
    if union <= 0:
        return 0.0
    inter = ImageChops.darker(solid, mirrored).histogram()[255]
    return inter / float(union)


def _analyze_single_view_image(image: Image.Image, ink_luminance: int = INK_LUMINANCE) -> dict[str, Any]:
    frame_area = max(1, image.width * image.height)
    mask, bbox = extract_foreground_mask(image, ink_luminance=ink_luminance)
    if mask is None or bbox is None:
        return {
            "bbox_px": [0, 0],
            "aspect_ratio": 0.0,
            "fill_ratio": 0.0,
            "circularity": 0.0,
            "horizontal_symmetry": 0.0,
            "vertical_symmetry": 0.0,
            "ink_frame_ratio": 0.0,
            "filled_frame_ratio": 0.0,
            "empty": True,
        }

    bbox_w = bbox[2] - bbox[0]
    bbox_h = bbox[3] - bbox[1]
    aspect_ratio = bbox_w / float(bbox_h)
    raw_ink_pixels = mask.histogram()[255]
    ink_frame_ratio = raw_ink_pixels / float(frame_area)

    solid = _fill_exterior_silhouette(mask)
    ww, wh = solid.size
    area = solid.histogram()[255]
    fill_ratio = area / float(max(1, ww * wh))
    filled_frame_ratio = (fill_ratio * bbox_w * bbox_h) / float(frame_area)

    p_crofton = _crofton4_perimeter(solid)
    p_moore = _moore_smoothed_perimeter(solid)
    # Use smooth Moore contour for single-body accuracy (circle ~1.0, square ~0.80),
    # falling back to Crofton if multiple disconnected components exist.
    perim = p_moore if p_moore >= 0.75 * p_crofton else p_crofton
    circularity = min(1.0, (4.0 * math.pi * area / (perim * perim))) if perim > 0.0 else 0.0

    sym_h = _mirror_iou(solid, ImageOps.mirror(solid))
    sym_v = _mirror_iou(solid, ImageOps.flip(solid))
    is_empty = ink_frame_ratio < EMPTY_INK_THRESHOLD and filled_frame_ratio < EMPTY_INK_THRESHOLD

    return {
        "bbox_px": [bbox_w, bbox_h],
        "aspect_ratio": round(aspect_ratio, 4),
        "fill_ratio": round(fill_ratio, 4),
        "circularity": round(circularity, 4),
        "horizontal_symmetry": round(sym_h, 4),
        "vertical_symmetry": round(sym_v, 4),
        "ink_frame_ratio": round(ink_frame_ratio, 6),
        "filled_frame_ratio": round(filled_frame_ratio, 6),
        "empty": is_empty,
    }


def _resolve_expect_bbox(
    expect_bbox_mm: Sequence[float] | None,
    graph: Mapping[str, Any] | None,
) -> list[float] | None:
    raw = expect_bbox_mm
    if raw is None and isinstance(graph, Mapping):
        expect = graph.get("expect")
        if isinstance(expect, Mapping):
            raw = expect.get("bbox_mm")
    if isinstance(raw, (list, tuple)) and len(raw) == 3 and all(_is_positive_finite(v) for v in raw):
        return sorted(round(float(v), 4) for v in raw)
    return None


def analyze_view_silhouettes(
    view_paths: Mapping[str, str | Path] | None,
    expect_bbox_mm: Sequence[float] | None = None,
    intent_text: str = "",
    graph: Mapping[str, Any] | str | None = None,
    *,
    ink_luminance: int = INK_LUMINANCE,
) -> dict[str, Any]:
    """Deterministically analyze 2D orthographic view silhouettes using Pillow + math.

    Inspects ``front``, ``top``, ``left`` (and any other available orthographic views in
    ``view_paths``; non-orthographic views such as ``isometric`` are ignored). Computes
    cropped silhouette metrics and emits structured anomaly warnings:
      - ``SILHOUETTE_EMPTY``
      - ``SILHOUETTE_ASPECT_MISMATCH``
      - ``SILHOUETTE_SUSPICIOUS_FULL_CIRCLE``
    """
    parsed_graph = _normalize_graph(graph)
    bbox_sorted = _resolve_expect_bbox(expect_bbox_mm, parsed_graph)
    valid_ratios: tuple[float, float, float] | None = None
    if bbox_sorted is not None:
        s0, s1, s2 = bbox_sorted
        valid_ratios = (s1 / s0, s2 / s1, s2 / s0)

    combined_text = " ".join(
        part for part in (str(intent_text or "").strip(), _extract_graph_text(parsed_graph)) if part
    )
    breaking_terms = _find_breaking_circle_terms(combined_text)

    views_out: dict[str, Any] = {}
    warnings: list[dict[str, Any]] = []

    if not isinstance(view_paths, Mapping):
        return {"status": "ok", "views": views_out, "warnings": warnings}

    ordered_views = [name for name in ORTHOGRAPHIC_VIEWS if name in view_paths]
    for view_name in ordered_views:
        raw_path = view_paths.get(view_name)
        if not raw_path:
            views_out[view_name] = {"status": "missing", "error": "empty_path"}
            continue
        path = Path(raw_path)
        if not path.is_file():
            views_out[view_name] = {"status": "missing", "error": "file_not_found"}
            continue
        try:
            with Image.open(path) as source:
                source.load()
                rgb = source.convert("RGB")
        except (OSError, ValueError) as exc:
            views_out[view_name] = {"status": "error", "error": str(exc)}
            continue

        metrics = _analyze_single_view_image(rgb, ink_luminance=ink_luminance)
        views_out[view_name] = metrics

        if metrics["empty"]:
            warnings.append({
                "code": "SILHOUETTE_EMPTY",
                "severity": "high",
                "view": view_name,
                "message": (
                    "视图 '%s' 几乎没有有效几何墨迹（ink=%.4f%%, filled=%.4f%% < 0.1%%），"
                    "可能渲染失败、视角飞偏或实体被切空。"
                    % (view_name, metrics["ink_frame_ratio"] * 100.0, metrics["filled_frame_ratio"] * 100.0)
                ),
                "details": {
                    "ink_frame_ratio": metrics["ink_frame_ratio"],
                    "filled_frame_ratio": metrics["filled_frame_ratio"],
                },
            })
            continue

        bbox_w, bbox_h = metrics["bbox_px"]
        if valid_ratios is not None and bbox_w > 0 and bbox_h > 0:
            rendered_ratio = max(bbox_w, bbox_h) / float(min(bbox_w, bbox_h))
            rel_errors = [abs(rendered_ratio - r) / max(r, 1e-9) for r in valid_ratios]
            min_rel_err = min(rel_errors)
            if min_rel_err > ASPECT_RATIO_TOLERANCE:
                warnings.append({
                    "code": "SILHOUETTE_ASPECT_MISMATCH",
                    "severity": "high",
                    "view": view_name,
                    "message": (
                        "视图 '%s' 外轮廓长宽比 %.3f 与预期包络 %s 的任一合法正交投影比例 %s 均偏差超过 %.0f%%（最小偏差 %.1f%%），"
                        "请核对投影方向、尺寸比例或是否漏建凸台/耳板。"
                        % (
                            view_name,
                            rendered_ratio,
                            bbox_sorted,
                            [round(r, 3) for r in valid_ratios],
                            ASPECT_RATIO_TOLERANCE * 100.0,
                            min_rel_err * 100.0,
                        )
                    ),
                    "details": {
                        "rendered_long_short_ratio": round(rendered_ratio, 4),
                        "valid_pair_ratios": [round(r, 4) for r in valid_ratios],
                        "min_rel_error": round(min_rel_err, 4),
                        "expect_bbox_mm": bbox_sorted,
                    },
                })

        if (
            breaking_terms
            and metrics["circularity"] >= FULL_CIRCLE_CIRCULARITY_MIN
            and FULL_CIRCLE_ASPECT_MIN <= metrics["aspect_ratio"] <= FULL_CIRCLE_ASPECT_MAX
            and metrics["horizontal_symmetry"] >= FULL_CIRCLE_SYMMETRY_MIN
            and metrics["vertical_symmetry"] >= FULL_CIRCLE_SYMMETRY_MIN
            and FULL_CIRCLE_FILL_MIN <= metrics["fill_ratio"] <= FULL_CIRCLE_FILL_MAX
        ):
            warnings.append({
                "code": "SILHOUETTE_SUSPICIOUS_FULL_CIRCLE",
                "severity": "high",
                "view": view_name,
                "message": (
                    "视图 '%s' 外轮廓接近完整正圆（circularity=%.3f, aspect=%.3f, sym=(%.3f, %.3f)），"
                    "但需求/计划文本明确提及破圆特征 %s —— 高度疑似误把带耳板/斜切/切平/叉座轮廓建成了整圆盘！"
                    % (
                        view_name,
                        metrics["circularity"],
                        metrics["aspect_ratio"],
                        metrics["horizontal_symmetry"],
                        metrics["vertical_symmetry"],
                        breaking_terms,
                    )
                ),
                "details": {
                    "circularity": metrics["circularity"],
                    "aspect_ratio": metrics["aspect_ratio"],
                    "fill_ratio": metrics["fill_ratio"],
                    "horizontal_symmetry": metrics["horizontal_symmetry"],
                    "vertical_symmetry": metrics["vertical_symmetry"],
                    "matched_terms": list(breaking_terms),
                },
            })

    return {
        "status": "ok",
        "views": views_out,
        "warnings": warnings,
    }


def _graph_feature_flags(graph: Mapping[str, Any] | None) -> dict[str, bool]:
    flags = {
        "has_full_revolve_or_circle": False,
        "has_cut_or_cavity": False,
        "has_loft_or_sweep": False,
        "has_pattern_or_mirror": False,
    }
    if not isinstance(graph, Mapping):
        return flags
    nodes = graph.get("nodes")
    if not isinstance(nodes, list):
        return flags

    circle_sketches: set[str] = set()
    for node in nodes:
        if not isinstance(node, Mapping):
            continue
        ntype = str(node.get("type") or "").strip().lower()
        if ntype == "sketch":
            profile = node.get("profile")
            if isinstance(profile, list) and any(
                isinstance(p, Mapping)
                and p.get("construction") is not True
                and str(p.get("kind") or "").lower() == "circle"
                for p in profile
            ):
                nid = node.get("id")
                if isinstance(nid, str) and nid:
                    circle_sketches.add(nid)

    for node in nodes:
        if not isinstance(node, Mapping):
            continue
        ntype = str(node.get("type") or "").strip().lower()
        op = str(node.get("operation") or "").strip().lower()

        if ntype == "revolve":
            angle = node.get("angle")
            if op == "cut":
                flags["has_cut_or_cavity"] = True
            else:
                if angle is None:
                    flags["has_full_revolve_or_circle"] = True
                elif isinstance(angle, (int, float)) and not isinstance(angle, bool) and math.isfinite(angle):
                    val = abs(float(angle))
                    # Support radians (~2*pi) as well as degrees (~360).
                    if val >= 2.0 * math.pi * 0.97 or val >= 350.0:
                        flags["has_full_revolve_or_circle"] = True
        elif ntype == "extrude":
            if op == "cut":
                flags["has_cut_or_cavity"] = True
            else:
                sketch_ref = node.get("sketch") or node.get("sketch_id")
                if isinstance(sketch_ref, str) and sketch_ref in circle_sketches:
                    flags["has_full_revolve_or_circle"] = True
        elif ntype in ("cylinder", "cone", "sphere"):
            flags["has_full_revolve_or_circle"] = True
        elif ntype in ("hole", "shell", "pocket", "slot", "cut_extrude", "cut_revolve"):
            flags["has_cut_or_cavity"] = True

        if "loft" in ntype or "sweep" in ntype or ntype in ("boundary", "projected_curve"):
            flags["has_loft_or_sweep"] = True
            if "cut" in ntype or op == "cut":
                flags["has_cut_or_cavity"] = True

        if ntype in ("circular_pattern", "linear_pattern", "mirror"):
            flags["has_pattern_or_mirror"] = True

    return flags


def build_adversarial_view_checklist(
    graph: Mapping[str, Any] | str | None = None,
    silhouette_report: Mapping[str, Any] | None = None,
    intent_text: str = "",
) -> list[str]:
    """Generate 3-6 sharp, specific adversarial visual checks to counter confirmation bias.

    Purely deterministic and works offline with no external critic API.
    """
    parsed_graph = _normalize_graph(graph)
    flags = _graph_feature_flags(parsed_graph)

    combined_text = " ".join(
        part for part in (str(intent_text or "").strip(), _extract_graph_text(parsed_graph)) if part
    )
    breaking_terms = _find_breaking_circle_terms(combined_text)

    checks: list[str] = []

    def _add(item: str) -> None:
        cleaned = item.strip()
        if cleaned and cleaned not in checks:
            checks.append(cleaned)

    # 1. Highest priority: deterministic 2D silhouette sentinel warnings.
    warnings = (silhouette_report or {}).get("warnings") if isinstance(silhouette_report, Mapping) else None
    has_circle_warning = False
    if isinstance(warnings, list):
        for w in warnings:
            if not isinstance(w, Mapping):
                continue
            code = str(w.get("code") or "")
            view = str(w.get("view") or "?")
            details = w.get("details") if isinstance(w.get("details"), Mapping) else {}
            if code == "SILHOUETTE_SUSPICIOUS_FULL_CIRCLE":
                has_circle_warning = True
                _add(
                    "[轮廓预警 %s] 模型 '%s' 视图外轮廓接近完整正圆（circularity=%s），但文本提及 %s："
                    "逐边对照图纸端面/轴向视图，核查是否漏掉耳板/凸耳、斜切、切平或叉座缺口！"
                    % (code, view, details.get("circularity", "?"), details.get("matched_terms", []))
                )
            elif code == "SILHOUETTE_ASPECT_MISMATCH":
                _add(
                    "[比例预警 %s] 模型 '%s' 视图外轮廓长宽比（%s）与预期包络投影比例 %s 不兼容："
                    "核查该视图是否投影轴搞反、整体尺寸缩放错误，或漏建突出凸台/法兰耳。"
                    % (
                        code,
                        view,
                        details.get("rendered_long_short_ratio", "?"),
                        details.get("valid_pair_ratios", []),
                    )
                )
            elif code == "SILHOUETTE_EMPTY":
                _add(
                    "[空视图预警 %s] 模型 '%s' 视图几乎无前景墨迹：确认零件实体未被切空且视图成功渲染。"
                    % (code, view)
                )
            elif w.get("message"):
                _add("[轮廓预警 %s] %s" % (code or "WARN", w["message"]))

    # 2. Graph-driven adversarial checks.
    if flags["has_full_revolve_or_circle"] and not has_circle_warning:
        _add(
            "[破圆核查] 特征图含 360° 旋转或大圆拉伸：请反向假设外圆并非整圆，逐段核对图纸轴向视图，"
            "确认是否存在切平/弦切、斜切面、凸耳/四耳法兰、扁方或豁口破坏了完整圆形轮廓。"
        )
    elif breaking_terms and not has_circle_warning:
        _add(
            "[耳板/切边核查] 文本提及 %s：请逐个清点耳板/凸耳数量、角度分布及切平/斜切深度，"
            "确保外轮廓与图纸端面完全吻合而非近似圆盘。"
            % breaking_terms
        )

    if flags["has_cut_or_cavity"]:
        _add(
            "[切除/内腔方向核查] 特征图含切除/孔/抽壳内腔：结合剖视图与隐藏线（灰细线），"
            "重点反查阶梯孔/止口台阶的左右或前后朝向是否做反、通孔与盲孔深度是否一致、壁厚比例是否与图纸相符。"
        )

    if flags["has_loft_or_sweep"]:
        _add(
            "[放样/扫描曲面核查] 特征图含放样或扫描：检查各截面过渡是否平滑相切、弯曲/扭转手性方向（左右手）是否正确，"
            "以及表面是否出现多余的纵向接缝、折痕或自交扭折。"
        )

    if flags["has_pattern_or_mirror"]:
        _add(
            "[阵列/镜像核查] 特征图含阵列或镜像：在图纸与模型对应视图中逐个数清孔/耳/齿的总数与起始相位角，"
            "确认没有多建、少建或旋转错位半个节距。"
        )

    # 3. Universal anti-confirmation-bias baselines (guarantee 3..6 total checks).
    baselines = (
        "[外轮廓逐边反证] 假设模型至少漏掉或错位了一处结构：沿主视、俯视、左视外边界顺时针逐段比对，"
        "确认每一处台阶、凸台、凹槽、筋板与斜面都在图纸与模型两侧同时出现且方向一致。",
        "[隐藏线与孔槽清点] 对照模型灰色细线与图纸虚线：逐一清点内部孔、沉头、键槽、退刀槽的数量、贯穿深度与相对位置。",
        "[第一角投影方位复核] 确认主视与左视/俯视的投影对应无镜像翻转（左/右、前/后、上/下台阶朝向与图纸严格一致）。",
    )
    for base in baselines:
        if len(checks) >= 3:
            break
        _add(base)

    # Cap at 6 crisp checks while preserving the highest-priority items first.
    return checks[:6]


def _is_loopback_url(url: str) -> bool:
    try:
        host = (urllib.parse.urlsplit(str(url or "")).hostname or "").strip().lower()
    except ValueError:
        return False
    return host in ("127.0.0.1", "localhost", "::1")


def _read_dotenv_var(env_file: Path, var_name: str) -> str:
    if not var_name or not env_file.is_file():
        return ""
    prefix = f"{var_name}="
    try:
        lines = env_file.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return ""
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if line.startswith(prefix):
            val = line[len(prefix) :].strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            return val.strip()
    return ""


def critic_config_from_env() -> dict[str, Any] | None:
    """Load optional opt-in independent visual critic configuration from environment variables.

    Env vars:
      - ``DSH_SW_CRITIC_API_URL``: OpenAI-compatible ``/v1/chat/completions`` URL (required)
      - ``DSH_SW_CRITIC_MODEL``: multimodal model name (required)
      - ``DSH_SW_CRITIC_API_KEY``: bearer token (optional, default ``""``)
      - ``DSH_SW_CRITIC_API_KEY_ENV``: name of another env var (or key in ``$DSH_HOME/.env``)
        holding the bearer token so YAML configs need not embed plaintext secrets
      - ``DSH_SW_CRITIC_TIMEOUT_S``: HTTP timeout in seconds (optional, default ``45.0``)

    Returns ``None`` if URL or model is unset/blank (explicit opt-in).
    """
    api_url = (os.environ.get("DSH_SW_CRITIC_API_URL") or "").strip()
    model = (os.environ.get("DSH_SW_CRITIC_MODEL") or "").strip()
    if not api_url or not model:
        return None
    api_key = (os.environ.get("DSH_SW_CRITIC_API_KEY") or "").strip()
    if not api_key:
        key_env_name = (os.environ.get("DSH_SW_CRITIC_API_KEY_ENV") or "").strip()
        if key_env_name:
            api_key = (os.environ.get(key_env_name) or "").strip()
            if not api_key:
                dsh_home = (os.environ.get("DSH_HOME") or "").strip()
                if dsh_home:
                    api_key = _read_dotenv_var(Path(dsh_home) / ".env", key_env_name)
    raw_timeout = (os.environ.get("DSH_SW_CRITIC_TIMEOUT_S") or "").strip()
    timeout_s = DEFAULT_CRITIC_TIMEOUT_S
    if raw_timeout:
        try:
            parsed = float(raw_timeout)
            if math.isfinite(parsed) and parsed > 0.0:
                timeout_s = parsed
        except ValueError:
            timeout_s = DEFAULT_CRITIC_TIMEOUT_S
    return {
        "api_url": api_url,
        "api_key": api_key,
        "model": model,
        "timeout_s": timeout_s,
    }


def _default_http_post(
    url: str,
    *,
    headers: Mapping[str, str],
    json: Mapping[str, Any],
    timeout: float,
) -> Any:
    import httpx

    if _is_loopback_url(url):
        with httpx.Client(trust_env=False, timeout=timeout) as client:
            return client.post(url, headers=dict(headers), json=dict(json))
    return httpx.post(url, headers=dict(headers), json=dict(json), timeout=timeout)


def _extract_assistant_text(response_json: Any) -> str:
    if not isinstance(response_json, Mapping):
        raise ValueError("critic response payload is not a JSON object")
    choices = response_json.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ValueError("critic response missing choices")
    first = choices[0]
    if not isinstance(first, Mapping):
        raise ValueError("critic response choice[0] is not an object")
    message = first.get("message")
    if not isinstance(message, Mapping):
        raise ValueError("critic response missing message")
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks = [
            str(part.get("text") or "")
            for part in content
            if isinstance(part, Mapping) and part.get("type") == "text"
        ]
        joined = "\n".join(c for c in chunks if c)
        if joined:
            return joined
    raise ValueError("critic response missing text content")


def _parse_verdict_json(raw_text: str) -> dict[str, Any]:
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("empty critic response")

    candidates: list[str] = [text]
    for match in _FENCED_JSON_RE.finditer(text):
        inner = match.group(1).strip()
        if inner:
            candidates.append(inner)

    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start : end + 1])

    last_err: Exception | None = None
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except ValueError as exc:
            last_err = exc
            continue
        if isinstance(parsed, dict):
            return parsed
        last_err = ValueError("parsed critic JSON is not an object")

    raise ValueError("failed to parse critic JSON: %s" % (last_err or "no JSON object found"))


def _validate_and_normalize_verdict(parsed: Mapping[str, Any]) -> tuple[str, str, list[dict[str, str]], int]:
    raw_verdict = str(parsed.get("verdict") or "").strip().upper()
    if raw_verdict not in VALID_VERDICTS:
        raise ValueError("invalid critic verdict: %r" % (parsed.get("verdict"),))

    summary = str(parsed.get("summary") or "").strip()
    raw_findings = parsed.get("findings")
    if raw_findings is None:
        raw_findings = []
    if not isinstance(raw_findings, list):
        raise ValueError("critic findings must be a list")

    findings: list[dict[str, str]] = []
    for item in raw_findings:
        if not isinstance(item, Mapping):
            continue
        category = str(item.get("category") or "other").strip().lower()
        if category not in VALID_FINDING_CATEGORIES:
            category = "other"
        severity = str(item.get("severity") or "minor").strip().lower()
        severity = "critical" if severity == "critical" else "minor"
        findings.append({
            "view": str(item.get("view") or "unknown").strip() or "unknown",
            "category": category,
            "drawing_shows": str(item.get("drawing_shows") or "").strip(),
            "model_shows": str(item.get("model_shows") or "").strip(),
            "severity": severity,
        })

    critical_count = sum(1 for f in findings if f["severity"] == "critical")
    status = "FAIL" if (raw_verdict == "PASS" and critical_count > 0) else raw_verdict
    return status, summary, findings, critical_count


def _build_critic_user_prompt(
    checklist: Sequence[str] | None,
    expect_summary: str,
) -> str:
    lines: list[str] = [
        "Inspect the attached side-by-side comparison sheet comparing the source engineering drawing "
        "against the rendered 3D CAD views (and any bottom section views).",
    ]
    clean_summary = str(expect_summary or "").strip()
    if clean_summary:
        lines.append("Target part summary (neutral reference only): " + clean_summary)

    items = [str(c).strip() for c in (checklist or ()) if str(c).strip()]
    if items:
        lines.append("Verification checklist:")
        for idx, item in enumerate(items, start=1):
            lines.append("%d. %s" % (idx, item))

    lines.append(
        "Return ONLY one valid JSON object matching this exact schema:\n"
        '{"verdict": "PASS"|"FAIL"|"UNCERTAIN", "summary": "...", "findings": ['
        '{"view": "front|top|left|section|isometric|overall", '
        '"category": "outline|hole|step_direction|ear_or_lug|cavity|surface|other", '
        '"drawing_shows": "...", "model_shows": "...", "severity": "critical|minor"}]}'
    )
    return "\n".join(lines)


def run_independent_visual_critic(
    comparison_image_path: str | Path,
    *,
    checklist: Sequence[str] | None = None,
    expect_summary: str = "",
    config: Mapping[str, Any] | None = None,
    http_post: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Run a stateless, zero-history multimodal visual critique on a comparison PNG.

    Receives ONLY the comparison PNG image, an optional neutral structural checklist, and an
    optional short ``expect_summary`` — never receives planner history or Feature Graph JSON.
    Never raises unhandled exceptions; returns normalized status in
    ``{"PASS", "FAIL", "UNCERTAIN", "ERROR", "SKIPPED"}``.
    """
    resolved_cfg: Mapping[str, Any] | None = config if config is not None else critic_config_from_env()
    if not isinstance(resolved_cfg, Mapping):
        return {
            "status": "SKIPPED",
            "reason": "critic_not_configured",
            "findings": [],
            "critical_count": 0,
        }

    api_url = str(resolved_cfg.get("api_url") or "").strip()
    model = str(resolved_cfg.get("model") or "").strip()
    if not api_url or not model:
        return {
            "status": "SKIPPED",
            "reason": "critic_not_configured",
            "findings": [],
            "critical_count": 0,
        }

    api_key = str(resolved_cfg.get("api_key") or "").strip()
    raw_timeout = resolved_cfg.get("timeout_s", DEFAULT_CRITIC_TIMEOUT_S)
    try:
        timeout_s = float(raw_timeout)
        if not math.isfinite(timeout_s) or timeout_s <= 0.0:
            timeout_s = DEFAULT_CRITIC_TIMEOUT_S
    except (TypeError, ValueError):
        timeout_s = DEFAULT_CRITIC_TIMEOUT_S

    started = time.monotonic()

    def _error_result(reason: str) -> dict[str, Any]:
        return {
            "status": "ERROR",
            "reason": reason,
            "model": model,
            "summary": "",
            "findings": [],
            "critical_count": 0,
            "elapsed_s": round(time.monotonic() - started, 3),
        }

    try:
        img_path = Path(comparison_image_path)
        if not img_path.is_file():
            return _error_result("comparison_image_not_found: %s" % img_path)
        image_b64 = base64.b64encode(img_path.read_bytes()).decode("ascii")
    except Exception as exc:  # noqa: BLE001
        return _error_result("image_read_error: %s" % exc)

    user_text = _build_critic_user_prompt(checklist, expect_summary)
    payload = {
        "model": model,
        "temperature": 0.0,
        "messages": [
            {"role": "system", "content": _CRITIC_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": user_text},
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/png;base64," + image_b64},
                    },
                ],
            },
        ],
    }
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = "Bearer " + api_key

    post_fn = http_post if http_post is not None else _default_http_post
    try:
        response = post_fn(api_url, headers=headers, json=payload, timeout=timeout_s)
        if hasattr(response, "raise_for_status") and callable(response.raise_for_status):
            response.raise_for_status()
        elif hasattr(response, "status_code") and int(response.status_code) >= 400:
            return _error_result("http_status_%d" % int(response.status_code))

        if hasattr(response, "json") and callable(response.json):
            resp_json = response.json()
        elif isinstance(response, Mapping):
            resp_json = response
        elif isinstance(response, (str, bytes)):
            resp_json = json.loads(response)
        else:
            return _error_result("unsupported_http_response_type: %s" % type(response).__name__)

        assistant_text = _extract_assistant_text(resp_json)
        parsed = _parse_verdict_json(assistant_text)
        status, summary, findings, critical_count = _validate_and_normalize_verdict(parsed)
    except Exception as exc:  # noqa: BLE001
        return _error_result("%s: %s" % (type(exc).__name__, exc))

    return {
        "status": status,
        "model": model,
        "summary": summary,
        "findings": findings,
        "critical_count": critical_count,
        "elapsed_s": round(time.monotonic() - started, 3),
    }
