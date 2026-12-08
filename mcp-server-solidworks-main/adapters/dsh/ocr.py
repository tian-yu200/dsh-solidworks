"""Windows built-in OCR (Windows.Media.Ocr) for drawing text — no installs.

Optional aid for small dimension text. Directly view the original drawing first;
OCR is a candidate table, not an obligatory first pass or verified geometry.

ENGINE CHOICE. Windows.Media.Ocr ships with Windows 10/11, so there is no pip/npm package and
nothing to install. It is a WinRT API, and the access route matters:

  * PowerShell 7 cannot project WinRT types here (CsWinRT needs the .winmd references, and Add-Type
    refuses them), so pwsh is NOT used.
  * Windows PowerShell 5.1 CAN, with the type-accelerator syntax
    `[Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]`. Its async
    results are awaited through the generic `System.WindowsRuntimeSystemExtensions.AsTask` overload
    found by reflection — the well-known PowerShell "Await" helper. That is what _HELPER does.
  * Python has no WinRT projection in this venv and WinRT is not reachable through pywin32's COM
    dispatch, so the engine is driven out-of-process through powershell.exe.

CONSTRAINT FOUND EMPIRICALLY: StorageFile.GetFileFromPathAsync fails on a path containing non-ASCII
characters or spaces (it throws a bare "value does not fall within the expected range"). The helper
therefore always receives an ASCII-only copy of the image, which this module makes.
"""
import json
import os
import shutil
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

from PIL import Image

import intake
from image_source import is_dxf, resolve_image_path
from intake import _open_source

_DEFAULT_OPEN_SOURCE = _open_source
MAX_PDF_VECTOR_TEXTS = 1000

# The helper is kept as text (not a separate file) so the adapter stays a single deployable tree
# and the exact engine calls are reviewable next to the Python that parses them.
_HELPER = r'''
param([Parameter(Mandatory=$true)][string]$Path, [Parameter(Mandatory=$true)][string]$OutFile)
$ErrorActionPreference = "Stop"
try {
    Add-Type -AssemblyName System.Runtime.WindowsRuntime
    [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime] | Out-Null
    [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics, ContentType = WindowsRuntime] | Out-Null
    [Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime] | Out-Null
    [Windows.Storage.Streams.IRandomAccessStream, Windows.Foundation, ContentType = WindowsRuntime] | Out-Null
} catch [System.PlatformNotSupportedException] {
    Write-Error ("PLATFORM_NOT_SUPPORTED: " + $_.Exception.Message)
    exit 2
}
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
function Await($op, $type) {
    $task = $asTaskGeneric.MakeGenericMethod($type).Invoke($null, @($op))
    $task.Wait(-1) | Out-Null
    $task.Result
}
$file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($Path)) ([Windows.Storage.StorageFile])
$stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
$decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if ($null -eq $engine) {
    $avail = @([Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages)
    $preferred = $avail | Where-Object { $_.LanguageTag -like 'zh*' -or $_.LanguageTag -like 'en*' } | Select-Object -First 1
    if ($null -eq $preferred -and $avail.Count -gt 0) { $preferred = $avail[0] }
    if ($null -ne $preferred) {
        $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($preferred)
    }
}
if ($null -eq $engine) { throw "NO_OCR_LANGUAGE_PACK: no OCR engine for user profile or installed recognizer languages" }
$result = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
$rows = @()
foreach ($line in @($result.Lines)) {
    $words = @($line.Words)
    if ($words.Length -eq 0) { continue }
    $x0 = [double]::MaxValue; $y0 = [double]::MaxValue; $x1 = -1.0; $y1 = -1.0
    foreach ($w in $words) {
        $r = $w.BoundingRect
        if ([double]$r.X -lt $x0) { $x0 = [double]$r.X }
        if ([double]$r.Y -lt $y0) { $y0 = [double]$r.Y }
        if (([double]$r.X + [double]$r.Width) -gt $x1) { $x1 = [double]$r.X + [double]$r.Width }
        if (([double]$r.Y + [double]$r.Height) -gt $y1) { $y1 = [double]$r.Y + [double]$r.Height }
    }
    # NOTE: Windows.Media.Ocr exposes NO per-text confidence (OcrWord carries only Text and
    # BoundingRect). The field is emitted as null rather than invented — a made-up score would
    # tell the model to trust a guess.
    $rows += [pscustomobject]@{
        text = [string]$line.Text
        box = @([math]::Round($x0,1), [math]::Round($y0,1), [math]::Round($x1,1), [math]::Round($y1,1))
    }
}
$payload = [pscustomobject]@{
    lang = $engine.RecognizerLanguage.LanguageTag
    width = $decoder.PixelWidth
    height = $decoder.PixelHeight
    lines = $rows
}
$json = $payload | ConvertTo-Json -Depth 6 -Compress
[System.IO.File]::WriteAllText($OutFile, $json, (New-Object System.Text.UTF8Encoding($false)))
Write-Output ("WROTE " + $OutFile + " lines=" + $rows.Count)
'''

# Windows OCR refuses images above this on the long edge; we stay well under it.
MAX_OCR_EDGE = 4000
# Small text is the whole problem: upscaling before OCR is what turns 6-px digits into readable
# ones. 2x is the sweet spot measured here — 3x gains nothing and costs time.
UPSCALE = 2


class OcrUnavailable(RuntimeError):
    """The engine or its helper could not run (not a drawing error)."""


_OCR_FALLBACK_GUIDANCE = (
    "Windows 内置 OCR 在当前机器不可用（它是可选辅助工具，不是图纸尺寸缺失）："
    "请直接查看原图并使用 read_drawing_region 裁图放大读取尺寸，不要再重试 read_drawing_text。"
)


def _format_ocr_unavailable(detail):
    raw = (detail or "").strip()
    if "PlatformNotSupportedException" in raw or "PLATFORM_NOT_SUPPORTED" in raw:
        reason = "Windows WinRT OCR projection is not supported in this runtime/OS build (PlatformNotSupportedException)"
    elif "NO_OCR_LANGUAGE_PACK" in raw or "no OCR engine" in raw or "no OCR recognizer" in raw:
        reason = "no Windows OCR recognizer language pack is installed"
    else:
        reason = "the OCR helper produced no result"
    snippet = (" [%s]" % raw[:240]) if raw else ""
    return "OCR_UNAVAILABLE: %s.%s %s" % (reason, snippet, _OCR_FALLBACK_GUIDANCE)


def _windows_powershell():
    """Resolve 64-bit Windows PowerShell 5.1 explicitly so pwsh/.NET Core never hijacks WinRT."""
    if os.name != "nt":
        raise OcrUnavailable(
            _format_ocr_unavailable("PLATFORM_NOT_SUPPORTED: Windows.Media.Ocr requires Windows 10/11")
        )
    sys_root = os.environ.get("SystemRoot") or r"C:\Windows"
    for sub in ("Sysnative", "System32"):
        candidate = Path(sys_root) / sub / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        if candidate.is_file():
            return str(candidate)
    found = shutil.which("powershell.exe") or shutil.which("powershell")
    if not found:
        raise OcrUnavailable(_format_ocr_unavailable("Windows PowerShell 5.1 executable not found"))
    return found


def engine_languages():
    """The OCR languages installed on this machine, as tags (['en-US', ...])."""
    ps_exe = _windows_powershell()
    ps = (
        "try { "
        "Add-Type -AssemblyName System.Runtime.WindowsRuntime; "
        "[Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime] | Out-Null; "
        "([Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages | "
        "ForEach-Object { $_.LanguageTag }) -join ',' "
        "} catch [System.PlatformNotSupportedException] { "
        "Write-Error ('PLATFORM_NOT_SUPPORTED: ' + $_.Exception.Message); exit 2 }"
    )
    try:
        out = subprocess.run(
            [ps_exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", ps],
            capture_output=True,
            text=True,
            timeout=60,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise OcrUnavailable(_format_ocr_unavailable("could not query the OCR engine: %s" % exc))
    if out.returncode != 0 and ("PlatformNotSupportedException" in (out.stderr or "") or "PLATFORM_NOT_SUPPORTED" in (out.stderr or "")):
        raise OcrUnavailable(_format_ocr_unavailable(out.stderr))
    tags = [t.strip() for t in (out.stdout or "").strip().split(",") if t.strip()]
    if not tags:
        raise OcrUnavailable(
            _format_ocr_unavailable(out.stderr or "NO_OCR_LANGUAGE_PACK: no OCR recognizer language is installed")
        )
    return tags


def _ascii_copy(path, workdir):
    """A copy of `path` under an ASCII-only name.

    StorageFile.GetFileFromPathAsync throws on a path with non-ASCII characters (a Chinese file
    name is the common case for the user's drawings), so the helper never sees the original name.
    """
    suffix = Path(path).suffix.lower() or ".png"
    target = Path(workdir) / ("src" + suffix)
    shutil.copyfile(path, target)
    return target


def _prepare(path, workdir, rotate=0):
    """An ASCII copy, upscaled and optionally rotated, as PNG. Returns (Path, scale)."""
    with Image.open(path) as image:
        image = image.convert("RGB")
        width, height = image.size
        scale = 1
        longest = max(width, height)
        if longest * UPSCALE <= MAX_OCR_EDGE:
            scale = UPSCALE
        elif longest < MAX_OCR_EDGE:
            scale = max(1, MAX_OCR_EDGE // longest)
        if scale > 1:
            image = image.resize((width * scale, height * scale), Image.LANCZOS)
        if rotate:
            # PIL rotates counter-clockwise; expand so nothing is cropped.
            image = image.rotate(rotate, expand=True)
        target = Path(workdir) / ("in_%d.png" % rotate)
        image.save(target, format="PNG")
        return target, scale


def _run_helper(image_path, workdir, timeout=180):
    ps_exe = _windows_powershell()
    helper = Path(workdir) / "ocr.ps1"
    helper.write_text(_HELPER, encoding="utf-8")
    out = Path(workdir) / "out.json"
    try:
        proc = subprocess.run(
            [ps_exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-File", str(helper), "-Path", str(image_path), "-OutFile", str(out)],
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise OcrUnavailable(_format_ocr_unavailable(str(exc)))
    if not out.exists():
        raise OcrUnavailable(
            _format_ocr_unavailable((proc.stderr or proc.stdout or "").strip()[:400])
        )
    try:
        return json.loads(out.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise OcrUnavailable(_format_ocr_unavailable("invalid OCR JSON output: %s" % exc))


def _to_source_box(box, scale, rotate, out_size, src_size):
    """A box in the pre-processed image mapped back to SOURCE pixels.

    The image was upscaled by `scale`, then rotated (PIL, expand=True). Undo both in order: first
    divide by the scale, then rotate the point back around the rotated canvas.
    """
    x0, y0, x1, y1 = [float(v) / scale for v in box]
    if not rotate:
        return [x0, y0, x1, y1]
    ow, oh = out_size
    sw, sh = src_size
    pts = [(x0, y0), (x1, y0), (x0, y1), (x1, y1)]
    mapped = []
    # PIL rotate(a) turns the image COUNTER-CLOCKWISE, and expand=True swaps the canvas size for
    # 90/270. A point at rotated-canvas (X, Y) therefore came from the source point below — the
    # INVERSE of the forward map. Getting this backwards puts every vertical dimension in the
    # wrong grid cell, which is worse than not reading it.
    for (x, y) in pts:
        if rotate == 90:      # forward: (x,y) -> (y, W-x)   =>  inverse: (X,Y) -> (W-Y, X)
            mapped.append((sw - y, x))
        elif rotate == 270:   # forward: (x,y) -> (H-y, x)   =>  inverse: (Y, H-X)
            mapped.append((y, sh - x))
        else:
            mapped.append((x, y))
    xs = [p[0] for p in mapped]
    ys = [p[1] for p in mapped]
    return [min(xs), min(ys), max(xs), max(ys)]


def _dxf_facts_to_texts(facts):
    """Derive a normalized texts[] table from extract_dxf_facts() output for callers expecting texts[]."""
    out = []
    for dim in facts.get("dimensions") or []:
        display = (dim.get("text") or "").strip()
        if not display and dim.get("actual_measurement_mm") is not None:
            display = str(dim["actual_measurement_mm"])
        if not display:
            continue
        out.append({
            "text": display,
            "raw": display,
            "box": None,
            "grid_cell": None,
            "rotation": 0,
            "confidence": 1.0,
            "source": "dxf_dimension",
            "entity_type": dim.get("entity_type") or "DIMENSION",
            "layer": dim.get("layer") or "",
            "actual_measurement_mm": dim.get("actual_measurement_mm"),
            "pos_mm": dim.get("pos_mm"),
        })
    for item in facts.get("texts") or []:
        display = (item.get("text") or "").strip()
        if not display:
            continue
        out.append({
            "text": display,
            "raw": display,
            "box": None,
            "grid_cell": None,
            "rotation": 0,
            "confidence": 1.0,
            "source": "dxf_text",
            "entity_type": item.get("entity_type") or "TEXT",
            "layer": item.get("layer") or "",
            "pos_mm": item.get("pos_mm"),
        })
    return out


def read_dxf(path, page=1):
    """Extract deterministic CAD dimensions, text annotations and geometry from a local DXF file."""
    intake._check_page(page)
    if page != 1:
        raise RuntimeError(f"PAGE_NOT_APPLICABLE: {path} is a DXF drawing, not a PDF; omit page.")
    try:
        size_bytes = Path(path).stat().st_size
    except OSError as exc:
        raise RuntimeError(f"FILE_UNREADABLE: cannot read {path}: {exc}")
    if size_bytes > intake.MAX_SOURCE_BYTES:
        raise RuntimeError(
            f"IMAGE_FILE_TOO_LARGE: {path} is {size_bytes} B, over the {intake.MAX_SOURCE_BYTES} B limit."
        )
    started = time.time()
    try:
        import dxf_extractor
    except ImportError as exc:
        raise RuntimeError(f"DXF_SUPPORT_MISSING: ezdxf/dxf_extractor is unavailable: {exc}")
    facts = dxf_extractor.extract_dxf_facts(str(path))
    if not isinstance(facts, dict) or facts.get("status") != "ok":
        code = (facts or {}).get("error_code") or "DXF_PARSE_ERROR"
        message = (facts or {}).get("message") or f"failed to parse DXF: {path}"
        raise RuntimeError(f"{code}: {message}")
    return {
        "source_kind": "dxf",
        "resolved_path": str(path),
        "dxf_facts": facts,
        "lang": None,
        "source_pixels": None,
        "texts": _dxf_facts_to_texts(facts),
        "elapsed_s": round(time.time() - started, 2),
        "pdf": None,
    }


def _pdf_rect_to_pixels(page, rect, src_size):
    """Map PDF page rect (left, bottom, right, top) into rendered PNG pixels [x0, y0, x1, y1]."""
    import ctypes
    import pypdfium2.raw as pdfium_c

    width, height = int(src_size[0]), int(src_size[1])
    if width <= 0 or height <= 0:
        return None
    left, bottom, right, top = rect
    xs = []
    ys = []
    for px_pt, py_pt in ((left, bottom), (right, bottom), (left, top), (right, top)):
        dx = ctypes.c_int()
        dy = ctypes.c_int()
        ok = pdfium_c.FPDF_PageToDevice(
            page.raw, 0, 0, width, height, 0,
            float(px_pt), float(py_pt),
            ctypes.byref(dx), ctypes.byref(dy),
        )
        if not ok:
            return None
        xs.append(dx.value)
        ys.append(dy.value)
    x0 = max(0, min(width, min(xs)))
    y0 = max(0, min(height, min(ys)))
    x1 = max(0, min(width, max(xs)))
    y1 = max(0, min(height, max(ys)))
    return [round(float(x0), 1), round(float(y0), 1), round(float(x1), 1), round(float(y1), 1)]


def _extract_pdf_page_vector_texts(pdf_path, page_number, src_size):
    """Extract structured vector text lines + rendered-pixel boxes from 1-based `page_number`."""
    import pypdfium2 as pdfium

    items = []
    doc = pdfium.PdfDocument(str(pdf_path))
    try:
        if page_number < 1 or page_number > len(doc):
            return items
        page = doc[page_number - 1]
        try:
            tp = page.get_textpage()
            try:
                rect_count = int(tp.count_rects())
                for idx in range(rect_count):
                    if len(items) >= MAX_PDF_VECTOR_TEXTS:
                        break
                    try:
                        rect = tp.get_rect(idx)
                        raw_txt = tp.get_text_bounded(*rect) or ""
                    except Exception:  # noqa: BLE001
                        continue
                    lines = [ln.strip() for ln in raw_txt.splitlines() if ln.strip()]
                    if not lines:
                        continue
                    box = None
                    try:
                        box = _pdf_rect_to_pixels(page, rect, src_size)
                    except Exception:  # noqa: BLE001
                        box = None
                    cell = _grid_cell(box, src_size) if box is not None else None
                    for line in lines:
                        if len(items) >= MAX_PDF_VECTOR_TEXTS:
                            break
                        items.append({
                            "text": line,
                            "raw": line,
                            "box": box,
                            "grid_cell": cell,
                            "rotation": 0,
                            "confidence": 1.0,
                            "source": "pdf_text_layer",
                        })
                if not items:
                    full_text = tp.get_text_bounded() or ""
                    for line in full_text.splitlines():
                        cleaned = line.strip()
                        if not cleaned:
                            continue
                        if len(items) >= MAX_PDF_VECTOR_TEXTS:
                            break
                        items.append({
                            "text": cleaned,
                            "raw": cleaned,
                            "box": None,
                            "grid_cell": None,
                            "rotation": 0,
                            "confidence": 1.0,
                            "source": "pdf_text_layer",
                        })
            finally:
                try:
                    tp.close()
                except Exception:  # noqa: BLE001
                    pass
        finally:
            try:
                page.close()
            except Exception:  # noqa: BLE001
                pass
    finally:
        try:
            doc.close()
        except Exception:  # noqa: BLE001
            pass
    return items


def _extract_pdf_vector_layer(pdf_path, page_number, src_size):
    """Probe a PDF and extract structured vector text lines for `page_number`. Never raises."""
    try:
        import pdf_vector_probe
        probe = pdf_vector_probe.probe_pdf_text(str(pdf_path))
    except Exception:  # noqa: BLE001
        return None, []
    if not isinstance(probe, dict) or probe.get("status") != "ok":
        return None, []
    page_info = None
    for entry in probe.get("per_page") or []:
        if entry.get("page") == page_number:
            page_info = entry
            break
    page_has_text = bool(page_info.get("has_text")) if page_info is not None else bool(probe.get("has_text_layer"))
    vector_probe = {
        "kind": probe.get("kind"),
        "has_text_layer": page_has_text,
        "document_has_text_layer": bool(probe.get("has_text_layer")),
        "page_kind": page_info.get("kind") if page_info is not None else probe.get("kind"),
        "page_char_count": int(page_info.get("char_count", 0)) if page_info is not None else 0,
        "page_path_count": int(page_info.get("path_count", 0)) if page_info is not None else 0,
        "page_image_count": int(page_info.get("image_count", 0)) if page_info is not None else 0,
    }
    vector_texts = []
    if page_has_text:
        try:
            vector_texts = _extract_pdf_page_vector_texts(pdf_path, page_number, src_size)
        except Exception:  # noqa: BLE001
            vector_texts = []
    return vector_probe, vector_texts


def read_text(image_path, rotations=(0, 90, 270), page=1):
    """Extract drawing text via DXF vector facts, PDF vector text layer, and/or Windows OCR.

    For DXF drawings, returns deterministic CAD vector facts directly (no OCR needed).
    For PDF drawings, probes the vector/text layer for the requested page and attaches
    `vector_probe` + `vector_texts`; if Windows OCR is unavailable on a page with a genuine
    electronic vector text layer, falls back cleanly to `source_kind="pdf_vector"` instead of
    failing. Pure scanned PDFs and raster images preserve existing `OcrUnavailable` behavior.
    """
    if _open_source is _DEFAULT_OPEN_SOURCE:
        intake._check_page(page)
        resolved = resolve_image_path(image_path, intake.INTAKE_ROOT.parent.parent)
        if is_dxf(resolved):
            return read_dxf(resolved, page=page)

    path, validated_image, pdf = _open_source(image_path, page)
    src_size = validated_image.size
    validated_image.close()
    started = time.time()

    vector_probe = None
    vector_texts = None
    has_genuine_vector_text = False
    if pdf and pdf.get("path"):
        vector_probe, vector_texts = _extract_pdf_vector_layer(
            pdf["path"], pdf.get("page", page), src_size
        )
        has_genuine_vector_text = bool(
            vector_probe and vector_probe.get("page_kind") == "vector" and vector_texts
        )

    workdir = tempfile.mkdtemp(prefix="ocr_")
    try:
        merged = []
        lang = None
        try:
            for rotate in rotations:
                prepared, scale = _prepare(path, workdir, rotate)
                with Image.open(prepared) as out_img:
                    out_size = out_img.size
                payload = _run_helper(prepared, workdir)
                lang = lang or payload.get("lang")
                for row in payload.get("lines") or []:
                    text = (row.get("text") or "").strip()
                    if not text:
                        continue
                    box = _to_source_box(row.get("box") or [0, 0, 0, 0], scale, rotate,
                                         out_size, src_size)
                    norm = _normalise(text)
                    raw_box = list(row.get("box") or [0, 0, 0, 0])
                    merged.append({"text": norm, "raw": text, "box": box, "raw_box": raw_box,
                                   "grid_cell": _grid_cell(box, src_size),
                                   "rotation": rotate,
                                   "confidence": row.get("confidence")})
        except OcrUnavailable as exc:
            if has_genuine_vector_text:
                return {
                    "source_kind": "pdf_vector",
                    "lang": None,
                    "source_pixels": list(src_size),
                    "texts": vector_texts,
                    "vector_probe": vector_probe,
                    "vector_texts": vector_texts,
                    "ocr_fallback_reason": str(exc),
                    "elapsed_s": round(time.time() - started, 2),
                    "pdf": pdf,
                }
            raise

        result = {
            "lang": lang,
            "source_pixels": list(src_size),
            "texts": _merge(merged, src_size),
            "elapsed_s": round(time.time() - started, 2),
            "pdf": pdf,
        }
        if pdf and vector_probe is not None:
            result["source_kind"] = "pdf_hybrid" if has_genuine_vector_text else "pdf_ocr"
            result["vector_probe"] = vector_probe
            result["vector_texts"] = vector_texts
        return result
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


GRID_COLUMNS = "ABCDEFGH"
GRID_ROWS = 6


def _grid_cell(box, size):
    """The A-H x 1-6 cell that holds the box's CENTRE — the same grid the overview draws."""
    width, height = size
    cx = (box[0] + box[2]) / 2.0
    cy = (box[1] + box[3]) / 2.0
    col = min(len(GRID_COLUMNS) - 1, max(0, int(cx / (width / len(GRID_COLUMNS)))))
    row = min(GRID_ROWS - 1, max(0, int(cy / (height / GRID_ROWS))))
    return "%s%d" % (GRID_COLUMNS[col], row + 1)


# Look-alikes the engine returns for drawing symbols. Digits and ASCII are never touched: a
# wrong "O" -> "0" would invent a dimension, so only the characters BELOW are mapped, and the
# raw text stays next to the normalised one for the model to check.
_SYMBOLS = {
    "Ø": "Ø", "φ": "Ø", "⌀": "Ø", "o": "Ø",
    "Ф": "Ø", "ø": "Ø",
    "×": "×", "x": "×", "✕": "×",
    "±": "±", "°": "°",
}


def _normalise(text):
    """Repair the dimension symbols the OCR misreads, leaving digits and letters alone.

    Only a symbol POSITION is rewritten: an 'o' immediately before digits at the START of a token
    is a diameter sign ('o20' -> 'Ø20'), which is the single most common drawing-text misread.
    """
    import re as _re
    out = _re.sub(r"(?<![A-Za-z0-9])[oO](?=\d)", "Ø", text)
    # The other half of the same misread: a LEADING ZERO before digits is a diameter sign the
    # engine turned into '0' ("020H7" is "Ø20H7"). Only a zero at the START of a token that has
    # more digits after it, and only when the rest is a plausible size, is rewritten — a real
    # value like "0.5" or a datum "0" must survive untouched.
    out = _re.sub(r"(?<![A-Za-z0-9.])0(?=\d{1,3}(?:\.\d+)?(?:[A-Za-z]|$))", "Ø", out)
    return out


def _centre(box):
    return ((box[0] + box[2]) / 2.0, (box[1] + box[3]) / 2.0)


def _merge(items, src_size):
    """Drop a rotated duplicate of a text the upright pass already found in the same place."""
    def same_place(a, b):
        ax, ay = _centre(a)
        bx, by = _centre(b)
        width, height = src_size
        return abs(ax - bx) < width * 0.02 and abs(ay - by) < height * 0.02

    # Compare the box the OCR REPORTED (in its own rotated canvas), not the source-mapped one: a
    # 90-degree pass reports a vertical dimension at a completely different place in the rotated
    # image, so comparing mapped boxes would never match and every duplicate would survive.
    def raw_centre(item):
        b = item.get("raw_box") or item["box"]
        return ((b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0)

    kept = []
    for item in items:
        if item["rotation"] != 0:
            cx, cy = raw_centre(item)
            duplicate = False
            for k in kept:
                if k["rotation"] != 0:
                    continue
                kx, ky = raw_centre(k)
                if abs(cx - kx) <= 12 and abs(cy - ky) <= 12:
                    duplicate = True
                    break
            if duplicate:
                continue
        kept.append(item)
    return kept


def result_payload(image_path, page=1):
    """The one-line JSON the MCP tool returns (no image: the answer is the TEXT/vector table).

    Dispatches DXF files directly to deterministic CAD vector extraction, augments PDFs with
    `vector_probe` + `vector_texts` (and falls back cleanly to PDF vector text if Windows OCR
    is unavailable on a vector text page), and preserves the compact OCR table for images.
    """
    data = read_text(image_path, page=page)
    texts = data["texts"]
    pdf = data["pdf"]
    source_kind = data.get("source_kind")

    if source_kind == "dxf":
        payload = {
            "status": "completed",
            "risk": "read",
            "action": "dxf_facts",
            "source_kind": "dxf",
            "image_path": data.get("resolved_path") or str(Path(image_path)),
            "dxf_facts": data["dxf_facts"],
            "text_count": len(texts),
            "elapsed_s": data["elapsed_s"],
            "texts": texts,
            "read_next": (
                "Deterministic CAD vector facts extracted directly from DXF (EXPLICIT ground truth "
                "in mm; not OCR candidates). Use dxf_facts (dimensions, texts, bbox_mm, circles/arcs, "
                "closed_polylines) as authoritative CAD geometry and dimensions; check any warnings "
                "(e.g. unitless $INSUNITS or truncation) and ask only for genuinely missing constraints."
            ),
        }
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    if source_kind == "pdf_vector":
        vector_texts = data["vector_texts"]
        payload = {
            "status": "completed",
            "risk": "read",
            "action": "pdf_vector_text",
            "source_kind": "pdf_vector",
            "image_path": str(Path(image_path)),
            **({"pdf": {k: v for k, v in pdf.items() if k != "pages"}} if pdf else {}),
            "source_pixels": data["source_pixels"],
            "ocr_language": None,
            "ocr_fallback_reason": data["ocr_fallback_reason"],
            "vector_probe": data["vector_probe"],
            "vector_texts": vector_texts,
            "vector_text_count": len(vector_texts),
            "text_count": len(texts),
            "elapsed_s": data["elapsed_s"],
            "texts": texts,
            "read_next": (
                "Extracted directly from the electronic PDF text layer (higher-trust EXPLICIT ground "
                "truth; Windows OCR was unavailable and skipped). Verify feature association visually "
                "with read_drawing_region (and check for any SHX/curved annotations not present in the "
                "text layer). Use EXPLICIT / DERIVED (formula and constraints) / USER / UNKNOWN."
            ),
        }
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    vector_probe = data.get("vector_probe")
    vector_texts = data.get("vector_texts")
    has_vector_layer = bool(
        vector_probe and vector_probe.get("page_kind") == "vector" and vector_texts
    )
    if has_vector_layer:
        read_next = (
            "Electronic PDF text layer detected: vector_texts is extracted directly from the PDF "
            "text layer (higher-trust EXPLICIT ground truth; prefer vector_texts over OCR texts[] "
            "for matching labels). OCR texts[] is an optional CANDIDATE supplement (e.g. for "
            "SHX/curved labels): verify against the original image. Use EXPLICIT / DERIVED "
            "(formula and constraints) / USER / UNKNOWN. Combine genuinely missing dimensions and "
            "compact plan approval in one question round. Tool failures are technical failures, "
            "not missing dimensions."
        )
    else:
        read_next = (
            "Optional CANDIDATE table: verify against the original image. Use EXPLICIT / "
            "DERIVED (formula and constraints) / USER / UNKNOWN. Combine genuinely "
            "missing dimensions and compact plan approval in one question round. "
            "Tool failures are technical failures, not missing dimensions."
        )

    payload = {
        "status": "completed",
        "risk": "read",
        "action": "ocr",
        **({"source_kind": source_kind} if source_kind else {}),
        "image_path": str(Path(image_path)),
        # The page list already came with the overview; OCR only names the page it read.
        **({"pdf": {k: v for k, v in pdf.items() if k != "pages"}} if pdf else {}),
        "source_pixels": data["source_pixels"],
        "ocr_language": data["lang"],
        "text_count": len(texts),
        "elapsed_s": data["elapsed_s"],
        "texts": [
            {"text": t["text"], "raw": t["raw"], "box": [round(v, 1) for v in t["box"]],
             "grid_cell": t["grid_cell"], "rotation": t["rotation"],
             "confidence": t["confidence"]}
            for t in texts
        ],
        **({"vector_probe": vector_probe} if vector_probe is not None else {}),
        **({"vector_texts": vector_texts, "vector_text_count": len(vector_texts)}
           if vector_texts is not None else {}),
        "read_next": read_next,
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
