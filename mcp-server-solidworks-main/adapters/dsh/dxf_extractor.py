# -*- coding: utf-8 -*-
"""从 DXF 工程图纸中提取文字标注与几何信息，统一换算为毫米。

独立工具模块，仅依赖仓库已安装的 ezdxf。
提供函数 extract_dxf_facts(dxf_path, max_entities=5000) -> dict。
"""
from __future__ import annotations

import math
import os
import re
from typing import Any, Dict, List, Optional, Tuple

# 必须在 import ezdxf 之前设置：部分开启了 Windows 应用控制策略的机器会拦截
# ezdxf 的 Cython 扩展 DLL（bspline），禁用后自动回退到纯 Python 实现。
os.environ.setdefault("EZDXF_DISABLE_C_EXT", "1")

import ezdxf
from ezdxf import bbox as ezdxf_bbox
from ezdxf.entities.dimstyleoverride import DimStyleOverride

# $INSUNITS -> (可读名称, 换算到毫米的系数)
# 系数为 None 表示"未设置/unitless"，由调用方按默认毫米处理并记录 warning。
_INSUNITS_TABLE: Dict[int, Tuple[str, Optional[float]]] = {
    0: ("unitless", None),
    1: ("inches", 25.4),
    2: ("feet", 304.8),
    3: ("miles", 1609344.0),
    4: ("millimeters", 1.0),
    5: ("centimeters", 10.0),
    6: ("meters", 1000.0),
    7: ("kilometers", 1000000.0),
    8: ("microinches", 0.0000254),
    9: ("mils", 0.0254),
    10: ("yards", 914.4),
    11: ("angstroms", 1e-7),
    12: ("nanometers", 1e-6),
    13: ("microns", 0.001),
    14: ("decimeters", 100.0),
    15: ("decameters", 10000.0),
    16: ("hectometers", 100000.0),
    17: ("gigameters", 1e12),
    19: ("lightyears", 9.4607304725808e18),
    20: ("parsecs", 3.085677581491367e19),
    21: ("us_survey_feet", 304.8006096012192),
    22: ("us_survey_inch", 25.4000508001016),
    23: ("us_survey_yard", 914.4018288036576),
    24: ("us_survey_mile", 1609347.2186944375),
}

# CAD 特殊符号 -> Unicode
_SPECIAL_CODES = {
    "%%c": "Ø",
    "%%C": "Ø",
    "%%d": "°",
    "%%D": "°",
    "%%p": "±",
    "%%P": "±",
}

# 下划线/上划线/删除线开关（格式控制符，直接去掉）
_FORMAT_TOGGLES = ("%%u", "%%U", "%%o", "%%O", "%%k", "%%K")

# Unicode 转义：\U+00D8 -> Ø
_UNICODE_ESC_RE = re.compile(r"\\[Uu]\+([0-9A-Fa-f]{4})")

# MTEXT 堆叠公差/分数：\S+0.05^-0.02; / \S1#2; / \S1/2;
_MTEXT_STACK_RE = re.compile(r"\\S([^;]*);")

# 带分号参数的 MTEXT 内联控制码（字体 \f、字高 \H、颜色 \C、字宽 \W、字距 \T、倾斜 \Q、对齐 \A、段落排版 \p...;）
_MTEXT_PARAM_RE = re.compile(r"\\(?:[fFhHcCwWtTqQaA]|p[^;]*);|(?<=)\\[fFhHcCwWtTqQaA][^;]*;")

# 单字母开关控制码（下划线 \L/\l、上划线 \O/\o、删除线 \K/\k）
_MTEXT_SWITCH_RE = re.compile(r"\\[LlOoKk]")

# ezdxf 的 dimtype（即 dxf.dimtype & 15 后的类型码）
_DIM_LINEAR = 0
_DIM_ALIGNED = 1
_DIM_ANGULAR = 2
_DIM_DIAMETER = 3
_DIM_RADIUS = 4
_DIM_ANGULAR_3P = 5
_DIM_ORDINATE = 6


def _round(v: float, digits: int = 6) -> float:
    """四舍五入到指定小数位，消除浮点尾差并避免 -0.0。"""
    r = round(float(v), digits)
    return 0.0 if r == 0.0 else r


def _fmt_number(v: Optional[float]) -> str:
    """把数值格式化为紧凑字符串，去掉多余尾随零。"""
    if v is None:
        return ""
    s = ("%.3f" % round(float(v), 3)).rstrip("0").rstrip(".")
    return "0" if s in ("", "-0") else s


def _wcs_xy_mm(entity, point, scale: float) -> Tuple[float, float]:
    """把实体 OCS 局部坐标点转换到 WCS 世界坐标，并换算为毫米 (x, y)。"""
    try:
        wp = entity.ocs().to_wcs(point)
        return wp.x * scale, wp.y * scale
    except Exception:
        return float(point[0]) * scale, float(point[1]) * scale


def _format_stack(match: re.Match) -> str:
    """将 MTEXT 堆叠指令 \\S...; 还原为可读公差或分数文本，避免误删上下偏差。"""
    body = match.group(1)
    for sep in ("^", "#", "/"):
        if sep in body:
            top, bot = body.split(sep, 1)
            top, bot = top.strip(), bot.strip()
            if not top and not bot:
                return ""
            if sep == "^":
                if top and bot:
                    return f"({top}/{bot})"
                return f"({top or bot})"
            return f"{top}/{bot}"
    return body.strip()


def _clean_text(raw: Optional[str]) -> str:
    """清理 CAD 文本：解码 \\U+XXXX、保留 \\S 公差堆叠、转换 %%c/%%d/%%p、剥离格式控制码。"""
    if raw is None:
        return ""
    s = str(raw)

    # 1) 保护字面转义反斜杠与花括号
    s = s.replace("\\\\", "\x00BS\x00")
    s = s.replace("\\{", "\x00LB\x00").replace("\\}", "\x00RB\x00")

    # 2) 先解码 \U+XXXX Unicode 转义，避免被后续带分号的控制码连带吞掉
    s = _UNICODE_ESC_RE.sub(lambda m: chr(int(m.group(1), 16)), s)

    # 3) 还原 \S...; 上下公差与分数堆叠
    s = _MTEXT_STACK_RE.sub(_format_stack, s)

    # 4) 段落换行（仅大写 \P；小写 \p...; 是段落缩进控制码）与不换行空格 \~
    s = s.replace("\\P", "\n").replace("\\~", " ")

    # 5) 剥离其余 MTEXT 内联参数控制码与单字母开关码
    s = re.sub(r"\\[fFhHcCwWtTqQaAp][^;]*;", "", s)
    s = _MTEXT_SWITCH_RE.sub("", s)

    # 6) 去掉分组花括号，恢复字面转义字符
    s = s.replace("{", "").replace("}", "")
    s = s.replace("\x00LB\x00", "{").replace("\x00RB\x00", "}").replace("\x00BS\x00", "\\")

    # 7) 去掉 %%u / %%o / %%k 开关符并转换 %%c / %%d / %%p
    for code in _FORMAT_TOGGLES:
        s = s.replace(code, "")
    for code, ch in _SPECIAL_CODES.items():
        s = s.replace(code, ch)

    # 8) 压缩多余空白（保留换行）
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r" *\n *", "\n", s)
    return s.strip()


def _dim_type(dim) -> int:
    """返回去掉标志位后的 DIMENSION 类型码（0..6）。"""
    try:
        return int(dim.dimtype)
    except Exception:
        return int(dim.dxf.get("dimtype", 0) or 0) & 15


_EZDXF_SYNTHETIC_STYLES = frozenset({"EZDXF", "EZ_RADIUS", "EZ_CURVED"})


def _dim_lfac(dim) -> float:
    """读取线性标注比例因子 DIMLFAC（例如 1:2 局部视图中 DIMLFAC=2.0）。"""
    try:
        dso = DimStyleOverride(dim)
        # 1) 优先取实体级显式 XDATA 覆盖值
        explicit = dso.dimstyle_attribs.get("dimlfac", None)
        if explicit is not None and float(explicit) != 0.0:
            return abs(float(explicit))
    except Exception:
        pass
    try:
        ds = dim.get_dim_style()
        name = str(ds.dxf.get("name", "") or "").upper()
        # ezdxf.new(setup=True) 内置样式默认按 1m->1cm 设了 dimlfac=100，非真实 CAD 图纸比例
        if name in _EZDXF_SYNTHETIC_STYLES:
            return 1.0
        val = ds.dxf.get("dimlfac", 1.0)
        if val is not None and float(val) != 0.0:
            return abs(float(val))
    except Exception:
        pass
    return 1.0


def _dim_block_text(doc, dim) -> str:
    """从 DIMENSION 关联的匿名几何块 (*D...) 中读取 CAD 格式化后的标注文字。"""
    blk_name = dim.dxf.get("geometry", None)
    if not blk_name or blk_name not in doc.blocks:
        return ""
    parts: List[str] = []
    for sub in doc.blocks[blk_name]:
        st = sub.dxftype()
        if st in ("MTEXT", "TEXT"):
            raw = sub.text if st == "MTEXT" else sub.dxf.get("text", "")
            cleaned = _clean_text(raw)
            if cleaned:
                parts.append(cleaned)
    return " ".join(parts).strip()


def _format_default_dim(dimtype: int, value_for_display: Optional[float]) -> str:
    if value_for_display is None:
        return ""
    txt = _fmt_number(value_for_display)
    if dimtype == _DIM_DIAMETER:
        return "Ø" + txt
    if dimtype == _DIM_RADIUS:
        return "R" + txt
    if dimtype in (_DIM_ANGULAR, _DIM_ANGULAR_3P):
        return txt + "°"
    return txt


def _dimension_display_text(doc, dim, dimtype: int, display_val: Optional[float]) -> str:
    """DIMENSION 显示文字：显式覆盖文字 -> 匿名标注块文字 -> 实测值自动格式化。"""
    default_txt = _format_default_dim(dimtype, display_val)
    raw = dim.dxf.get("text", "")
    raw_str = "" if raw is None else str(raw)
    if raw_str and raw_str.strip() != "<>":
        cleaned = _clean_text(raw_str)
        if "<>" in cleaned and default_txt:
            cleaned = cleaned.replace("<>", default_txt)
        return cleaned

    blk_txt = _dim_block_text(doc, dim)
    if blk_txt:
        return blk_txt

    return default_txt


def _update_bbox(bbox: List[Optional[float]], x: float, y: float) -> None:
    if bbox[0] is None or x < bbox[0]:
        bbox[0] = x
    if bbox[1] is None or y < bbox[1]:
        bbox[1] = y
    if bbox[2] is None or x > bbox[2]:
        bbox[2] = x
    if bbox[3] is None or y > bbox[3]:
        bbox[3] = y


def _arc_wcs_angles(arc_entity, cx_wcs: float, cy_wcs: float) -> Tuple[float, float]:
    """返回圆弧在 WCS 世界坐标系下的逆时针起止角 (start_deg, end_deg)。"""
    ocs = arc_entity.ocs()
    try:
        sp = arc_entity.start_point
        ep = arc_entity.end_point
        a_sp = math.degrees(math.atan2(sp.y - cy_wcs, sp.x - cx_wcs)) % 360.0
        a_ep = math.degrees(math.atan2(ep.y - cy_wcs, ep.x - cx_wcs)) % 360.0
        if ocs.uz.z < 0:
            # 镜像变换（extrusion 朝 -Z）使 OCS 逆时针在 WCS 中反转，对调起止角保持逆时针语义
            return a_ep, a_sp
        if abs(ocs.uz.z - 1.0) > 1e-6:
            return a_sp, a_ep
    except Exception:
        pass
    return float(arc_entity.dxf.start_angle), float(arc_entity.dxf.end_angle)


def _arc_bbox(cx: float, cy: float, r: float, start_deg: float, end_deg: float) -> List[Tuple[float, float]]:
    """返回圆弧的精确包围关键点（起止端点 + 扫过范围内的象限极值点）。"""
    start = start_deg % 360.0
    end = end_deg % 360.0
    sweep = (end - start) % 360.0
    if abs(sweep) < 1e-9:
        sweep = 360.0

    pts = [
        (cx + r * math.cos(math.radians(start)), cy + r * math.sin(math.radians(start))),
        (cx + r * math.cos(math.radians(end)), cy + r * math.sin(math.radians(end))),
    ]
    for a in (0.0, 90.0, 180.0, 270.0):
        if (a - start) % 360.0 <= sweep + 1e-9:
            pts.append((cx + r * math.cos(math.radians(a)), cy + r * math.sin(math.radians(a))))
    return pts


def _expand_insert_one_level(insert, warnings: List[str]) -> List[Any]:
    """用 ezdxf 官方 virtual_entities() 将 INSERT 图块展开一层（跳过内部嵌套 INSERT）。"""
    out: List[Any] = []
    try:
        for ve in insert.virtual_entities():
            if ve.dxftype() == "INSERT":
                continue
            out.append(ve)
    except Exception as exc:
        warnings.append("展开图块 %s 失败: %s" % (insert.dxf.get("name", "?"), exc))
    return out


def extract_dxf_facts(dxf_path: str, max_entities: int = 5000) -> Dict[str, Any]:
    """读取 DXF 工程图纸，提取标注文字与几何信息，统一换算成毫米。"""
    if not os.path.isfile(dxf_path):
        return {
            "status": "error",
            "error_code": "FILE_NOT_FOUND",
            "message": "文件不存在: %s" % dxf_path,
        }

    try:
        doc = ezdxf.readfile(dxf_path)
    except ezdxf.DXFStructureError as e:
        return {"status": "error", "error_code": "DXF_STRUCTURE_ERROR", "message": "DXF 结构损坏: %s" % e}
    except ezdxf.DXFVersionError as e:
        return {"status": "error", "error_code": "DXF_VERSION_ERROR", "message": str(e)}
    except (IOError, OSError) as e:
        return {"status": "error", "error_code": "FILE_READ_ERROR", "message": str(e)}
    except Exception as e:
        return {"status": "error", "error_code": "DXF_PARSE_ERROR", "message": str(e)}

    warnings: List[str] = []

    # ---- 1) 单位换算 ----
    insunits_code = int(doc.header.get("$INSUNITS", 0) or 0)
    if insunits_code in _INSUNITS_TABLE and _INSUNITS_TABLE[insunits_code][1] is not None:
        insunits_name, scale = _INSUNITS_TABLE[insunits_code]
    else:
        insunits_name = "millimeters"
        scale = 1.0
        warnings.append("$INSUNITS=%s（未设置或无法识别），默认按毫米(×1.0)换算" % insunits_code)

    assert scale is not None

    # ---- 2) 结果容器 ----
    layers: List[str] = []
    dimensions: List[Dict[str, Any]] = []
    texts: List[Dict[str, Any]] = []
    circles: List[Dict[str, Any]] = []
    arcs: List[Dict[str, Any]] = []
    closed_polylines: List[Dict[str, Any]] = []
    line_count = 0
    geom_bbox: List[Optional[float]] = [None, None, None, None]
    text_bbox: List[Optional[float]] = [None, None, None, None]

    def add_layer(name: Optional[str]) -> None:
        if name and name not in layers:
            layers.append(name)

    def feed_geom(x: float, y: float) -> None:
        _update_bbox(geom_bbox, x, y)

    def feed_text(x: float, y: float) -> None:
        _update_bbox(text_bbox, x, y)

    def _polyline_data(e) -> Tuple[List[Tuple[float, float]], List[Tuple[float, float]], bool]:
        """返回 (顶点列表_mm, 包围盒采样点_mm, 是否闭合)，兼容含 bulge 圆弧段的多段线。"""
        if e.dxftype() == "LWPOLYLINE":
            verts_mm = [_wcs_xy_mm(e, (p[0], p[1], 0.0), scale) for p in e.get_points("xy")]
            closed = bool(getattr(e, "closed", False))
        else:
            verts_mm = []
            try:
                raw_pts = list(e.points())
            except Exception:
                raw_pts = [v.dxf.location for v in e.vertices]
            for p in raw_pts:
                verts_mm.append(_wcs_xy_mm(e, p, scale))
            closed = bool(getattr(e, "is_closed", False))

        extent_pts: List[Tuple[float, float]] = list(verts_mm)
        try:
            for seg in e.virtual_entities():
                st = seg.dxftype()
                if st == "LINE":
                    s_pt, e_pt = seg.dxf.start, seg.dxf.end
                    extent_pts.append((s_pt.x * scale, s_pt.y * scale))
                    extent_pts.append((e_pt.x * scale, e_pt.y * scale))
                elif st == "ARC":
                    wc = seg.ocs().to_wcs(seg.dxf.center)
                    cx_mm, cy_mm = wc.x * scale, wc.y * scale
                    r_mm = float(seg.dxf.radius) * scale
                    sa, ea = _arc_wcs_angles(seg, wc.x, wc.y)
                    extent_pts.extend(_arc_bbox(cx_mm, cy_mm, r_mm, sa, ea))
        except Exception:
            pass

        return verts_mm, extent_pts, closed

    def handle(e) -> None:
        nonlocal line_count
        t = e.dxftype()
        add_layer(e.dxf.get("layer", ""))

        if t == "TEXT":
            px, py = _wcs_xy_mm(e, e.dxf.insert, scale)
            pos = [_round(px), _round(py)]
            texts.append({
                "entity_type": "TEXT",
                "layer": e.dxf.layer,
                "text": _clean_text(e.dxf.text),
                "pos_mm": pos,
            })
            feed_text(px, py)

        elif t == "MTEXT":
            # MTEXT 插入点本身即为 WCS 坐标
            ip = e.dxf.insert
            px, py = float(ip[0]) * scale, float(ip[1]) * scale
            pos = [_round(px), _round(py)]
            texts.append({
                "entity_type": "MTEXT",
                "layer": e.dxf.layer,
                "text": _clean_text(e.text),
                "pos_mm": pos,
            })
            feed_text(px, py)

        elif t == "DIMENSION":
            meas = None
            try:
                meas = e.get_measurement()
            except Exception:
                meas = None
            if meas is None:
                raw_meas = e.dxf.get("actual_measurement", None)
                if isinstance(raw_meas, (int, float)):
                    meas = float(raw_meas)

            dimtype = _dim_type(e)
            is_angular = dimtype in (_DIM_ANGULAR, _DIM_ANGULAR_3P)
            lfac = _dim_lfac(e)

            if meas is not None and isinstance(meas, (int, float)):
                if is_angular:
                    actual = None
                    display_val: Optional[float] = abs(float(meas))
                else:
                    actual_val = abs(float(meas)) * lfac * scale
                    actual = _round(actual_val)
                    display_val = actual_val
            else:
                actual = None
                display_val = None

            dp = None
            for attr in ("text_midpoint", "defpoint2", "defpoint"):
                cand = e.dxf.get(attr, None)
                if cand is not None:
                    dp = cand
                    break
            if dp is not None:
                px, py = _wcs_xy_mm(e, dp, scale)
                pos = [_round(px), _round(py)]
            else:
                px, py = 0.0, 0.0
                pos = [0.0, 0.0]

            dimensions.append({
                "entity_type": "DIMENSION",
                "layer": e.dxf.layer,
                "text": _dimension_display_text(doc, e, dimtype, display_val),
                "actual_measurement_mm": actual,
                "pos_mm": pos,
            })
            feed_text(px, py)

        elif t == "CIRCLE":
            wc = e.ocs().to_wcs(e.dxf.center)
            cx, cy = wc.x * scale, wc.y * scale
            r = float(e.dxf.radius) * scale
            circles.append({
                "layer": e.dxf.layer,
                "center_mm": [_round(cx), _round(cy)],
                "diameter_mm": _round(2.0 * r),
            })
            feed_geom(cx - r, cy - r)
            feed_geom(cx + r, cy + r)

        elif t == "ARC":
            wc = e.ocs().to_wcs(e.dxf.center)
            cx, cy = wc.x * scale, wc.y * scale
            r = float(e.dxf.radius) * scale
            start_deg, end_deg = _arc_wcs_angles(e, wc.x, wc.y)
            arcs.append({
                "layer": e.dxf.layer,
                "center_mm": [_round(cx), _round(cy)],
                "radius_mm": _round(r),
                "start_deg": _round(start_deg, 4),
                "end_deg": _round(end_deg, 4),
            })
            for ax, ay in _arc_bbox(cx, cy, r, start_deg, end_deg):
                feed_geom(ax, ay)

        elif t == "LINE":
            line_count += 1
            s = e.dxf.start
            en = e.dxf.end
            feed_geom(s.x * scale, s.y * scale)
            feed_geom(en.x * scale, en.y * scale)

        elif t in ("LWPOLYLINE", "POLYLINE"):
            verts_mm, extent_pts, is_closed = _polyline_data(e)
            for x, y in extent_pts:
                feed_geom(x, y)
            if is_closed and verts_mm:
                exs = [p[0] for p in extent_pts]
                eys = [p[1] for p in extent_pts]
                closed_polylines.append({
                    "layer": e.dxf.layer,
                    "vertex_count": len(verts_mm),
                    "bbox_mm": [_round(min(exs)), _round(min(eys)), _round(max(exs)), _round(max(eys))],
                    "points_mm": [[_round(x), _round(y)] for x, y in verts_mm],
                })

        elif t in ("ELLIPSE", "SPLINE"):
            try:
                ext = ezdxf_bbox.extents([e])
                if ext.has_data:
                    feed_geom(ext.extmin.x * scale, ext.extmin.y * scale)
                    feed_geom(ext.extmax.x * scale, ext.extmax.y * scale)
            except Exception:
                pass

    # ---- 3) 收集待处理图元（INSERT 展开一层，自身不占实体配额）----
    msp = doc.modelspace()
    to_process: List[Any] = []
    for e in msp:
        if e.dxftype() == "INSERT":
            add_layer(e.dxf.get("layer", ""))
            to_process.extend(_expand_insert_one_level(e, warnings))
        else:
            to_process.append(e)

    # ---- 4) 处理（含截断保护）----
    truncated = False
    for i, e in enumerate(to_process):
        if i >= max_entities:
            truncated = True
            break
        try:
            handle(e)
        except Exception as exc:
            warnings.append("跳过无法解析的图元 %s: %s" % (e.dxftype(), exc))

    if truncated:
        warnings.append("图元数量超过 max_entities=%d，结果已截断" % max_entities)

    # ---- 5) 组装外框（优先采用几何外框，避免远处技术要求或尺寸文字撑大零件包络）----
    chosen_bbox = geom_bbox if geom_bbox[0] is not None else text_bbox
    if chosen_bbox[0] is None:
        bbox_mm = {"min_x": 0.0, "min_y": 0.0, "max_x": 0.0, "max_y": 0.0, "width": 0.0, "height": 0.0}
    else:
        min_x, min_y, max_x, max_y = chosen_bbox
        assert min_x is not None and min_y is not None and max_x is not None and max_y is not None
        bbox_mm = {
            "min_x": _round(min_x),
            "min_y": _round(min_y),
            "max_x": _round(max_x),
            "max_y": _round(max_y),
            "width": _round(max_x - min_x),
            "height": _round(max_y - min_y),
        }

    return {
        "status": "ok",
        "source_path": os.path.abspath(dxf_path),
        "insunits": insunits_name,
        "unit_scale_to_mm": scale,
        "layers": layers,
        "bbox_mm": bbox_mm,
        "dimensions": dimensions,
        "texts": texts,
        "geometry_summary": {
            "circles": circles,
            "arcs": arcs,
            "closed_polylines": closed_polylines,
            "line_count": line_count,
            "truncated": truncated,
        },
        "warnings": warnings,
    }


if __name__ == "__main__":
    import json
    import sys

    if len(sys.argv) < 2:
        print("用法: python dxf_extractor.py <dxf文件路径> [max_entities]")
        sys.exit(1)
    path = sys.argv[1]
    max_e = int(sys.argv[2]) if len(sys.argv) > 2 else 5000
    print(json.dumps(extract_dxf_facts(path, max_e), ensure_ascii=False, indent=2))
