# -*- coding: utf-8 -*-
"""Unit tests for wiring DXF & PDF vector ground-truth extractors into ocr.py and intake.py."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import ezdxf
import pytest
from PIL import Image

HERE = Path(__file__).resolve().parent
ADAPTER = HERE.parent
if str(ADAPTER) not in sys.path:
    sys.path.insert(0, str(ADAPTER))

import image_source  # noqa: E402
import intake  # noqa: E402
import ocr  # noqa: E402
import pdf_vector_probe  # noqa: E402


@pytest.fixture(autouse=True)
def isolated_intake_root(tmp_path, monkeypatch):
    root = tmp_path / "artifacts" / "intake"
    monkeypatch.setattr(intake, "INTAKE_ROOT", root)
    return root


def _build_minimal_pdf(page_specs: list[tuple[bytes, int]]) -> bytes:
    """Build a valid multi-page PDF 1.4 with optional per-page /Rotate using zero extra deps."""
    objs: list[bytes] = []
    page_ids = [4 + 2 * i for i in range(len(page_specs))]
    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objs.append(b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n")
    objs.append(f"2 0 obj\n<< /Type /Pages /Kids [{kids}] /Count {len(page_specs)} >>\nendobj\n".encode("ascii"))
    objs.append(b"3 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n")

    for i, (stream, rotate) in enumerate(page_specs):
        pid = 4 + 2 * i
        cid = pid + 1
        rot_clause = f" /Rotate {rotate}" if rotate else ""
        objs.append(
            f"{pid} 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 200]{rot_clause} "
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


def _build_mixed_pdf(tmp_path: Path) -> Path:
    """Page 1: vector text + border paths. Page 2: pure scanned raster image (no text/paths)."""
    # Build a 1-page scanned PDF first via Pillow, or construct an inline XObject image PDF directly.
    # Minimal 2-page PDF: page 1 has vector text+paths, page 2 draws a 2x2 RGB XObject image.
    img_data = bytes([255, 255, 255] * 4)
    p1_stream = b"BT /F1 12 Tf 40 150 Td (WIDTH 120.5) Tj ET\n20 20 m 260 20 l 260 180 l 20 180 l h S"
    p2_stream = b"q 200 0 0 200 50 0 cm /Im1 Do Q"
    objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [4 0 R 6 0 R] /Count 2 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        b"4 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 200] "
        b"/Resources << /Font << /F1 3 0 R >> >> /Contents 5 0 R >>\nendobj\n",
        f"5 0 obj\n<< /Length {len(p1_stream)} >>\nstream\n".encode("ascii") + p1_stream + b"\nendstream\nendobj\n",
        b"6 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 200] "
        b"/Resources << /XObject << /Im1 8 0 R >> >> /Contents 7 0 R >>\nendobj\n",
        f"7 0 obj\n<< /Length {len(p2_stream)} >>\nstream\n".encode("ascii") + p2_stream + b"\nendstream\nendobj\n",
        f"8 0 obj\n<< /Type /XObject /Subtype /Image /Width 2 /Height 2 /ColorSpace /DeviceRGB "
        f"/BitsPerComponent 8 /Length {len(img_data)} >>\nstream\n".encode("ascii") + img_data + b"\nendstream\nendobj\n",
    ]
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
    path = tmp_path / "mixed.pdf"
    path.write_bytes(bytes(out))
    return path


@pytest.fixture
def sample_dxf(tmp_path: Path) -> Path:
    """Real DXF with linear/diameter DIMENSION entities, circles, lines, polyline and MTEXT."""
    doc = ezdxf.new("R2010", setup=True)
    doc.header["$INSUNITS"] = 4  # millimeters
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (120, 0), (120, 80), (0, 80)], close=True, dxfattribs={"layer": "OUTLINE"})
    msp.add_circle((30, 40), 6, dxfattribs={"layer": "HOLES"})
    msp.add_circle((90, 40), 6, dxfattribs={"layer": "HOLES"})
    msp.add_line((0, 40), (120, 40), dxfattribs={"layer": "CENTER"})
    dim_w = msp.add_linear_dim(base=(60, -15), p1=(0, 0), p2=(120, 0), dxfattribs={"layer": "DIM"})
    dim_w.render()
    dim_d = msp.add_diameter_dim(center=(30, 40), radius=6, angle=45, text="2×<>", dxfattribs={"layer": "DIM"})
    dim_d.render()
    msp.add_mtext("4×%%c6 THRU\\P材料: 45钢", dxfattribs={"insert": (10, 95), "layer": "NOTES"})

    path = tmp_path / "flange_plate.dxf"
    doc.saveas(str(path))
    return path


@pytest.fixture
def vector_text_pdf(tmp_path: Path) -> Path:
    path = tmp_path / "cad_vector.pdf"
    path.write_bytes(
        _build_minimal_pdf([
            (
                b"BT /F1 12 Tf 40 160 Td (DIM 120.5) Tj ET\n"
                b"BT /F1 12 Tf 40 60 Td (DIA 12 H7) Tj ET\n"
                b"20 20 m 260 20 l 260 180 l 20 180 l h S",
                0,
            )
        ])
    )
    return path


@pytest.fixture
def shx_curves_pdf(tmp_path: Path) -> Path:
    path = tmp_path / "shx_curves_only.pdf"
    path.write_bytes(
        _build_minimal_pdf([
            (b"20 20 m 260 20 l 260 180 l 20 180 l h S\n60 60 m 180 60 l S", 0)
        ])
    )
    return path


@pytest.fixture
def scanned_pdf(tmp_path: Path) -> Path:
    path = tmp_path / "scanned_sheet.pdf"
    Image.new("RGB", (300, 200), (255, 255, 255)).save(str(path), "PDF")
    return path


def _force_ocr_unavailable(monkeypatch):
    def boom(*_args, **_kwargs):
        raise ocr.OcrUnavailable("OCR_UNAVAILABLE: forced unavailable in test")

    monkeypatch.setattr(ocr, "_run_helper", boom)


# ---------------------------------------------------------------------------
# 1. DXF wiring in ocr.py
# ---------------------------------------------------------------------------


def test_ocr_result_payload_extracts_dxf_facts_without_windows_ocr(sample_dxf, monkeypatch):
    _force_ocr_unavailable(monkeypatch)
    raw = ocr.result_payload(str(sample_dxf))
    assert "\n" not in raw
    payload = json.loads(raw)

    assert payload["status"] == "completed"
    assert payload["risk"] == "read"
    assert payload["action"] == "dxf_facts"
    assert payload["source_kind"] == "dxf"
    assert "EXPLICIT" in payload["read_next"]
    assert "deterministic" in payload["read_next"].lower()

    facts = payload["dxf_facts"]
    assert facts["status"] == "ok"
    assert facts["insunits"] == "millimeters"
    assert facts["bbox_mm"]["width"] == pytest.approx(120.0, abs=0.01)
    assert facts["bbox_mm"]["height"] == pytest.approx(80.0, abs=0.01)
    assert len(facts["geometry_summary"]["circles"]) == 2
    assert facts["geometry_summary"]["line_count"] == 1

    assert payload["text_count"] == len(payload["texts"])
    assert payload["text_count"] >= 3
    text_values = [row["text"] for row in payload["texts"]]
    assert any("120" in t for t in text_values)
    assert any("2×Ø12" in t for t in text_values)
    assert any("4×Ø6 THRU" in t for t in text_values)
    for row in payload["texts"]:
        assert set(row) >= {"text", "raw", "box", "grid_cell", "rotation", "confidence", "source"}
        assert row["confidence"] == 1.0


def test_ocr_dxf_case_insensitive_extension_and_sha256_attachment(sample_dxf, tmp_path, monkeypatch):
    _force_ocr_unavailable(monkeypatch)

    upper = tmp_path / "UPPER_PART.DXF"
    upper.write_bytes(sample_dxf.read_bytes())
    payload_upper = json.loads(ocr.result_payload(str(upper)))
    assert payload_upper["action"] == "dxf_facts"
    assert payload_upper["source_kind"] == "dxf"

    # Extensionless DSH attachment under file-objects/<2>/<sha256>
    raw_bytes = sample_dxf.read_bytes()
    digest = hashlib.sha256(raw_bytes).hexdigest()
    home = tmp_path / "dsh-home"
    obj = home / "attachments" / "v1" / "file-objects" / digest[:2] / digest
    obj.parent.mkdir(parents=True)
    obj.write_bytes(raw_bytes)
    monkeypatch.setenv("DSH_HOME", str(home))

    assert image_source.is_dxf(obj) is True
    payload_att = json.loads(ocr.result_payload("sha256:" + digest))
    assert payload_att["action"] == "dxf_facts"
    assert payload_att["dxf_facts"]["bbox_mm"]["width"] == pytest.approx(120.0, abs=0.01)


def test_ocr_dxf_corrupt_and_page_refusals(sample_dxf, tmp_path):
    bad = tmp_path / "broken.dxf"
    bad.write_text("not a valid dxf payload", encoding="utf-8")
    with pytest.raises(RuntimeError, match=r"^[A-Z0-9_]+:"):
        ocr.result_payload(str(bad))

    with pytest.raises(RuntimeError, match="PAGE_NOT_APPLICABLE"):
        ocr.result_payload(str(sample_dxf), page=2)


# ---------------------------------------------------------------------------
# 2. Electronic PDF vector text layer wiring & resilience in ocr.py
# ---------------------------------------------------------------------------


def test_ocr_vector_pdf_succeeds_when_windows_ocr_unavailable(vector_text_pdf, monkeypatch):
    _force_ocr_unavailable(monkeypatch)
    raw = ocr.result_payload(str(vector_text_pdf))
    assert "\n" not in raw
    payload = json.loads(raw)

    assert payload["status"] == "completed"
    assert payload["risk"] == "read"
    assert payload["action"] == "pdf_vector_text"
    assert payload["source_kind"] == "pdf_vector"
    assert "OCR_UNAVAILABLE" in payload["ocr_fallback_reason"]
    assert payload["pdf"]["page"] == 1 and "pages" not in payload["pdf"]

    vp = payload["vector_probe"]
    assert vp["kind"] == "vector"
    assert vp["has_text_layer"] is True
    assert vp["page_kind"] == "vector"
    assert vp["page_char_count"] > 0
    assert vp["page_path_count"] >= 1
    assert vp["page_image_count"] == 0

    assert payload["text_count"] == len(payload["texts"]) >= 2
    joined = " ".join(row["text"] for row in payload["texts"])
    assert "DIM 120.5" in joined
    assert "DIA 12 H7" in joined
    assert payload["vector_texts"] == payload["texts"]
    for row in payload["texts"]:
        assert row["source"] == "pdf_text_layer"
        assert row["confidence"] == 1.0
        assert isinstance(row["box"], list) and len(row["box"]) == 4
        assert row["grid_cell"] is not None


def test_ocr_vector_pdf_returns_both_ocr_and_vector_when_ocr_succeeds(vector_text_pdf, monkeypatch):
    def fake_helper(_image_path, _workdir, timeout=180):
        return {
            "lang": "en-US",
            "lines": [{"text": "OCR_ONLY_LABEL", "box": [50, 50, 150, 80]}],
        }

    monkeypatch.setattr(ocr, "_run_helper", fake_helper)
    payload = json.loads(ocr.result_payload(str(vector_text_pdf)))

    assert payload["status"] == "completed"
    assert payload["action"] == "ocr"
    assert payload["source_kind"] == "pdf_hybrid"
    assert payload["ocr_language"] == "en-US"
    assert any(row["text"] == "OCR_ONLY_LABEL" for row in payload["texts"])

    assert payload["vector_probe"]["kind"] == "vector"
    assert payload["vector_probe"]["has_text_layer"] is True
    assert any("DIM 120.5" in row["text"] for row in payload["vector_texts"])
    assert "vector_texts" in payload["read_next"]
    assert "higher-trust" in payload["read_next"]
    assert "CANDIDATE" in payload["read_next"]


def test_ocr_rotated_vector_pdf_boxes_stay_within_rendered_bounds(tmp_path, monkeypatch):
    _force_ocr_unavailable(monkeypatch)
    pdf_path = tmp_path / "rot90.pdf"
    pdf_path.write_bytes(
        _build_minimal_pdf([(b"BT /F1 12 Tf 40 160 Td (R25) Tj ET\n10 10 m 200 10 l S", 90)])
    )
    payload = json.loads(ocr.result_payload(str(pdf_path)))
    assert payload["action"] == "pdf_vector_text"
    w, h = payload["source_pixels"]
    row = payload["vector_texts"][0]
    assert row["text"] == "R25"
    x0, y0, x1, y1 = row["box"]
    assert 0 <= x0 < x1 <= w
    assert 0 <= y0 < y1 <= h
    assert row["grid_cell"][0] in ocr.GRID_COLUMNS


def test_ocr_scanned_pdf_still_raises_ocr_unavailable(scanned_pdf, monkeypatch):
    _force_ocr_unavailable(monkeypatch)
    with pytest.raises(ocr.OcrUnavailable, match="OCR_UNAVAILABLE"):
        ocr.result_payload(str(scanned_pdf))


def test_ocr_shx_curves_only_pdf_without_text_still_raises_ocr_unavailable(shx_curves_pdf, monkeypatch):
    _force_ocr_unavailable(monkeypatch)
    with pytest.raises(ocr.OcrUnavailable, match="OCR_UNAVAILABLE"):
        ocr.result_payload(str(shx_curves_pdf))


def test_ocr_mixed_pdf_page_level_vector_vs_scanned(tmp_path, monkeypatch):
    _force_ocr_unavailable(monkeypatch)
    mixed = _build_mixed_pdf(tmp_path)

    # Page 1 has vector text layer -> falls back cleanly
    p1 = json.loads(ocr.result_payload(str(mixed), page=1))
    assert p1["status"] == "completed"
    assert p1["action"] == "pdf_vector_text"
    assert p1["vector_probe"]["kind"] == "mixed"
    assert p1["vector_probe"]["page_kind"] == "vector"
    assert p1["vector_probe"]["has_text_layer"] is True
    assert any("WIDTH 120.5" in row["text"] for row in p1["texts"])

    # Page 2 is pure scanned bitmap -> must still raise OcrUnavailable
    with pytest.raises(ocr.OcrUnavailable, match="OCR_UNAVAILABLE"):
        ocr.result_payload(str(mixed), page=2)


# ---------------------------------------------------------------------------
# 3. intake.py vector_probe summary on PDF overview & DXF refusal
# ---------------------------------------------------------------------------


def test_intake_vector_pdf_overview_includes_vector_probe_and_guidance(vector_text_pdf):
    _data, meta = intake.read_region(str(vector_text_pdf))
    assert meta["action"] == "overview"
    vp = meta["vector_probe"]
    assert vp == {
        "kind": "vector",
        "has_text_layer": True,
        "pages_with_text": 1,
        "total_path_count": vp["total_path_count"],
        "is_scanned": False,
    }
    assert vp["total_path_count"] >= 1
    assert "read_drawing_text" in meta["read_next"]

    # Crops do not repeat overview-level vector_probe
    _crop_data, crop_meta = intake.read_region(str(vector_text_pdf), "A1")
    assert "vector_probe" not in crop_meta


def test_intake_scanned_pdf_overview_reports_scanned_probe(scanned_pdf):
    _data, meta = intake.read_region(str(scanned_pdf))
    assert meta["vector_probe"]["kind"] == "scanned"
    assert meta["vector_probe"]["has_text_layer"] is False
    assert meta["vector_probe"]["is_scanned"] is True
    assert "Electronic PDF text layer detected" not in meta["read_next"]


def test_intake_pdf_overview_survives_probe_failure(vector_text_pdf, monkeypatch):
    def broken_probe(_path):
        raise RuntimeError("simulated probe crash")

    monkeypatch.setattr(pdf_vector_probe, "probe_pdf_text", broken_probe)
    _data, meta = intake.read_region(str(vector_text_pdf))
    assert meta["status"] == "completed"
    assert "vector_probe" not in meta


def test_intake_plain_png_has_no_vector_probe(tmp_path):
    png = tmp_path / "plain.png"
    Image.new("RGB", (200, 150), (255, 255, 255)).save(png)
    _data, meta = intake.read_region(str(png))
    assert "vector_probe" not in meta


def test_intake_dxf_returns_typed_use_read_drawing_text_error(sample_dxf, tmp_path):
    with pytest.raises(RuntimeError, match="DXF_USE_READ_DRAWING_TEXT") as exc_info:
        intake.read_region(str(sample_dxf))
    assert "read_drawing_text" in str(exc_info.value)

    with pytest.raises(RuntimeError, match="DXF_USE_READ_DRAWING_TEXT"):
        intake.read_regions(str(sample_dxf), ["A1"])

    # Also verify server._image_result maps it cleanly to the typed JSON failure envelope
    spec = importlib.util.spec_from_file_location("dsh_server_dxf_wiring_test", ADAPTER / "server.py")
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    raw = server._image_result(lambda: intake.result_payload(str(sample_dxf)))
    payload = json.loads(raw)
    assert payload["status"] == "failed"
    assert payload["error"]["code"] == "DXF_USE_READ_DRAWING_TEXT"
    assert "read_drawing_text" in payload["error"]["message"]


# ---------------------------------------------------------------------------
# 4. Security guards for DXF paths (URLs & missing files)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("url", [
    "http://example.com/a.dxf",
    "https://example.com/drawing.DXF",
    "file:///tmp/part.dxf",
])
def test_url_rejection_blocks_dxf_urls_in_both_ocr_and_intake(url):
    with pytest.raises(RuntimeError, match="LOCAL_PATH_REQUIRED"):
        ocr.result_payload(url)
    with pytest.raises(RuntimeError, match="LOCAL_PATH_REQUIRED"):
        intake.read_region(url)


def test_missing_dxf_file_rejected_with_file_not_found(tmp_path):
    missing = str(tmp_path / "does_not_exist.dxf")
    with pytest.raises(RuntimeError, match="FILE_NOT_FOUND"):
        ocr.result_payload(missing)
    with pytest.raises(RuntimeError, match="FILE_NOT_FOUND"):
        intake.read_region(missing)
