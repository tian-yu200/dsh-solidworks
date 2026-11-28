# -*- coding: utf-8 -*-
"""探测工程图 PDF 的文字层与矢量路径，判断是扫描件还是 CAD 直接导出的电子版。

独立工具模块，仅依赖仓库已安装的 pypdfium2。
提供函数 probe_pdf_text(pdf_path) -> dict。
"""
from __future__ import annotations

import os
from typing import Any, Dict, List, Tuple

import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c

_OBJ_PATH = int(pdfium_c.FPDF_PAGEOBJ_PATH)
_OBJ_IMAGE = int(pdfium_c.FPDF_PAGEOBJ_IMAGE)


def _inspect_page(page) -> Tuple[int, str, int, int]:
    """提取单页 (字符数, 文本内容, 矢量路径数, 位图图像数)，显式释放 textpage。"""
    cnt = 0
    text = ""
    tp = None
    try:
        tp = page.get_textpage()
        text = tp.get_text_bounded() or ""
        cnt = int(tp.count_chars())
    except Exception:
        cnt, text = 0, ""
    finally:
        if tp is not None:
            try:
                tp.close()
            except Exception:
                pass

    path_count = 0
    image_count = 0
    try:
        for obj in page.get_objects():
            otype = getattr(obj, "type", None)
            if otype == _OBJ_PATH:
                path_count += 1
            elif otype == _OBJ_IMAGE:
                image_count += 1
    except Exception:
        pass

    return cnt, str(text), path_count, image_count


def _classify_page(char_count: int, path_count: int, image_count: int) -> str:
    """结合文字层与页面对象分类单页：vector（电子版）或 scanned（扫描图片页）。

    兼容两类真实工程图边界：
    1) AutoCAD SHX 字体或转曲线导出的真 CAD 矢量图：char_count == 0，但 path_count > 0 且无扫描位图 -> vector；
    2) 扫描仪位图附带隐藏 OCR/水印字且无任何 CAD 矢量线条：image_count > 0 且 path_count == 0 -> scanned。
    """
    if path_count > 0:
        return "vector"
    if char_count > 0 and image_count == 0:
        return "vector"
    return "scanned"


def probe_pdf_text(pdf_path: str) -> Dict[str, Any]:
    """读取 PDF 文字层与页面矢量对象，判断工程图 PDF 类型。

    返回 kind：
    - "vector"  ：电子版（带文字层或 CAD 矢量路径曲线）
    - "scanned" ：扫描件（整份均为位图/无矢量图形无文字层）
    - "mixed"   ：混合文档（部分页为电子矢量、部分页为扫描图片）
    - "empty"   ：空 PDF（0 页）
    """
    if not os.path.isfile(pdf_path):
        return {
            "status": "error",
            "error_code": "FILE_NOT_FOUND",
            "message": "文件不存在: %s" % pdf_path,
        }

    try:
        pdf = pdfium.PdfDocument(pdf_path)
    except Exception as e:
        return {
            "status": "error",
            "error_code": "PDF_READ_ERROR",
            "message": "PDF 无法解析（可能损坏或已加密）: %s" % e,
        }

    try:
        page_count = len(pdf)
        per_page: List[Dict[str, Any]] = []
        total_chars = 0
        total_paths = 0
        total_images = 0
        pages_with_text = 0
        vector_pages = 0
        sample_text = ""

        for i in range(page_count):
            page = pdf[i]
            try:
                cnt, text, path_cnt, img_cnt = _inspect_page(page)
            finally:
                try:
                    page.close()
                except Exception:
                    pass

            stripped = text.strip()
            has_text = len(stripped) > 0
            page_kind = _classify_page(len(stripped), path_cnt, img_cnt)
            if page_kind == "vector":
                vector_pages += 1

            per_page.append({
                "page": i + 1,
                "kind": page_kind,
                "char_count": cnt,
                "has_text": has_text,
                "path_count": path_cnt,
                "image_count": img_cnt,
                "sample": stripped[:80],
            })
            total_chars += cnt
            total_paths += path_cnt
            total_images += img_cnt
            if has_text:
                pages_with_text += 1
                if not sample_text:
                    sample_text = stripped
    finally:
        try:
            pdf.close()
        except Exception:
            pass

    if page_count == 0:
        kind = "empty"
    elif vector_pages == page_count:
        kind = "vector"
    elif vector_pages == 0:
        kind = "scanned"
    else:
        kind = "mixed"

    return {
        "status": "ok",
        "source_path": os.path.abspath(pdf_path),
        "page_count": page_count,
        "kind": kind,
        "is_scanned": kind == "scanned",
        "has_text_layer": pages_with_text > 0,
        "total_char_count": total_chars,
        "total_path_count": total_paths,
        "total_image_count": total_images,
        "pages_with_text": pages_with_text,
        "sample_text": sample_text[:200],
        "per_page": per_page,
    }


if __name__ == "__main__":
    import json
    import sys

    if len(sys.argv) < 2:
        print("用法: python pdf_vector_probe.py <pdf文件路径>")
        sys.exit(1)
    print(json.dumps(probe_pdf_text(sys.argv[1]), ensure_ascii=False, indent=2))
