"""End-to-end integration tests for the 4 wired成图率 upgrade modules:
1. Cross-stream repair_policy + pycompiler geometry_solver (radius & 3-point arcs)
2. Orchestrator equivalent-feature reconciliation & prefix-replay partial salvage
3. Orchestrator cross-process ExecutionLease busy refusal without recovery-chain pollution
4. Server + Orchestrator visual critic pipeline (adversarial checklist, external critic FAIL/PASS)
5. Server read_drawing_text deterministic DXF facts & electronic PDF text-layer extraction
"""
import importlib.util
import json
import os
import time
from pathlib import Path

import ezdxf
import pytest
from PIL import Image, ImageDraw

import orchestrator as orchestrator_module
import repair_policy
import visual_critic
from execution_lease import ExecutionLease, ExecutionLeaseBusy


def _dsh_server():
    spec = importlib.util.spec_from_file_location(
        "dsh_adapter_server_hybrid_integration",
        Path(__file__).resolve().parents[1] / "server.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _render_with_shapes(tmp_path, monkeypatch, cad_env, draw_fn=None):
    monkeypatch.setattr(orchestrator_module, "VIEWS_ROOT", tmp_path / "views")

    def handler(tool, params):
        if tool != "render_views":
            return None
        out = []
        for name in params["views"]:
            path = tmp_path / ("%s.png" % name)
            im = Image.new("RGB", (400, 400), (245, 245, 245))
            if draw_fn is not None:
                draw_fn(name, im)
            else:
                draw = ImageDraw.Draw(im)
                draw.rectangle((80, 80, 320, 320), fill=(120, 120, 120), outline=(20, 20, 20), width=3)
            im.save(path)
            out.append({"view": name, "saved": True, "path": str(path)})
        return {
            "status": "COMPLETED",
            "stateVersion": 1,
            "cadState": {"features": [json.dumps({"views": out})]},
        }

    cad_env.backend.call_handler = handler


def test_repair_policy_normalizes_radius_and_three_point_arcs_to_center_form():
    """Radius-form and 3-point arcs representing the same quarter-circle share one design contract."""
    def make_graph(arc_prim):
        return {
            "schema_version": "0.8.0-draft",
            "units": "meters",
            "nodes": [
                {
                    "id": "s1",
                    "type": "sketch",
                    "ref": {"datum": "front"},
                    "profile": [
                        {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.01, "y2": 0.0},
                        arc_prim,
                        {"kind": "line", "x1": 0.0, "y1": 0.01, "x2": 0.0, "y2": 0.0},
                    ],
                },
                {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.01},
            ],
        }

    center_graph = make_graph(
        {"kind": "arc", "cx": 0.0, "cy": 0.0, "x1": 0.01, "y1": 0.0, "x2": 0.0, "y2": 0.01, "dir": 1}
    )
    radius_graph = make_graph(
        {"kind": "arc", "x1": 0.01, "y1": 0.0, "x2": 0.0, "y2": 0.01, "radius": 0.01, "dir": 1}
    )
    mid = 0.01 / (2.0 ** 0.5)
    three_pt_graph = make_graph(
        {"kind": "arc", "x1": 0.01, "y1": 0.0, "xm": mid, "ym": mid, "x2": 0.0, "y2": 0.01}
    )

    c_center = repair_policy.design_contract(center_graph)
    c_radius = repair_policy.design_contract(radius_graph)
    c_three = repair_policy.design_contract(three_pt_graph)

    assert repair_policy.dimensions_equal(c_center, c_radius)
    assert repair_policy.dimensions_equal(c_center, c_three)


def test_orchestrator_equivalent_feature_repair_avoids_false_planned_features_missing(cad_env, tmp_path):
    """Replacing failed box+hole with equivalent rect+extrude(boss) and circle+extrude(cut)
    must NOT leave a false PLANNED_FEATURES_MISSING warning (t504/t508 regression)."""
    env = cad_env
    started = env.orchestrator.begin_job("equivalent repair part")
    jid, tok = started["job_id"], started["job_token"]

    first_graph = {
        "schema_version": "0.8.0-draft",
        "units": "meters",
        "expect": {"bbox_mm": [40, 30, 20]},
        "nodes": [
            {"id": "base", "type": "box", "width": 0.04, "depth": 0.03, "height": 0.02},
            {"id": "h1", "type": "hole", "diameter": 0.01, "depth": "through_all",
             "ref": {"node_face": {"node": "base", "selector": "top"}, "position": "center"}},
        ],
    }
    env.backend.feature_graph_handler = lambda *_: {
        "status": "FAILED",
        "error": {"code": "PLACEMENT_OFF_FACE", "message": "probe"},
        "compiler": {
            "status": "FAILED",
            "nodes_total": 2,
            "nodes_completed": 1,
            "node_log": [
                {"id": "base", "type": "box", "status": "COMPLETED"},
                {"id": "h1", "type": "hole", "status": "FAILED"},
            ],
            "error": {"code": "PLACEMENT_OFF_FACE", "node_id": "h1", "node_type": "hole"},
        },
    }
    failed = env.orchestrator.feature_graph(jid, tok, json.dumps(first_graph), fresh_document=True)
    assert failed["recovery_status"] == "discarded"
    # Prefix salvage metadata should be surfaced on partial execution failure
    salvage = failed["verification"].get("prefix_salvage")
    assert salvage is not None
    assert salvage["completed_prefix_ids"] == ["base"]
    assert salvage["failed_node_id"] == "h1"
    assert "prefix_salvage" in failed["error"]

    # Equivalent repair: box -> rect+extrude(boss), hole -> circle+extrude(cut)
    env.backend.feature_graph_handler = None
    repaired_graph = {
        "schema_version": "0.8.0-draft",
        "units": "meters",
        "expect": {"bbox_mm": [40, 30, 20]},
        "nodes": [
            {"id": "s_base", "type": "sketch", "ref": {"datum": "top"},
             "profile": [{"kind": "rectangle", "width": 0.04, "height": 0.03}]},
            {"id": "e_base", "type": "extrude", "sketch": "s_base", "operation": "boss", "depth": 0.02},
            {"id": "s_hole", "type": "sketch", "ref": {"datum": "top", "offset": 0.02},
             "profile": [{"kind": "circle", "diameter": 0.01}]},
            {"id": "e_hole", "type": "extrude", "sketch": "s_hole", "operation": "cut", "end": "through_all"},
        ],
    }
    evidence = json.dumps({
        "error_code": "PLACEMENT_OFF_FACE",
        "cause": "hole face anchor failed",
        "readback": "base completed, h1 failed",
        "change": "switched to equivalent sketch+extrude boss and circular through-cut",
    })
    rebuilt = env.orchestrator.feature_graph(
        jid, tok, json.dumps(repaired_graph), fresh_document=True, repair_evidence_json=evidence
    )
    assert rebuilt["status"] == "completed", rebuilt

    saved = env.orchestrator.save_or_export(jid, tok, "save", file_path=str(tmp_path / "equiv.SLDPRT"))
    assert saved["status"] == "completed", saved

    finished = env.orchestrator.finish_job(jid, tok)
    warning_codes = [w["code"] for w in finished.get("warnings") or []]
    assert "PLANNED_FEATURES_MISSING" not in warning_codes, finished


def test_orchestrator_build_lease_blocks_concurrent_holder_without_polluting_chain(cad_env, monkeypatch):
    """When another live process holds the SolidWorks build lease, feature_graph fails fast with SOLIDWORKS_BUSY."""
    env = cad_env
    lease_path = env.orchestrator._build_lease_path()
    foreign_payload = {
        "lease_id": "foreign-lease-123",
        "job_id": "other-job-999",
        "pid": os.getpid() + 50000,
        "owner": "other-session",
        "acquired_at": time.time(),
        "expires_at": time.time() + 120.0,
    }
    lease_path.write_text(json.dumps(foreign_payload), encoding="utf-8")

    orig_init = ExecutionLease.__init__

    def fast_lease_init(self, *args, **kwargs):
        kwargs["timeout_s"] = 0.05
        kwargs["poll_interval_s"] = 0.01
        kwargs["pid_alive_fn"] = lambda _pid: True
        return orig_init(self, *args, **kwargs)

    monkeypatch.setattr(ExecutionLease, "__init__", fast_lease_init)

    graph = {
        "schema_version": "0.8.0-draft",
        "units": "meters",
        "expect": {"bbox_mm": [20, 20, 20]},
        "nodes": [{"id": "n1", "type": "box", "width": 0.02, "depth": 0.02, "height": 0.02}],
    }
    with pytest.raises(ExecutionLeaseBusy, match="SOLIDWORKS_BUSY"):
        env.orchestrator.feature_graph("job-1", env.token, json.dumps(graph), fresh_document=True)

    # Recovery chain must remain clean (no fake in_flight attempt recorded)
    with env.store.recovery_chain() as ledger:
        assert ledger.get("active") is None
    lease_path.unlink(missing_ok=True)


def test_visual_critic_fail_caps_finish_job_trust_and_clears_on_pass(tmp_path, monkeypatch, cad_env):
    """Configured external critic FAIL caps finish_job at built_unverified with VISUAL_CRITIC_FAILED;
    a clean rebuild with critic PASS clears the warning."""
    _render_with_shapes(tmp_path, monkeypatch, cad_env)
    drawing = tmp_path / "drawing.png"
    Image.new("RGB", (800, 600), (240, 240, 240)).save(drawing)
    cad_env.job["drawing_path"] = str(drawing)
    cad_env.job["intent"] = "四耳法兰底板建模"
    cad_env.store.save(cad_env.job)

    verdict_box = {"verdict": "FAIL"}

    def fake_critic(sheet_path, *, checklist=None, expect_summary="", config=None, http_post=None):
        assert Path(sheet_path).is_file()
        assert checklist  # adversarial checklist is always passed
        if verdict_box["verdict"] == "FAIL":
            return {
                "status": "FAIL",
                "model": "mock-critic-v1",
                "summary": "Top view is a full circle instead of 4-ear flange",
                "findings": [
                    {
                        "view": "top",
                        "category": "ear_or_lug",
                        "drawing_shows": "4-ear flange",
                        "model_shows": "full circular disk",
                        "severity": "critical",
                    }
                ],
                "critical_count": 1,
                "elapsed_s": 0.12,
            }
        return {
            "status": "PASS",
            "model": "mock-critic-v1",
            "summary": "All views match drawing",
            "findings": [],
            "critical_count": 0,
            "elapsed_s": 0.08,
        }

    monkeypatch.setattr(visual_critic, "run_independent_visual_critic", fake_critic)

    server = _dsh_server()
    graph = json.dumps({
        "schema_version": "0.8.0-draft",
        "units": "meters",
        "expect": {"bbox_mm": [40, 40, 10]},
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "top"},
             "profile": [{"kind": "circle", "diameter": 0.04}]},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.01},
        ],
    })
    _blocks, text = server.submit_feature_graph("job-1", cad_env.token, graph, True)
    built_payload = json.loads(text)
    assert built_payload["status"] == "completed"
    assert built_payload["adversarial_checklist"]
    assert built_payload["independent_critic"]["status"] == "FAIL"

    saved = cad_env.orchestrator.save_or_export("job-1", cad_env.token, "save",
                                                file_path=str(tmp_path / "flange.SLDPRT"))
    assert saved["status"] == "completed"

    review = json.dumps([
        {"view": "front", "drawing": "10mm thick flange profile", "model": "10mm thick flange profile",
         "differences": "无", "verdict": "PASS"},
        {"view": "top", "drawing": "flange outer outline", "model": "flange outer outline",
         "differences": "无", "verdict": "PASS"},
        {"view": "left", "drawing": "10mm side profile", "model": "10mm side profile",
         "differences": "无", "verdict": "PASS"},
    ])
    # Default mode: advisory warning only (does not add VISUAL_CRITIC_FAILED to verification_gaps)
    monkeypatch.delenv("DSH_SW_CRITIC_ENFORCE_BLOCK", raising=False)
    finished_adv = json.loads(server.finish_job("job-1", cad_env.token, False, review))
    assert finished_adv["status"] == "completed"
    assert "VISUAL_CRITIC_FAILED" not in (finished_adv.get("verification_gaps") or [])
    adv_warnings = [w for w in (finished_adv.get("warnings") or []) if w.get("code") == "VISUAL_CRITIC_FAILED"]
    assert len(adv_warnings) == 1 and adv_warnings[0].get("advisory") is True

    # Opt-in strict mode: DSH_SW_CRITIC_ENFORCE_BLOCK=1 caps trust at built_unverified
    monkeypatch.setenv("DSH_SW_CRITIC_ENFORCE_BLOCK", "1")
    started_strict = cad_env.orchestrator.begin_job("四耳法兰底板建模 strict", drawing_path=str(drawing))
    js, ts = started_strict["job_id"], started_strict["job_token"]
    _b_s, _t_s = server.submit_feature_graph(js, ts, graph, True)
    cad_env.orchestrator.save_or_export(js, ts, "save", file_path=str(tmp_path / "flange_strict.SLDPRT"))
    finished = json.loads(server.finish_job(js, ts, False, review))
    assert finished["status"] == "completed"
    assert finished["trust_level"] == "built_unverified"
    assert "VISUAL_CRITIC_FAILED" in finished["verification_gaps"]

    # Now start a clean job where the independent critic returns PASS -> no VISUAL_CRITIC_FAILED
    verdict_box["verdict"] = "PASS"
    started2 = cad_env.orchestrator.begin_job("rebuilt 4-ear flange", drawing_path=str(drawing))
    j2, t2 = started2["job_id"], started2["job_token"]
    _blocks2, text2 = server.submit_feature_graph(j2, t2, graph, True)
    built2 = json.loads(text2)
    assert built2["independent_critic"]["status"] == "PASS"
    cad_env.orchestrator.save_or_export(j2, t2, "save", file_path=str(tmp_path / "flange_v2.SLDPRT"))
    finished2 = json.loads(server.finish_job(j2, t2, False, review))
    assert "VISUAL_CRITIC_FAILED" not in (finished2.get("verification_gaps") or [])


def test_server_read_drawing_text_handles_dxf_deterministically(tmp_path):
    """The MCP tool read_drawing_text extracts deterministic DXF facts with no Windows OCR."""
    dxf_path = tmp_path / "flange.dxf"
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 4  # mm
    msp = doc.modelspace()
    msp.add_circle((0, 0), radius=25)
    msp.add_text("Ø50 H7", dxfattribs={"height": 3.5}).set_placement((10, 10))
    doc.saveas(str(dxf_path))

    server = _dsh_server()
    payload = json.loads(server.read_drawing_text(str(dxf_path)))
    assert payload["status"] == "completed"
    assert payload["action"] == "dxf_facts"
    assert payload["source_kind"] == "dxf"
    assert any("Ø50 H7" in row["text"] for row in payload["texts"])
    assert len(payload["dxf_facts"]["geometry_summary"]["circles"]) == 1
