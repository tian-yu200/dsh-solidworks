# -*- coding: utf-8 -*-
"""中国机械加工常用国标材料对照、SolidWorks 候选库名映射与重量估算模块。

纯 Python + 标准库实现，零外部依赖，数据源自同目录下的 ``gb_materials.json``。
"""
from __future__ import annotations

import argparse
import copy
import functools
import json
import math
import re
import sys
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_DATA_PATH = Path(__file__).with_name("gb_materials.json")
_BRACKETS_RE = re.compile(r"\([^()]*\)|\[[^\[\]]*\]|【[^【】]*】|\{[^{}]*\}")
_WHITESPACE_RE = re.compile(r"\s+")
_UNICODE_DASHES_RE = re.compile(r"[\u2010-\u2015\u2212]+")
_VALID_LOCALES = frozenset({"any", "en", "zh", "invariant"})


def normalize_material_name(name: str) -> str:
    """将材料输入做全角转半角、去括号注释、破折号统一、去空白与大写归一。"""
    if not isinstance(name, str):
        return ""
    text = unicodedata.normalize("NFKC", name)
    text = _UNICODE_DASHES_RE.sub("-", text)
    # 循环剥离括号内状态/热处理备注，兼容 ()/（）/[]/【】/{} 及嵌套括号
    while True:
        stripped = _BRACKETS_RE.sub("", text)
        if stripped == text:
            break
        text = stripped
    text = _WHITESPACE_RE.sub("", text)
    return text.upper()


@functools.lru_cache(maxsize=1)
def _load_catalog() -> Tuple[Tuple[Dict[str, Any], ...], Dict[str, Dict[str, Any]]]:
    """读取并索引 gb_materials.json；若存在重复归一化键则立即报错。"""
    raw_rows = json.loads(_DATA_PATH.read_text(encoding="utf-8"))
    if not isinstance(raw_rows, list) or not raw_rows:
        raise ValueError(f"Invalid material catalog at {_DATA_PATH}")

    entries: List[Dict[str, Any]] = []
    index: Dict[str, Dict[str, Any]] = {}
    for row in raw_rows:
        canon = row["canonical_gb"]
        keys = [canon, *row.get("aliases", ())]
        for raw_key in keys:
            norm = normalize_material_name(raw_key)
            if not norm:
                raise ValueError(f"Empty normalized key for material {canon!r} ({raw_key!r})")
            existing = index.get(norm)
            if existing is not None and existing["canonical_gb"] != canon:
                raise ValueError(
                    f"Material key collision on {norm!r}: "
                    f"{existing['canonical_gb']!r} vs {canon!r}"
                )
            index[norm] = row
        entries.append(row)
    return tuple(entries), index


def list_materials() -> List[Dict[str, Any]]:
    """返回全部材料对照条目的深拷贝列表。"""
    entries, _ = _load_catalog()
    return copy.deepcopy(list(entries))


def lookup_material(name: str) -> Optional[Dict[str, Any]]:
    """按国标牌号或常见别名精准查找材料；查不到返回 None，不做模糊猜测。"""
    norm = normalize_material_name(name)
    if not norm:
        return None
    _, index = _load_catalog()
    hit = index.get(norm)
    return copy.deepcopy(hit) if hit is not None else None


def select_sw_candidate(name: str, *, locale: str = "any") -> Optional[Dict[str, Any]]:
    """返回匹配材料最优先的 SolidWorks 候选条目（含 library、name、name_zh 与 effective_name）。"""
    if locale not in _VALID_LOCALES:
        raise ValueError(f"Unsupported locale {locale!r}; expected one of {sorted(_VALID_LOCALES)}")
    mat = lookup_material(name)
    if mat is None:
        return None
    cands = mat.get("sw_candidates") or []
    if locale == "invariant":
        cands = [c for c in cands if c.get("locale_invariant") is True]
    if not cands:
        return None
    chosen = copy.deepcopy(cands[0])
    chosen["effective_name"] = chosen["name_zh"] if locale == "zh" else chosen["name"]
    return chosen


def _validate_volume_cm3(volume_cm3: float) -> float:
    if isinstance(volume_cm3, bool) or not isinstance(volume_cm3, (int, float)):
        raise TypeError(f"volume_cm3 must be a real number, got {type(volume_cm3).__name__}")
    val = float(volume_cm3)
    if not math.isfinite(val) or val < 0.0:
        raise ValueError(f"volume_cm3 must be finite and >= 0, got {volume_cm3!r}")
    return val


def estimate_weight_kg(
    volume_cm3: float,
    material_name: str,
    *,
    digits: int = 6,
) -> Optional[float]:
    """根据体积（cm³）与材料名估算重量（kg）；查不到材料时返回 None。"""
    vol = _validate_volume_cm3(volume_cm3)
    mat = lookup_material(material_name)
    if mat is None:
        return None
    kg = (vol * float(mat["density_g_cm3"])) / 1000.0
    rounded = round(kg, digits)
    return 0.0 if rounded == 0.0 else rounded


def estimate_weight_detail(
    volume_cm3: float,
    material_name: str,
    *,
    digits: int = 6,
) -> Optional[Dict[str, Any]]:
    """返回含标准牌号、密度出处与估算重量（kg/g）的完整算重结果；查不到材料返回 None。"""
    vol = _validate_volume_cm3(volume_cm3)
    mat = lookup_material(material_name)
    if mat is None:
        return None
    density = float(mat["density_g_cm3"])
    weight_g = round(vol * density, digits)
    weight_kg = round((vol * density) / 1000.0, digits)
    return {
        "canonical_gb": mat["canonical_gb"],
        "category": mat["category"],
        "category_zh": mat["category_zh"],
        "volume_cm3": vol,
        "density_g_cm3": density,
        "density_source": mat["density_source"],
        "weight_kg": 0.0 if weight_kg == 0.0 else weight_kg,
        "weight_g": 0.0 if weight_g == 0.0 else weight_g,
        "sw_candidates": mat["sw_candidates"],
        "note": mat["note"],
    }


def main(argv: Optional[List[str]] = None) -> int:
    """命令行入口：查国标牌号、SolidWorks 候选名与按体积估算重量。"""
    parser = argparse.ArgumentParser(description="查询国标材料密度、SolidWorks 候选库名并估算重量")
    parser.add_argument("name", nargs="+", help="材料名，例如 45钢(调质) 或 HT200")
    parser.add_argument("--volume", type=float, metavar="CM3", help="零件体积，单位 cm³")
    parser.add_argument(
        "--locale",
        choices=sorted(_VALID_LOCALES),
        default="any",
        help="SolidWorks 候选名语言模式（默认 any）",
    )
    args = parser.parse_args(argv)

    query = " ".join(args.name)
    mat = lookup_material(query)
    if mat is None:
        print(f"未找到材料：{query}")
        return 2

    print(f"国标牌号：{mat['canonical_gb']}（{mat['category_zh']}）")
    print(f"工程密度：{mat['density_g_cm3']} g/cm³（{mat['density_source']}）")
    cand = select_sw_candidate(query, locale=args.locale)
    if cand is not None:
        print(f"SW 推荐：[{cand['library']}] {cand['effective_name']} ({cand['match_kind']})")
    else:
        print("SW 推荐：无可用匹配（留空待核对）")

    if args.volume is not None:
        try:
            detail = estimate_weight_detail(args.volume, query)
        except (TypeError, ValueError) as exc:
            print(f"错误：{exc}")
            return 2
        assert detail is not None
        print(f"估算重量：{detail['weight_kg']:.4f} kg（{detail['weight_g']:.2f} g @ {args.volume:g} cm³）")
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
