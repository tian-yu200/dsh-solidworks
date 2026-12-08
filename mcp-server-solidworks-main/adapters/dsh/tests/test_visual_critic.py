"""Unit tests for visual_critic.py and section/mask enhancements in drawing_comparison.py."""

import base64
import json
import math
import time

import pytest
from PIL import Image, ImageDraw

from drawing_comparison import (
    FALLBACK_PANELS,
    LANDSCAPE_PANELS,
    PORTRAIT_PANELS,
    SECTION_PANELS_1,
    SECTION_PANELS_2,
    SECTION_ROW_HEIGHT,
    SHEET_SIZE,
    create_comparison_sheet,
    extract_foreground_mask,
    section_panel_rects,
)
from visual_critic import (
    analyze_view_silhouettes,
    build_adversarial_view_checklist,
    critic_config_from_env,
    run_independent_visual_critic,
)

BG_CAD = (232, 236, 242)  # typical light SolidWorks graphics-area background (luminance > 230)
INK_DARK = (24, 28, 34)


def _save_canvas(path, size=(400, 400), bg=BG_CAD, draw_fn=None):
    img = Image.new("RGB", size, bg)
    if draw_fn is not None:
        draw_fn(ImageDraw.Draw(img))
    img.save(path, format="PNG")
    return path


def _make_views(tmp_path):
    colors = {
        "front": (220, 40, 40),
        "top": (40, 180, 60),
        "left": (40, 80, 220),
        "isometric": (190, 40, 190),
    }
    paths = {}
    for name, color in colors.items():
        p = tmp_path / f"{name}.png"
        Image.new("RGB", (160, 120), color).save(p)
        paths[name] = p
    return paths, colors


# ---------------------------------------------------------------------------
# 1. drawing_comparison.py: extract_foreground_mask + section_paths support
# ---------------------------------------------------------------------------


def test_extract_foreground_mask_crops_ink_and_handles_empty(tmp_path):
    blank = Image.new("RGB", (200, 150), BG_CAD)
    mask, bbox = extract_foreground_mask(blank)
    assert mask is None and bbox is None

    img_path = _save_canvas(
        tmp_path / "rect.png",
        size=(300, 200),
        draw_fn=lambda d: d.rectangle((40, 30, 139, 109), fill=INK_DARK),
    )
    mask, bbox = extract_foreground_mask(img_path)
    assert bbox == (40, 30, 140, 110)
    assert mask is not None and mask.size == (100, 80)
    assert mask.histogram()[255] == 100 * 80


def test_comparison_sheet_without_sections_is_identical_backward_compatible(tmp_path):
    drawing = tmp_path / "drawing.png"
    Image.new("RGB", (1200, 800), (230, 210, 40)).save(drawing)
    views, colors = _make_views(tmp_path)

    out_default = tmp_path / "default.png"
    out_none = tmp_path / "none.png"
    out_empty = tmp_path / "empty.png"

    create_comparison_sheet(drawing, views, out_default)
    create_comparison_sheet(drawing, views, out_none, section_paths=None)
    create_comparison_sheet(drawing, views, out_empty, section_paths={})

    with Image.open(out_default) as img_def, Image.open(out_none) as img_none, Image.open(out_empty) as img_emp:
        assert img_def.size == SHEET_SIZE == (1568, 980)
        assert img_def.tobytes() == img_none.tobytes() == img_emp.tobytes()
        for name, color in colors.items():
            x0, y0, x1, y1 = LANDSCAPE_PANELS[name]
            assert img_def.getpixel(((x0 + x1) // 2, (y0 + y1) // 2)) == color


def test_comparison_sheet_with_one_and_two_sections(tmp_path):
    drawing = tmp_path / "drawing_portrait.png"
    Image.new("RGB", (800, 1200), (230, 210, 40)).save(drawing)
    views, colors = _make_views(tmp_path)

    sec_aa = tmp_path / "sec_aa.png"
    sec_bb = tmp_path / "sec_bb.png"
    sec_cc = tmp_path / "sec_cc.png"
    Image.new("RGB", (200, 120), (30, 150, 170)).save(sec_aa)
    Image.new("RGB", (200, 120), (170, 90, 30)).save(sec_bb)
    Image.new("RGB", (200, 120), (90, 90, 90)).save(sec_cc)

    # 1 section view
    out_one = tmp_path / "sheet_1sec.png"
    create_comparison_sheet(drawing, views, out_one, section_paths={"A-A": str(sec_aa)})
    with Image.open(out_one) as sheet:
        assert sheet.size == (SHEET_SIZE[0], SHEET_SIZE[1] + SECTION_ROW_HEIGHT)
        assert sheet.width == 1568 and max(sheet.size) == 1568
        # Top drawing + 4 views remain in exact original coordinates.
        for name, color in colors.items():
            x0, y0, x1, y1 = PORTRAIT_PANELS[name]
            assert sheet.getpixel(((x0 + x1) // 2, (y0 + y1) // 2)) == color
        sx0, sy0, sx1, sy1 = SECTION_PANELS_1[0]
        assert sheet.getpixel(((sx0 + sx1) // 2, (sy0 + sy1) // 2)) == (30, 150, 170)

    # 2 section views (plus a 3rd ignored cleanly by MAX_SECTION_PANELS=2 cap)
    out_two = tmp_path / "sheet_2sec.png"
    create_comparison_sheet(
        None,
        views,
        out_two,
        section_paths={"A-A": str(sec_aa), "剖视 B-B": str(sec_bb), "C-C": str(sec_cc)},
    )
    with Image.open(out_two) as sheet:
        assert sheet.size == (SHEET_SIZE[0], SHEET_SIZE[1] + SECTION_ROW_HEIGHT)
        for name, color in colors.items():
            x0, y0, x1, y1 = FALLBACK_PANELS[name]
            assert sheet.getpixel(((x0 + x1) // 2, (y0 + y1) // 2)) == color
        r0, r1 = SECTION_PANELS_2
        assert sheet.getpixel(((r0[0] + r0[2]) // 2, (r0[1] + r0[3]) // 2)) == (30, 150, 170)
        assert sheet.getpixel(((r1[0] + r1[2]) // 2, (r1[1] + r1[3]) // 2)) == (170, 90, 30)

    # Missing/unreadable section path degrades cleanly to standard 1568x980 sheet.
    out_missing_sec = tmp_path / "sheet_missing_sec.png"
    create_comparison_sheet(drawing, views, out_missing_sec, section_paths={"A-A": str(tmp_path / "nope.png")})
    with Image.open(out_missing_sec) as sheet:
        assert sheet.size == SHEET_SIZE

    assert len(section_panel_rects(0)) == 0
    assert len(section_panel_rects(1)) == 1
    assert len(section_panel_rects(2)) == 2
    with pytest.raises(ValueError):
        section_panel_rects(3)
    with pytest.raises(ValueError):
        create_comparison_sheet(drawing, views, tmp_path / "bad.png", section_paths=["A-A"])  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 2. analyze_view_silhouettes: synthetic shape metrics + deterministic warnings
# ---------------------------------------------------------------------------


def test_silhouette_solid_and_wireframe_circles(tmp_path):
    solid_p = _save_canvas(
        tmp_path / "front.png",
        draw_fn=lambda d: d.ellipse((50, 50, 350, 350), fill=INK_DARK),
    )
    wire_p = _save_canvas(
        tmp_path / "top.png",
        draw_fn=lambda d: d.ellipse((50, 50, 350, 350), outline=INK_DARK, width=2),
    )
    # Isometric view should be ignored by orthographic analyzer.
    iso_p = _save_canvas(tmp_path / "iso.png")

    report = analyze_view_silhouettes({"front": solid_p, "top": wire_p, "isometric": iso_p})
    assert report["status"] == "ok"
    assert set(report["views"]) == {"front", "top"}
    assert report["warnings"] == []

    for name in ("front", "top"):
        m = report["views"][name]
        assert m["empty"] is False
        assert m["circularity"] >= 0.90, m
        assert 0.95 <= m["aspect_ratio"] <= 1.05, m
        assert 0.74 <= m["fill_ratio"] <= 0.84, m
        assert m["horizontal_symmetry"] >= 0.95 and m["vertical_symmetry"] >= 0.95


def test_silhouette_four_ear_flange_breaks_circularity(tmp_path):
    def draw_four_ear_flange(d):
        d.ellipse((110, 110, 290, 290), fill=INK_DARK)
        for cx, cy in ((200, 68), (200, 332), (68, 200), (332, 200)):
            d.ellipse((cx - 34, cy - 34, cx + 34, cy + 34), fill=INK_DARK)
            d.rectangle(
                (min(cx, 200) - 26, min(cy, 200) - 26, max(cx, 200) + 26, max(cy, 200) + 26),
                fill=INK_DARK,
            )

    p = _save_canvas(tmp_path / "front.png", draw_fn=draw_four_ear_flange)
    report = analyze_view_silhouettes({"front": p}, intent_text="四耳法兰盘 4-ear flange")
    m = report["views"]["front"]
    assert m["circularity"] < 0.80, m
    assert m["fill_ratio"] < 0.65, m
    # Because the built part genuinely has 4 ears, NO suspicious-full-circle warning should fire!
    assert not any(w["code"] == "SILHOUETTE_SUSPICIOUS_FULL_CIRCLE" for w in report["warnings"])


def test_silhouette_flat_cut_d_shape_and_l_bracket(tmp_path):
    def draw_d_shape(d):
        d.ellipse((50, 50, 350, 350), fill=INK_DARK)
        d.rectangle((290, 0, 400, 400), fill=BG_CAD)

    def draw_l_bracket(d):
        d.rectangle((50, 50, 130, 350), fill=INK_DARK)
        d.rectangle((50, 270, 350, 350), fill=INK_DARK)

    d_path = _save_canvas(tmp_path / "front.png", draw_fn=draw_d_shape)
    l_path = _save_canvas(tmp_path / "left.png", draw_fn=draw_l_bracket)

    report = analyze_view_silhouettes(
        {"front": d_path, "left": l_path},
        intent_text="右侧切平 flat cut 法兰",
    )
    dm = report["views"]["front"]
    assert dm["aspect_ratio"] < 0.90
    assert dm["horizontal_symmetry"] < 0.85
    assert dm["vertical_symmetry"] >= 0.95

    lm = report["views"]["left"]
    assert lm["fill_ratio"] < 0.55
    assert lm["circularity"] < 0.55
    assert lm["horizontal_symmetry"] < 0.60 and lm["vertical_symmetry"] < 0.60

    # Actual D-shape has a real flat cut -> must NOT falsely warn full circle!
    assert not any(w["code"] == "SILHOUETTE_SUSPICIOUS_FULL_CIRCLE" for w in report["warnings"])


def test_silhouette_empty_warning(tmp_path):
    blank = _save_canvas(tmp_path / "front.png")
    speck = _save_canvas(
        tmp_path / "top.png",
        size=(400, 300),
        draw_fn=lambda d: d.rectangle((10, 10, 13, 13), fill=INK_DARK),  # 16 px / 120000 = 0.013% < 0.1%
    )
    report = analyze_view_silhouettes({"front": blank, "top": speck}, expect_bbox_mm=[100, 50, 20])
    assert report["views"]["front"]["empty"] is True
    assert report["views"]["top"]["empty"] is True
    codes = [(w["view"], w["code"]) for w in report["warnings"]]
    assert ("front", "SILHOUETTE_EMPTY") in codes
    assert ("top", "SILHOUETTE_EMPTY") in codes
    # Empty views must not cascade into bogus aspect-mismatch warnings.
    assert not any(w["code"] == "SILHOUETTE_ASPECT_MISMATCH" for w in report["warnings"])


def test_silhouette_aspect_mismatch_and_graph_expect_fallback(tmp_path):
    # Expect bbox [100, 100, 20] -> valid projected ratios are {1.0, 5.0}.
    ok_square = _save_canvas(
        tmp_path / "top.png",
        draw_fn=lambda d: d.rectangle((50, 50, 349, 349), fill=INK_DARK),  # 300x300 -> 1.0
    )
    ok_thin = _save_canvas(
        tmp_path / "front.png",
        draw_fn=lambda d: d.rectangle((50, 170, 349, 229), fill=INK_DARK),  # 300x60 -> 5.0
    )
    bad_mid = _save_canvas(
        tmp_path / "left.png",
        draw_fn=lambda d: d.rectangle((50, 125, 349, 274), fill=INK_DARK),  # 300x150 -> 2.0 (impossible!)
    )
    graph = {"expect": {"bbox_mm": [100, 20, 100]}, "nodes": []}
    report = analyze_view_silhouettes({"front": ok_thin, "top": ok_square, "left": bad_mid}, graph=graph)

    aspect_warns = [w for w in report["warnings"] if w["code"] == "SILHOUETTE_ASPECT_MISMATCH"]
    assert len(aspect_warns) == 1
    assert aspect_warns[0]["view"] == "left"
    assert aspect_warns[0]["details"]["rendered_long_short_ratio"] == pytest.approx(2.0, rel=0.02)


@pytest.mark.parametrize(
    "intent_text,expected_term",
    [
        ("四耳法兰盘，厚20mm", "四耳"),
        ("圆形法兰外圆斜切一侧", "斜切"),
        ("底座右侧切平", "切平"),
        ("4-ear mounting flange with bolt holes", "ear"),
        ("circular flange with mounting lugs", "mounting lugs"),
        ("circular flange with 2 lugs", "lugs"),
        ("round boss with flat cut on side", "flat cut"),
    ],
)
def test_silhouette_suspicious_full_circle_detects_t410_and_t505(tmp_path, intent_text, expected_term):
    # Model erroneously built a full uninterrupted round disk.
    full_circle = _save_canvas(
        tmp_path / "front.png",
        draw_fn=lambda d: d.ellipse((50, 50, 350, 350), fill=INK_DARK),
    )
    report = analyze_view_silhouettes({"front": full_circle}, intent_text=intent_text)
    warns = [w for w in report["warnings"] if w["code"] == "SILHOUETTE_SUSPICIOUS_FULL_CIRCLE"]
    assert len(warns) == 1, report
    assert warns[0]["view"] == "front"
    assert expected_term in warns[0]["details"]["matched_terms"]


def test_silhouette_suspicious_full_circle_avoids_english_substring_false_positives(tmp_path):
    full_circle = _save_canvas(
        tmp_path / "front.png",
        draw_fn=lambda d: d.ellipse((50, 50, 350, 350), fill=INK_DARK),
    )
    rounded_square = _save_canvas(
        tmp_path / "top.png",
        draw_fn=lambda d: d.rounded_rectangle((50, 50, 350, 350), radius=24, fill=INK_DARK),
    )
    # "bearing", "linear", "clearance", "gear", "plug" contain substrings "ear"/"lug" — must NOT trigger!
    report_benign = analyze_view_silhouettes(
        {"front": full_circle},
        intent_text="bearing housing with clearance holes, linear_pattern, gear shaft plug",
    )
    assert report_benign["warnings"] == []

    # Rounded square is NOT a full circle (fill_ratio ~0.99, circularity < 0.90).
    report_sq = analyze_view_silhouettes({"top": rounded_square}, intent_text="四耳法兰盘")
    assert not any(w["code"] == "SILHOUETTE_SUSPICIOUS_FULL_CIRCLE" for w in report_sq["warnings"])

    # Breaking-circle cue inside graph dimension_ledger still triggers on a full circle!
    graph = {
        "dimension_ledger": [{"id": "d1", "label": "四耳安装耳中心距", "value": 80}],
        "nodes": [],
    }
    report_ledger = analyze_view_silhouettes({"front": full_circle}, graph=graph)
    assert any(w["code"] == "SILHOUETTE_SUSPICIOUS_FULL_CIRCLE" for w in report_ledger["warnings"])


def test_silhouette_analysis_is_fast_on_large_renders(tmp_path):
    paths = {}
    for name in ("front", "top", "left"):
        paths[name] = _save_canvas(
            tmp_path / f"{name}.png",
            size=(1200, 900),
            draw_fn=lambda d: d.ellipse((350, 200, 850, 700), outline=INK_DARK, width=2),
        )
    t0 = time.perf_counter()
    report = analyze_view_silhouettes(paths, expect_bbox_mm=[100, 100, 100])
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert report["status"] == "ok"
    assert elapsed_ms < 500.0  # typically ~25-45 ms on 3 large views


# ---------------------------------------------------------------------------
# 3. build_adversarial_view_checklist
# ---------------------------------------------------------------------------


def test_adversarial_checklist_for_revolve_cut_and_loft_graphs():
    # Minimal / empty input still yields 3..6 sharp baseline checks.
    base_checks = build_adversarial_view_checklist()
    assert 3 <= len(base_checks) <= 6

    # Revolve (360 deg) + cut/hole + loft/sweep graph
    graph = {
        "nodes": [
            {"id": "sk1", "type": "sketch", "profile": [{"kind": "circle", "diameter": 0.1}]},
            {"id": "rev1", "type": "revolve", "operation": "boss", "angle": 2 * math.pi},
            {"id": "cut1", "type": "extrude", "operation": "cut", "depth": 0.02},
            {"id": "loft1", "type": "loft", "sections": ["sk_a", "sk_b"]},
        ]
    }
    checks = build_adversarial_view_checklist(graph=graph)
    assert 3 <= len(checks) <= 6
    joined = "\n".join(checks)
    assert "破圆" in joined or "斜切" in joined or "凸耳" in joined
    assert "切除" in joined or "内腔" in joined or "台阶" in joined
    assert "放样" in joined or "扫描" in joined or "接缝" in joined

    # Circular boss extrude + sweep (as JSON string) + silhouette warning included first!
    graph_json = json.dumps({
        "nodes": [
            {"id": "sk_flange", "type": "sketch", "profile": [{"kind": "circle", "diameter": 0.12}]},
            {"id": "ext_boss", "type": "extrude", "operation": "boss", "sketch": "sk_flange", "depth": 0.02},
            {"id": "sw1", "type": "sweep", "profile": "sk_p", "path": "sk_path"},
            {"id": "h1", "type": "hole", "diameter": 0.01, "depth": "through_all"},
        ]
    })
    sil_report = {
        "status": "ok",
        "views": {},
        "warnings": [
            {
                "code": "SILHOUETTE_SUSPICIOUS_FULL_CIRCLE",
                "severity": "high",
                "view": "top",
                "message": "top view is circular",
                "details": {"circularity": 0.99, "matched_terms": ["四耳"]},
            },
            {
                "code": "SILHOUETTE_ASPECT_MISMATCH",
                "severity": "high",
                "view": "left",
                "message": "left mismatch",
                "details": {"rendered_long_short_ratio": 2.0, "valid_pair_ratios": [1.0, 5.0, 5.0]},
            },
        ],
    }
    warn_checks = build_adversarial_view_checklist(graph=graph_json, silhouette_report=sil_report)
    assert 3 <= len(warn_checks) <= 6
    assert "SILHOUETTE_SUSPICIOUS_FULL_CIRCLE" in warn_checks[0]
    assert "SILHOUETTE_ASPECT_MISMATCH" in warn_checks[1]
    assert any("放样" in c or "扫描" in c for c in warn_checks)


# ---------------------------------------------------------------------------
# 4. critic_config_from_env & run_independent_visual_critic
# ---------------------------------------------------------------------------


def test_critic_config_from_env(monkeypatch):
    for var in (
        "DSH_SW_CRITIC_API_URL",
        "DSH_SW_CRITIC_API_KEY",
        "DSH_SW_CRITIC_MODEL",
        "DSH_SW_CRITIC_TIMEOUT_S",
    ):
        monkeypatch.delenv(var, raising=False)

    assert critic_config_from_env() is None

    # Only URL set -> still None
    monkeypatch.setenv("DSH_SW_CRITIC_API_URL", "https://critic.example/v1/chat/completions")
    assert critic_config_from_env() is None

    # URL + MODEL set -> returns config with default timeout
    monkeypatch.setenv("DSH_SW_CRITIC_MODEL", "vision-critic-v1")
    monkeypatch.setenv("DSH_SW_CRITIC_API_KEY", "sk-test-secret")
    cfg = critic_config_from_env()
    assert cfg == {
        "api_url": "https://critic.example/v1/chat/completions",
        "api_key": "sk-test-secret",
        "model": "vision-critic-v1",
        "timeout_s": 45.0,
    }

    # Custom timeout and invalid timeout fallback
    monkeypatch.setenv("DSH_SW_CRITIC_TIMEOUT_S", "12.5")
    assert critic_config_from_env()["timeout_s"] == 12.5
    monkeypatch.setenv("DSH_SW_CRITIC_TIMEOUT_S", "not-a-number")
    assert critic_config_from_env()["timeout_s"] == 45.0


def test_independent_critic_skipped_when_unconfigured(tmp_path, monkeypatch):
    monkeypatch.delenv("DSH_SW_CRITIC_API_URL", raising=False)
    monkeypatch.delenv("DSH_SW_CRITIC_MODEL", raising=False)
    img = _save_canvas(tmp_path / "sheet.png")
    called = []

    def fail_if_called(*args, **kwargs):
        called.append((args, kwargs))
        raise AssertionError("http_post must not be called when critic is unconfigured")

    res = run_independent_visual_critic(img, http_post=fail_if_called)
    assert res["status"] == "SKIPPED"
    assert res["reason"] == "critic_not_configured"
    assert res["findings"] == []
    assert not called


def test_independent_critic_pass_and_payload_isolation(tmp_path):
    img = _save_canvas(tmp_path / "comparison.png", size=(64, 48))
    expected_b64 = base64.b64encode(img.read_bytes()).decode("ascii")
    captured = {}

    class FakeResp:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps({
                                "verdict": "PASS",
                                "summary": "All orthographic views match the source engineering drawing.",
                                "findings": [],
                            })
                        }
                    }
                ]
            }

    def fake_post(url, *, headers, json, timeout):
        captured.update(url=url, headers=headers, json=json, timeout=timeout)
        return FakeResp()

    cfg = {
        "api_url": "https://critic.local/v1/chat/completions",
        "api_key": "tok-123",
        "model": "gpt-vision-qa",
        "timeout_s": 20.0,
    }
    checklist = ["Check whether flange has 4 ears instead of a full circle.", "Check step orientation."]
    res = run_independent_visual_critic(
        img,
        checklist=checklist,
        expect_summary="Envelope ~100x100x20 mm",
        config=cfg,
        http_post=fake_post,
    )

    assert res["status"] == "PASS"
    assert res["model"] == "gpt-vision-qa"
    assert res["critical_count"] == 0
    assert res["findings"] == []
    assert res["elapsed_s"] >= 0.0

    # Verify stateless isolation: only system + user messages, base64 PNG + checklist, ZERO Feature Graph!
    assert captured["url"] == cfg["api_url"]
    assert captured["headers"]["Authorization"] == "Bearer tok-123"
    assert captured["timeout"] == 20.0
    payload = captured["json"]
    assert payload["model"] == "gpt-vision-qa"
    assert len(payload["messages"]) == 2
    assert payload["messages"][0]["role"] == "system"
    user_parts = payload["messages"][1]["content"]
    assert user_parts[0]["type"] == "text"
    assert checklist[0] in user_parts[0]["text"]
    assert checklist[1] in user_parts[0]["text"]
    assert "Envelope ~100x100x20 mm" in user_parts[0]["text"]
    assert user_parts[1]["image_url"]["url"] == "data:image/png;base64," + expected_b64
    serialized_payload = json.dumps(payload)
    assert "schema_version" not in serialized_payload
    assert '"nodes"' not in serialized_payload


def test_independent_critic_fail_with_fenced_markdown_json_and_escalation(tmp_path):
    img = _save_canvas(tmp_path / "comparison.png", size=(64, 48))
    cfg = {"api_url": "https://critic.local/v1/chat/completions", "model": "qa-v2"}

    fenced_reply = (
        "Here is my independent visual inspection:\n"
        "```json\n"
        "{\n"
        '  "verdict": "FAIL",\n'
        '  "summary": "Top view is a full round disk instead of a 4-ear flange.",\n'
        '  "findings": [\n'
        '    {"view": "top", "category": "ear_or_lug", "drawing_shows": "4 mounting ears", '
        '"model_shows": "full circular flange", "severity": "critical"},\n'
        '    {"view": "front", "category": "unknown_cat", "drawing_shows": "R2 fillet note", '
        '"model_shows": "sharp corner", "severity": "minor"}\n'
        "  ]\n"
        "}\n"
        "```\n"
    )

    res = run_independent_visual_critic(
        img,
        config=cfg,
        http_post=lambda url, **kw: {"choices": [{"message": {"content": fenced_reply}}]},
    )
    assert res["status"] == "FAIL"
    assert res["critical_count"] == 1
    assert len(res["findings"]) == 2
    assert res["findings"][0]["category"] == "ear_or_lug"
    assert res["findings"][0]["severity"] == "critical"
    assert res["findings"][1]["category"] == "other"  # unknown category normalized cleanly

    # Contradictory verdict="PASS" with a critical finding escalates to FAIL (also tests list content format).
    contradictory = {
        "choices": [
            {
                "message": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps({
                                "verdict": "PASS",
                                "summary": "Looks ok except reversed step",
                                "findings": [
                                    {
                                        "view": "left",
                                        "category": "step_direction",
                                        "drawing_shows": "step on right",
                                        "model_shows": "step on left",
                                        "severity": "critical",
                                    }
                                ],
                            }),
                        }
                    ]
                }
            }
        ]
    }
    res_esc = run_independent_visual_critic(img, config=cfg, http_post=lambda url, **kw: contradictory)
    assert res_esc["status"] == "FAIL"
    assert res_esc["critical_count"] == 1


def test_independent_critic_graceful_errors_never_raise(tmp_path):
    img = _save_canvas(tmp_path / "comparison.png", size=(64, 48))
    cfg = {"api_url": "https://critic.local/v1/chat/completions", "model": "qa-v2"}

    # 1. Missing image file
    res_missing = run_independent_visual_critic(tmp_path / "missing.png", config=cfg)
    assert res_missing["status"] == "ERROR" and "not_found" in res_missing["reason"]
    assert res_missing["findings"] == []

    # 2. Network/HTTP exception
    def boom(*args, **kwargs):
        raise ConnectionError("endpoint unreachable")

    res_net = run_independent_visual_critic(img, config=cfg, http_post=boom)
    assert res_net["status"] == "ERROR" and "ConnectionError" in res_net["reason"]
    assert res_net["findings"] == []

    # 3. HTTP 500 response
    class Http500:
        status_code = 502

        def raise_for_status(self):
            raise RuntimeError("502 Bad Gateway")

    res_502 = run_independent_visual_critic(img, config=cfg, http_post=lambda *a, **kw: Http500())
    assert res_502["status"] == "ERROR" and "502" in res_502["reason"]

    # 4. Malformed non-JSON assistant text
    res_bad_json = run_independent_visual_critic(
        img,
        config=cfg,
        http_post=lambda *a, **kw: {"choices": [{"message": {"content": "I cannot decide right now."}}]},
    )
    assert res_bad_json["status"] == "ERROR" and "parse" in res_bad_json["reason"]

    # 5. Invalid verdict value
    res_bad_verdict = run_independent_visual_critic(
        img,
        config=cfg,
        http_post=lambda *a, **kw: {
            "choices": [{"message": {"content": json.dumps({"verdict": "MAYBE", "summary": "x", "findings": []})}}]
        },
    )
    assert res_bad_verdict["status"] == "ERROR" and "invalid critic verdict" in res_bad_verdict["reason"]


def test_critic_config_from_env_key_env_and_dotenv_fallback(tmp_path, monkeypatch):
    for var in (
        "DSH_SW_CRITIC_API_URL",
        "DSH_SW_CRITIC_API_KEY",
        "DSH_SW_CRITIC_API_KEY_ENV",
        "DSH_SW_CRITIC_MODEL",
        "DSH_SW_CRITIC_TIMEOUT_S",
        "DSH_HOME",
        "CUSTOM_GATEWAY_KEY",
    ):
        monkeypatch.delenv(var, raising=False)

    monkeypatch.setenv("DSH_SW_CRITIC_API_URL", "http://127.0.0.1:8080/v1/chat/completions")
    monkeypatch.setenv("DSH_SW_CRITIC_MODEL", "custom/vision-model")
    monkeypatch.setenv("DSH_SW_CRITIC_API_KEY_ENV", "CUSTOM_GATEWAY_KEY")

    # 1. Reads from $DSH_HOME/.env when process env does not have CUSTOM_GATEWAY_KEY
    (tmp_path / ".env").write_text('CUSTOM_GATEWAY_KEY="local-gw-secret"\n', encoding="utf-8")
    monkeypatch.setenv("DSH_HOME", str(tmp_path))
    cfg = critic_config_from_env()
    assert cfg is not None
    assert cfg["api_key"] == "local-gw-secret"

    # 2. Process env takes precedence over .env file
    monkeypatch.setenv("CUSTOM_GATEWAY_KEY", "env-override-secret")
    assert critic_config_from_env()["api_key"] == "env-override-secret"

    # 3. Direct DSH_SW_CRITIC_API_KEY takes highest precedence
    monkeypatch.setenv("DSH_SW_CRITIC_API_KEY", "direct-secret")
    assert critic_config_from_env()["api_key"] == "direct-secret"


def test_loopback_url_detection():
    from visual_critic import _is_loopback_url

    assert _is_loopback_url("http://127.0.0.1:8080/v1/chat/completions") is True
    assert _is_loopback_url("http://localhost:8080/v1/chat/completions") is True
    assert _is_loopback_url("http://[::1]:8080/v1/chat/completions") is True
    assert _is_loopback_url("https://api.openai.com/v1/chat/completions") is False
