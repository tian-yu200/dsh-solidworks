# -*- coding: utf-8 -*-
"""dxf_extractor 单元测试：用 ezdxf.new() 构造各类工程图场景验证提取精度与边界。"""
import ezdxf
import pytest

from dxf_extractor import extract_dxf_facts


def _save(doc, tmp_path, name):
    p = tmp_path / name
    doc.saveas(str(p))
    return str(p)


def test_multi_hole_plate(tmp_path):
    """多孔方板：闭合多段线 + 圆孔 + 直线 + 圆弧 + 文字，毫米单位。"""
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 4
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (120, 0), (120, 80), (0, 80)], close=True,
                       dxfattribs={"layer": "OUTLINE"})
    msp.add_circle((30, 40), 6, dxfattribs={"layer": "OUTLINE"})  # 直径 12
    msp.add_circle((90, 40), 6, dxfattribs={"layer": "OUTLINE"})
    msp.add_line((0, 0), (120, 0), dxfattribs={"layer": "OUTLINE"})
    msp.add_arc((60, 40), 25, 0, 180, dxfattribs={"layer": "OUTLINE"})
    msp.add_text("%%c12", dxfattribs={"insert": (30, 40), "layer": "DIM"})
    msp.add_mtext("4×%%c6 均布", dxfattribs={"insert": (10, 75), "layer": "TEXT"})

    r = extract_dxf_facts(_save(doc, tmp_path, "plate.dxf"))

    assert r["status"] == "ok"
    assert r["unit_scale_to_mm"] == 1.0
    assert r["bbox_mm"]["width"] == pytest.approx(120, abs=0.001)
    assert r["bbox_mm"]["height"] == pytest.approx(80, abs=0.001)
    assert len(r["geometry_summary"]["circles"]) == 2
    assert r["geometry_summary"]["circles"][0]["diameter_mm"] == pytest.approx(12, abs=0.001)
    assert len(r["geometry_summary"]["arcs"]) == 1
    assert len(r["geometry_summary"]["closed_polylines"]) == 1
    assert r["geometry_summary"]["closed_polylines"][0]["vertex_count"] == 4
    assert r["geometry_summary"]["line_count"] == 1
    assert r["geometry_summary"]["truncated"] is False
    assert any(t["text"] == "Ø12" for t in r["texts"])


def test_concentric_flange(tmp_path):
    """同心圆法兰：两个同心圆，直径分别为 20 和 100。"""
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 4
    msp = doc.modelspace()
    msp.add_circle((0, 0), 10)
    msp.add_circle((0, 0), 50)

    r = extract_dxf_facts(_save(doc, tmp_path, "flange.dxf"))

    dias = sorted(c["diameter_mm"] for c in r["geometry_summary"]["circles"])
    assert dias == [pytest.approx(20, abs=0.001), pytest.approx(100, abs=0.001)]


def test_chinese_special_codes_and_tolerance_stacks(tmp_path):
    """中文 + %%c/%%p/%%d + MTEXT 上下偏差堆叠 \\S...; + \\U+XXXX 转义不丢主尺寸。"""
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 4
    msp = doc.modelspace()
    msp.add_text("%%c10%%p0.1%%d", dxfattribs={"insert": (0, 0)})
    msp.add_mtext(r"\A1;50{\H0.7x;\S+0.05^-0.02;}", dxfattribs={"insert": (0, 10)})
    msp.add_mtext(r"\U+00D812\H0.7x;H7", dxfattribs={"insert": (0, 20)})
    msp.add_mtext(r"\pxqc;\fSimSun|b0|i0;技术要求\P1. 未注圆角R2", dxfattribs={"insert": (0, 30)})

    r = extract_dxf_facts(_save(doc, tmp_path, "special.dxf"))

    texts = [t["text"] for t in r["texts"]]
    assert "Ø10±0.1°" in texts
    assert "50(+0.05/-0.02)" in texts
    assert "Ø12H7" in texts
    assert "技术要求\n1. 未注圆角R2" in texts


def test_real_dimension_entities_and_dimlfac(tmp_path):
    """真实 DIMENSION 实体：线性标注（含 DIMLFAC=2 局部比例）、直径、半径、角度与 <> 覆盖文字。"""
    doc = ezdxf.new("R2010", setup=True)
    doc.header["$INSUNITS"] = 4
    msp = doc.modelspace()

    d_lin = msp.add_linear_dim(base=(0, 20), p1=(0, 0), p2=(50, 0), override={"dimlfac": 2.0})
    d_lin.render()
    d_dia = msp.add_diameter_dim(center=(50, 50), radius=15, angle=45, text="2×<>")
    d_dia.render()
    d_rad = msp.add_radius_dim(center=(50, 50), radius=25, angle=135)
    d_rad.render()
    d_ang = msp.add_angular_dim_2l(base=(20, 20), line1=((0, 0), (0, 50)), line2=((0, 0), (50, 0)))
    d_ang.render()

    r = extract_dxf_facts(_save(doc, tmp_path, "dims.dxf"))

    dims = r["dimensions"]
    assert len(dims) == 4
    # 50mm 图面长度 × DIMLFAC 2.0 = 100mm 真实尺寸
    assert dims[0]["actual_measurement_mm"] == pytest.approx(100.0, abs=0.001)
    assert dims[0]["text"] == "100"
    assert dims[1]["actual_measurement_mm"] == pytest.approx(30.0, abs=0.001)
    assert dims[1]["text"] == "2×Ø30"
    assert dims[2]["actual_measurement_mm"] == pytest.approx(25.0, abs=0.001)
    assert "25" in dims[2]["text"]
    # 角度标注不换算为毫米长度
    assert dims[3]["actual_measurement_mm"] is None
    assert "90" in dims[3]["text"]


def test_inch_and_meter_And_unitless_warning(tmp_path):
    """英寸 (×25.4)、米 (×1000) 及未设置单位默认毫米并记录 warning。"""
    doc_in = ezdxf.new("R2010")
    doc_in.header["$INSUNITS"] = 1
    doc_in.modelspace().add_circle((0, 0), 1)
    r_in = extract_dxf_facts(_save(doc_in, tmp_path, "inch.dxf"))
    assert r_in["unit_scale_to_mm"] == 25.4
    assert r_in["geometry_summary"]["circles"][0]["diameter_mm"] == pytest.approx(50.8, abs=0.001)

    doc_m = ezdxf.new("R2010")
    doc_m.header["$INSUNITS"] = 6
    doc_m.modelspace().add_circle((0, 0), 1)
    r_m = extract_dxf_facts(_save(doc_m, tmp_path, "meter.dxf"))
    assert r_m["unit_scale_to_mm"] == 1000.0
    assert r_m["geometry_summary"]["circles"][0]["diameter_mm"] == pytest.approx(2000.0, abs=0.001)

    doc_u = ezdxf.new("R2010")
    doc_u.header["$INSUNITS"] = 0
    doc_u.modelspace().add_circle((0, 0), 5)
    r_u = extract_dxf_facts(_save(doc_u, tmp_path, "unitless.dxf"))
    assert r_u["unit_scale_to_mm"] == 1.0
    assert any("$INSUNITS=0" in w for w in r_u["warnings"])


def test_missing_and_corrupt_files(tmp_path):
    r_missing = extract_dxf_facts(str(tmp_path / "nope.dxf"))
    assert r_missing["status"] == "error"
    assert r_missing["error_code"] == "FILE_NOT_FOUND"

    bad = tmp_path / "bad.dxf"
    bad.write_text("this is not a dxf file", encoding="utf-8")
    r_bad = extract_dxf_facts(str(bad))
    assert r_bad["status"] == "error"
    assert bool(r_bad.get("error_code"))


def test_truncation(tmp_path):
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 4
    msp = doc.modelspace()
    for i in range(30):
        msp.add_circle((i, 0), 1)

    r = extract_dxf_facts(_save(doc, tmp_path, "many.dxf"), max_entities=10)

    assert r["geometry_summary"]["truncated"] is True
    assert len(r["geometry_summary"]["circles"]) == 10
    assert any("max_entities" in w for w in r["warnings"])


def test_insert_non_origin_scale_rotation_and_mirror(tmp_path):
    """非原点 INSERT 块缩放+旋转及镜像块 (xscale=-1) 的世界坐标精确还原。"""
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 4
    msp = doc.modelspace()

    # (10, 0) 先放大 2 倍=(20,0)，逆时针转 90°=(0,20)，再平移到 (100, 50) -> 世界圆心 (100, 70)，直径 20
    blk = doc.blocks.new(name="FEAT")
    blk.add_circle((10, 0), 5, dxfattribs={"layer": "OUTLINE"})
    msp.add_blockref("FEAT", insert=(100, 50),
                     dxfattribs={"xscale": 2.0, "yscale": 2.0, "rotation": 90.0})

    # 镜像块：(20, 10) 经 xscale=-1 镜像并平移到 (100, 50) -> 世界圆心 (80, 60)，圆弧逆时针 90°..180°
    mir = doc.blocks.new(name="HALF")
    mir.add_circle((20, 10), 4, dxfattribs={"layer": "MIRROR"})
    mir.add_arc((20, 10), 10, 0, 90, dxfattribs={"layer": "MIRROR"})
    msp.add_blockref("HALF", insert=(100, 50), dxfattribs={"xscale": -1.0, "yscale": 1.0})

    r = extract_dxf_facts(_save(doc, tmp_path, "insert_transform.dxf"))

    circles = {c["layer"]: c for c in r["geometry_summary"]["circles"]}
    assert circles["OUTLINE"]["center_mm"] == pytest.approx([100.0, 70.0], abs=0.001)
    assert circles["OUTLINE"]["diameter_mm"] == pytest.approx(20.0, abs=0.001)
    assert circles["MIRROR"]["center_mm"] == pytest.approx([80.0, 60.0], abs=0.001)
    assert circles["MIRROR"]["diameter_mm"] == pytest.approx(8.0, abs=0.001)

    arc = r["geometry_summary"]["arcs"][0]
    assert arc["center_mm"] == pytest.approx([80.0, 60.0], abs=0.001)
    assert arc["start_deg"] == pytest.approx(90.0, abs=0.001)
    assert arc["end_deg"] == pytest.approx(180.0, abs=0.001)


def test_bulge_polyline_and_outside_text_do_not_distort_bbox(tmp_path):
    """闭合多段线含 bulge 圆弧段准确计入外框，且图外技术要求文字不撑大几何 bbox_mm。"""
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 4
    msp = doc.modelspace()
    # 两点 (-20, 0) 与 (20, 0) 各带 bulge=1.0 构成完整 Ø40 圆环，真实外框 40×40
    msp.add_lwpolyline([(-20, 0, 0, 0, 1.0), (20, 0, 0, 0, 1.0)], format="xyseb", close=True)
    # 远处放一段技术要求文字，不应把几何包络撑到 (300, -200)
    msp.add_mtext("技术要求：去毛刺", dxfattribs={"insert": (300, -200)})

    r = extract_dxf_facts(_save(doc, tmp_path, "bulge_and_note.dxf"))

    assert r["bbox_mm"]["width"] == pytest.approx(40.0, abs=0.001)
    assert r["bbox_mm"]["height"] == pytest.approx(40.0, abs=0.001)
    poly = r["geometry_summary"]["closed_polylines"][0]
    assert poly["bbox_mm"] == pytest.approx([-20.0, -20.0, 20.0, 20.0], abs=0.001)
