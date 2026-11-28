# -*- coding: utf-8 -*-
"""pdf_vector_probe 单元测试：零新增依赖构造文字矢量版、纯曲线矢量版与位图扫描件 PDF。"""
from PIL import Image

from pdf_vector_probe import probe_pdf_text


def _build_minimal_pdf(page_streams: list[bytes]) -> bytes:
    """用标准 PDF 1.4 语法生成测试文档，不依赖 reportlab。"""
    objs: list[bytes] = []
    # 1: Catalog, 2: Pages, 3: Helvetica Font
    page_obj_ids = [4 + 2 * i for i in range(len(page_streams))]
    kids = " ".join(f"{pid} 0 R" for pid in page_obj_ids)
    objs.append(b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n")
    objs.append(f"2 0 obj\n<< /Type /Pages /Kids [{kids}] /Count {len(page_streams)} >>\nendobj\n".encode("ascii"))
    objs.append(b"3 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n")

    for i, stream in enumerate(page_streams):
        pid = 4 + 2 * i
        cid = pid + 1
        objs.append(
            f"{pid} 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 300] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {cid} 0 R >>\nendobj\n".encode("ascii")
        )
        objs.append(
            f"{cid} 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("ascii")
            + stream
            + b"\nendstream\nendobj\n"
        )

    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return bytes(out)


def test_vector_pdf_with_text_layer(tmp_path):
    """常规 CAD 电子版 PDF：既有文字层又有矢量框线。"""
    p = tmp_path / "vector_text.pdf"
    p.write_bytes(
        _build_minimal_pdf([
            b"BT /F1 12 Tf 40 240 Td (DXF-2026 DIA 12 H7) Tj ET\n20 20 m 260 20 l 260 180 l 20 180 l h S"
        ])
    )
    r = probe_pdf_text(str(p))
    assert r["status"] == "ok"
    assert r["kind"] == "vector"
    assert r["is_scanned"] is False
    assert r["has_text_layer"] is True
    assert r["total_char_count"] > 0
    assert r["total_path_count"] >= 1
    assert "DIA 12 H7" in r["sample_text"]


def test_vector_pdf_curves_only_without_text_layer(tmp_path):
    """SHX 字体转轮廓曲线的真 CAD 导出 PDF：无文字层但有矢量路径，不应误判为扫描件。"""
    p = tmp_path / "shx_curves.pdf"
    p.write_bytes(
        _build_minimal_pdf([
            b"20 20 m 260 20 l 260 180 l 20 180 l h S\n60 60 m 180 60 l S\n60 100 m 180 100 l S"
        ])
    )
    r = probe_pdf_text(str(p))
    assert r["status"] == "ok"
    assert r["kind"] == "vector"
    assert r["is_scanned"] is False
    assert r["has_text_layer"] is False
    assert r["total_path_count"] >= 3


def test_scanned_image_pdf(tmp_path):
    """纯图片扫描件 PDF：Pillow 位图导出，无矢量路径、无文字层。"""
    p = tmp_path / "scanned.pdf"
    Image.new("RGB", (200, 200), (255, 255, 255)).save(str(p), "PDF")
    r = probe_pdf_text(str(p))
    assert r["status"] == "ok"
    assert r["kind"] == "scanned"
    assert r["is_scanned"] is True
    assert r["total_char_count"] == 0
    assert r["total_image_count"] == 1


def test_missing_and_corrupt_pdf(tmp_path):
    r_missing = probe_pdf_text(str(tmp_path / "nope.pdf"))
    assert r_missing["status"] == "error"
    assert r_missing["error_code"] == "FILE_NOT_FOUND"

    bad = tmp_path / "bad.pdf"
    bad.write_bytes(b"this is not a pdf at all")
    r_bad = probe_pdf_text(str(bad))
    assert r_bad["status"] == "error"
    assert bool(r_bad.get("error_code"))
