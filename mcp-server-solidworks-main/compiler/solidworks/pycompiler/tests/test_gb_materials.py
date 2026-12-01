# -*- coding: utf-8 -*-
"""gb_materials 单元测试：牌号归一化、SolidWorks 候选库名校验、算重与不乱猜边界。"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_COMPILER_ROOT = os.path.dirname(os.path.dirname(_HERE))
if _COMPILER_ROOT not in sys.path:
    sys.path.insert(0, _COMPILER_ROOT)

import pytest  # noqa: E402

from pycompiler import gb_materials  # noqa: E402


def test_catalog_integrity_and_coverage():
    """目录至少覆盖 40 种高频牌号，且每条带有效密度与无碰撞归一化索引。"""
    rows = gb_materials.list_materials()
    assert len(rows) >= 40
    # 触发完整索引校验（重复键会直接抛 ValueError）
    seen = set()
    for row in rows:
        canon = row["canonical_gb"]
        assert canon not in seen
        seen.add(canon)
        assert float(row["density_g_cm3"]) > 0
        assert row["density_source"]
        for cand in row["sw_candidates"]:
            assert cand["library"] in ("SolidWorks Materials", "SolidWorks DIN Materials")
            assert cand["name"] and cand["name_zh"]
            assert isinstance(cand["locale_invariant"], bool)
            assert cand["match_kind"] in ("equivalent", "approximate", "density_fallback")


@pytest.mark.parametrize(
    "query,expected_gb",
    [
        ("45钢(调质)", "45钢"),
        ("45钢（正火，HB200）", "45钢"),
        ("45钢[调质]", "45钢"),
        ("45钢【调质(HB220)】", "45钢"),
        ("45钢{渗碳}", "45钢"),
        ("  45# ", "45钢"),
        ("45#钢", "45钢"),
        ("  ht 200 ", "HT200"),
        ("ＨＴ２５０（灰铸铁）", "HT250"),
        ("q235b", "Q235A"),
        ("16Mn", "Q345B"),
        ("  304不锈钢 ", "06Cr19Ni10"),
        ("316l", "022Cr17Ni12Mo2"),
        ("6061-T6(阳极氧化)", "6061"),
        ("QT450—10", "QT450-10"),
        ("POM-C(黑色)", "POM"),
        ("qt500-7", "QT500-7"),
        ("H59", "H59"),
        ("黄铜H59", "H59"),
        ("黄铜H62", "H62"),
        ("ZL104", "ZL104"),
        ("LF6", "5A06"),
        ("5083-H116", "5083"),
        ("T2紫铜", "T2"),
        ("Cu-ETP", "T2"),
        ("尼龙66(黑色)", "PA66"),
        ("6063-T6", "6063"),
        ("7075-T651", "7075"),
        ("2017-T4", "2017"),
        ("ABS树脂", "ABS"),
    ],
)
def test_normalize_and_lookup_variants(query, expected_gb):
    hit = gb_materials.lookup_material(query)
    assert hit is not None
    assert hit["canonical_gb"] == expected_gb


@pytest.mark.parametrize(
    "unknown",
    [
        "",
        "   ",
        "(调质)",
        None,
        123,
        "45Cr",          # 不可误匹配到 45钢 或 40Cr
        "HPb59-1",       # 含铅易切削黄铜不可误匹配到 H59
        "6061T6",        # 缺连字符不可模糊猜成 6061
        "不锈钢",        # 宽泛大类不可乱猜成 304
        "铝合金",
        "TC4钛合金",
        "未知高分子XYZ",
    ],
)
def test_unknown_material_returns_none_without_guessing(unknown):
    assert gb_materials.lookup_material(unknown) is None
    assert gb_materials.estimate_weight_kg(100.0, unknown) is None
    assert gb_materials.estimate_weight_detail(100.0, unknown) is None
    assert gb_materials.select_sw_candidate(unknown) is None


def test_sw_candidate_locale_handling_and_empty_entries():
    # 45钢优先选跨中英文同名的 DIN 库条目
    c_45 = gb_materials.select_sw_candidate("45钢(调质)", locale="invariant")
    assert c_45 is not None
    assert c_45["library"] == "SolidWorks DIN Materials"
    assert c_45["effective_name"] == "1.0503 (C45)"

    # ZG230-450 仅在主库有非同名对照：invariant 返回 None，zh/en 各自返回本地化真名
    assert gb_materials.select_sw_candidate("ZG230-450", locale="invariant") is None
    c_zg_en = gb_materials.select_sw_candidate("ZG230-450", locale="en")
    c_zg_zh = gb_materials.select_sw_candidate("ZG230-450", locale="zh")
    assert c_zg_en["effective_name"] == "Cast Carbon Steel"
    assert c_zg_zh["effective_name"] == "铸造碳钢"

    # ZL104 已修正为铸造铝硅镁合金（而非 Alumina）
    c_zl104 = gb_materials.select_sw_candidate("ZL104", locale="invariant")
    assert c_zl104 is not None
    assert c_zl104["effective_name"] == "AA356.0-F"

    # 新增 5083 / 5A06 / T2 / PA66 实机校验候选
    assert gb_materials.select_sw_candidate("5083", locale="invariant")["effective_name"] == "3.3547 (EN-AW 5083)"
    assert gb_materials.select_sw_candidate("LF6", locale="invariant")["effective_name"] == "3.3545 (EN-AW 5086)"
    assert gb_materials.select_sw_candidate("紫铜", locale="invariant")["effective_name"] == "2.0060 (Cu-ETP)"
    assert gb_materials.select_sw_candidate("PA66", locale="invariant") is None
    assert gb_materials.select_sw_candidate("PA66", locale="en")["effective_name"] == "Nylon 101"
    assert gb_materials.select_sw_candidate("PA66", locale="zh")["effective_name"] == "尼龙 101"

    # 默认库确实缺失的牌号保持空候选，同时保留密度用于算重
    for missing_sw in ("Cr12MoV", "GCr15", "ZL102"):
        assert gb_materials.select_sw_candidate(missing_sw) is None
        assert gb_materials.estimate_weight_kg(100.0, missing_sw) is not None

    with pytest.raises(ValueError):
        gb_materials.select_sw_candidate("45钢", locale="jp")


def test_estimate_weight_kg_and_detail():
    # 100 cm³ 45钢 (7.85 g/cm³) -> 0.785 kg
    assert gb_materials.estimate_weight_kg(100.0, "45钢(调质)") == pytest.approx(0.785, abs=1e-6)
    # 250 cm³ 6061 铝 (2.70 g/cm³) -> 0.675 kg
    assert gb_materials.estimate_weight_kg(250.0, "6061-T6") == pytest.approx(0.675, abs=1e-6)
    # 0 体积合法返回 0.0
    assert gb_materials.estimate_weight_kg(0.0, "ABS") == 0.0

    detail = gb_materials.estimate_weight_detail(100.0, "  ht 200 ")
    assert detail is not None
    assert detail["canonical_gb"] == "HT200"
    assert detail["density_g_cm3"] == 7.2
    assert detail["weight_g"] == pytest.approx(720.0, abs=1e-6)
    assert detail["weight_kg"] == pytest.approx(0.72, abs=1e-6)

    with pytest.raises(ValueError):
        gb_materials.estimate_weight_kg(-1.0, "45钢")
    with pytest.raises(ValueError):
        gb_materials.estimate_weight_kg(float("nan"), "45钢")
    with pytest.raises(TypeError):
        gb_materials.estimate_weight_kg(True, "45钢")  # type: ignore[arg-type]


def test_returned_dicts_are_isolated_from_cache():
    hit = gb_materials.lookup_material("45钢")
    assert hit is not None
    hit["density_g_cm3"] = 999.0
    hit["sw_candidates"].clear()

    fresh = gb_materials.lookup_material("45钢")
    assert fresh is not None
    assert fresh["density_g_cm3"] == 7.85
    assert len(fresh["sw_candidates"]) >= 1


def test_cli_main_lookup_and_weight(capsys):
    rc = gb_materials.main(["45钢(调质)", "--volume", "100", "--locale", "invariant"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "45钢" in out
    assert "1.0503 (C45)" in out
    assert "0.7850 kg" in out

    rc_miss = gb_materials.main(["未知牌号XYZ"])
    assert rc_miss == 2
