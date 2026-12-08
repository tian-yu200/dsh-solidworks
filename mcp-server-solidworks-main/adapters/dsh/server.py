import inspect
import json
import re
from typing import Literal

from mcp.server import MCPServer
from mcp.server.mcpserver import Image as MCPImage
from mcp.server.mcpserver import ResourceSecurity

import intake
import ocr
import skill_resources
from backend import ExecutionLayerError
from orchestrator import orchestrator


mcp = MCPServer("solidworks-cad-orchestrator")

# Orchestrator refusals and transport failures are raised as `RuntimeError("<CODE>: message")`
# so the model gets a stable, actionable error code instead of a generic UNEXPECTED_ERROR.
_ERROR_CODE_PATTERN = re.compile(r"^([A-Z][A-Z0-9_]{2,}):")


def _error_code_from(exc):
    match = _ERROR_CODE_PATTERN.match(str(exc))
    return match.group(1) if match else None


EXECUTION_TIMEOUT_HELP = (
    "执行层没有在时限内回答（SolidWorks 正忙，比如在重建一个大零件），这一步的结果未确认。"
    "先 inspect_state(scope=\"state\") 看当前活动文档和状态：没有出现这次要建的文档或特征，就原样重新提交；"
    "已经出现，就按现状继续。不要因为这一次超时结束任务。")


def _is_transport_timeout(exc):
    """httpx timeouts reached the model as UNEXPECTED_ERROR "ReadTimeout: timed out", and the
    model ended the job (2-25, 2026-11-09 12:36: a big leftover part was active)."""
    try:
        import httpx
    except ImportError:  # pragma: no cover - the execution client always ships httpx
        return False
    return isinstance(exc, httpx.TimeoutException)


def _error_payload(exc):
    """One failure envelope for any tool: same codes, same shape, as `_json_result` always sent.

    Check order is load-bearing: json.JSONDecodeError IS a ValueError, and a bad JSON argument must
    stay INVALID_JSON rather than falling through to INVALID_REQUEST."""
    if isinstance(exc, json.JSONDecodeError):
        return {
            "status": "failed",
            "risk": "read",
            "error": {"code": "INVALID_JSON", "message": str(exc)},
        }
    if isinstance(exc, PermissionError):
        return {
            "status": "failed",
            "risk": "read",
            "error": {"code": "PERMISSION_DENIED", "message": str(exc)},
        }
    if _is_transport_timeout(exc):
        return {
            "status": "failed",
            "risk": "read",
            "error": {"code": "EXECUTION_TIMEOUT", "message": EXECUTION_TIMEOUT_HELP + " (%s)" % type(exc).__name__},
        }
    if isinstance(exc, ExecutionLayerError):
        return {
            "status": "failed",
            "risk": "read",
            "error": {"code": "EXECUTION_LAYER_ERROR", "message": str(exc)},
        }
    if isinstance(exc, ocr.OcrUnavailable):
        return {
            "status": "failed",
            "risk": "read",
            "error": {"code": _error_code_from(exc) or "OCR_UNAVAILABLE", "message": str(exc)},
        }
    if isinstance(exc, ValueError):
        return {
            "status": "failed",
            "risk": "read",
            "error": {"code": "INVALID_REQUEST", "message": str(exc)},
        }
    if isinstance(exc, RuntimeError):
        code = _error_code_from(exc) or "UNEXPECTED_ERROR"
        return {
            "status": "failed",
            "risk": "read",
            "error": {"code": code, "message": str(exc)},
        }
    return {
        "status": "failed",
        "risk": "read",
        "error": {
            "code": "UNEXPECTED_ERROR",
            "message": f"{type(exc).__name__}: {exc}",
        },
    }


def _compact(payload):
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _json_result(func):
    """Serialize a tool result as COMPACT SINGLE-LINE JSON.

    The host elides a long tool result down to head + marker + tail, and the rule is
    budgeted in LINES as well as characters — so `indent=2` (which multiplied the line
    count ~3x) was itself part of the bug. One line of compact JSON cannot be elided for
    its length, and `ensure_ascii=False` keeps the Chinese text in the CAD payloads
    readable instead of escaping it into a much longer string.
    """
    try:
        return _compact(func())
    except Exception as exc:  # noqa: BLE001
        return _compact(_error_payload(exc))


def _image_result(func):
    """`(image, one-line JSON)` on success; the one-line JSON alone on failure.

    The JSON half is what makes a crop citable — the image block is what the model actually reads,
    and DSH only forwards it when the active model route declares image input."""
    try:
        return func()
    except Exception as exc:  # noqa: BLE001
        return _compact(_error_payload(exc))


VIEW_MAX_SIDE = 1024  # px, per view when no comparison sheet could be made; detail beyond this costs tokens


def _view_images(result):
    """Return a drawing comparison sheet when all views exist, else the available views."""
    from io import BytesIO
    from pathlib import Path

    from PIL import Image

    from drawing_comparison import REQUIRED_VIEWS, create_comparison_sheet
    import visual_critic

    graph_ctx = result.get("graph")
    intent_ctx = result.get("intent") or ""
    expect_bbox_ctx = result.get("expect_bbox_mm")
    section_paths = result.get("section_paths")

    view_paths = {item.get("view"): item.get("path") for item in result["views"]
                  if item.get("path")}
    sheet_path = None
    if set(view_paths) == set(REQUIRED_VIEWS) and all(Path(path).is_file() for path in view_paths.values()):
        try:
            sheet_path = create_comparison_sheet(
                result.get("drawing_path"),
                view_paths,
                Path(view_paths["front"]).parent / "comparison.png",
                section_paths=section_paths,
            )
        except (OSError, ValueError):
            sheet_path = None

    silhouette_report = None
    adversarial_checklist = []
    independent_critic = None
    try:
        silhouette_report = visual_critic.analyze_view_silhouettes(
            view_paths,
            expect_bbox_mm=expect_bbox_ctx,
            intent_text=intent_ctx,
            graph=graph_ctx,
        )
        adversarial_checklist = visual_critic.build_adversarial_view_checklist(
            graph=graph_ctx,
            silhouette_report=silhouette_report,
            intent_text=intent_ctx,
        )
        if sheet_path is not None:
            expect_summary = ""
            if expect_bbox_ctx:
                expect_summary = "Expected envelope (mm): %s" % expect_bbox_ctx
            critic_out = visual_critic.run_independent_visual_critic(
                sheet_path,
                checklist=adversarial_checklist,
                expect_summary=expect_summary,
            )
            if critic_out.get("status") != "SKIPPED":
                independent_critic = critic_out
    except Exception:  # noqa: BLE001 - visual critic diagnostics must never break view delivery
        pass

    critic_extras = {}
    if adversarial_checklist:
        critic_extras["adversarial_checklist"] = adversarial_checklist
    if silhouette_report and silhouette_report.get("warnings"):
        critic_extras["silhouette_warnings"] = silhouette_report["warnings"]
    if independent_critic is not None:
        critic_extras["independent_critic"] = independent_critic

    blocks = []
    if sheet_path is not None:
        with Image.open(sheet_path) as image:
            buffer = BytesIO()
            image.save(buffer, format="PNG", optimize=True)
        blocks.append(MCPImage(data=buffer.getvalue(), format="png"))
        for item in result["views"]:
            item.pop("path", None)
        payload = {"status": "completed", "risk": "read", "target_document": result["target_document"],
                   "views": result["views"], "comparison_image": 1, "compare": VIEW_COMPARE,
                   **critic_extras}
        return blocks, payload

    for item in result["views"]:
        path = item.pop("path", None)
        if not path:
            continue
        with Image.open(path) as im:
            im = im.convert("RGB")
            im.thumbnail((VIEW_MAX_SIDE, VIEW_MAX_SIDE))
            buf = BytesIO()
            im.save(buf, format="PNG", optimize=True)
        blocks.append(MCPImage(data=buf.getvalue(), format="png"))
        item["image"] = len(blocks)
    payload = {"status": "completed", "risk": "read", "target_document": result["target_document"],
               "views": result["views"], "compare": VIEW_COMPARE, **critic_extras}
    return blocks, payload


VIEW_COMPARE = ("逐个视图和图纸的对应视图比：外轮廓、台阶高度、孔/槽/凸台的有无与位置、斜面。"
                "灰色细线是被挡住的边（图纸上的虚线）。一边有、另一边没有就是 FAIL，先改特征图重建，再保存。")


def _with_views(job_id, job_token, func):
    """A tool result that, after a COMPLETED feature-graph build, also carries the part's views.

    Asking for views was left to the planner (inspect_state views), and planners skip optional
    steps; a build that measures right while missing a feature passed that way (findings M5).
    The images ride on the build result itself. Rendering never fails the build: on any problem
    the plain JSON result is returned."""
    try:
        payload = func()
    except Exception as exc:  # noqa: BLE001
        return _compact(_error_payload(exc))
    built = (isinstance(payload, dict) and payload.get("status") == "completed"
             and isinstance((payload.get("partial_state") or {}).get("compiler"), dict))
    if not built:
        return _compact(payload)
    try:
        blocks, views = _view_images(orchestrator.render_views(job_id, job_token))
    except Exception as exc:  # noqa: BLE001
        payload["views_error"] = str(exc)[:300]
        return _compact(payload)
    if not blocks:
        return _compact(payload)
    payload["views"] = views["views"]
    if views.get("comparison_image"):
        payload["comparison_image"] = views["comparison_image"]
    if views.get("adversarial_checklist"):
        payload["adversarial_checklist"] = views["adversarial_checklist"]
    if views.get("silhouette_warnings"):
        payload["silhouette_warnings"] = views["silhouette_warnings"]
    if views.get("independent_critic"):
        payload["independent_critic"] = views["independent_critic"]
        try:
            orchestrator.record_visual_critic(job_id, job_token, views["independent_critic"])
        except Exception:  # noqa: BLE001
            pass
    payload["views_compare"] = VIEW_COMPARE
    return blocks, _compact(payload)


@mcp.tool(structured_output=False)
def start_job(
    intent: str,
    target_document: str = "",
    as_assembly: bool = False,
    drawing_path: str = "",
) -> str:
    """Start an authenticated CAD job and optionally open an existing target.

    When the source drawing is a local file, pass its path as drawing_path for the view comparison.
    Returns job_id and private job_token. Pass both to every later job-scoped call.
    """
    return _json_result(
        lambda: orchestrator.begin_job(intent, target_document, as_assembly, drawing_path)
    )

@mcp.tool(structured_output=False)
def inspect_state(
    job_id: str = "",
    job_token: str = "",
    scope: Literal[
        "state",
        "features",
        "geometry",
        "mass_properties",
        "bodies",
        "faces",
        "edges",
        "components",
        "components_flat",
        "mates",
        "drawing",
        "selection",
        "views",
        "reference",
    ] = "state",
    component: str = "",
    reference_topic: Literal[
        "contract",
        "canonicalization",
        "forward",
        "mapping",
        "mapping_part",
        "mapping_sheet_metal",
        "mapping_assembly",
        "verification",
        "reverse",
        "coverage",
        "feature_graph_schema",
        "feature_graph_quickref",
        "feature_graph_part_card",
        "feature_graph_changelog",
    ] = "contract",
    reference_offset: int = 0,
    reference_limit: int = 0,
) -> str:
    """Read readiness, locked document state, constrained CAD analysis, or approved references.

    Use scope=reference for recipe/schema content; it is returned ONE PAGE AT A TIME so the
    result always survives the host's tool-result elision rule. `reference_offset` is the
    0-based first line of the page and `reference_limit` an optional smaller page size (0 =
    defaults; a larger value is clamped). The page reports total_lines/total_chars, has_more
    and next_offset, and for feature_graph_schema an index of its sections and node kinds.

    PRE-BUILD READING: read feature_graph_part_card (one compact page) and the mapping
    matching the target. Read quickref or indexed schema sections only for constructs not
    covered by the card; full schema and changelog are not a mandatory pre-build sequence.
    Deep document scopes require job credentials.
    Assembly faces/edges additionally require component.

    scope=views returns one comparison image when all four views are available: a local drawing
    supplied to start_job is paired with front/top/left/isometric; otherwise the four views form
    a 2x2 sheet. Compare each named view separately and report view_review_json exactly as before.
    """
    if scope == "views":
        def views():
            blocks, payload = _view_images(orchestrator.render_views(job_id, job_token))
            if payload.get("independent_critic"):
                try:
                    orchestrator.record_visual_critic(job_id, job_token, payload["independent_critic"])
                except Exception:  # noqa: BLE001
                    pass
            return blocks, _compact(payload)
        return _image_result(views)
    return _json_result(
        lambda: orchestrator.inspect_state(
            job_id,
            job_token,
            scope,
            component,
            reference_topic,
            reference_offset or None,
            reference_limit or None,
        )
    )


@mcp.tool(structured_output=False)
def submit_feature_graph(
    job_id: str,
    job_token: str,
    graph_json: str,
    fresh_document: bool = True,
    repair_evidence_json: str = "{}",
) -> str:
    """Compile and execute a complete Feature Graph using SolidPilot's existing compiler.

    IR distances are meters and angles are radians. A fresh_document=true graph executes
    immediately at any size: the approved plan authorizes it and it creates its own document.
    It must carry graph.expect = the approved plan's check values: {"bbox_mm": [a, b, c]
    (overall envelope in MILLIMETRES, any axis order), "volume_mm3": n (omit if the plan has
    none), "features": {"fillet": n, "chamfer": n} (minimum node counts the plan promises)}.
    After the build the server compares the readback: an envelope axis off by more than
    max(1 mm, 2%) fails with PLAN_MISMATCH and the new document is discarded — fix the graph
    toward the plan (dimensions and features may change in that repair, expect may not);
    a volume off by more than 2% returns a PLAN_VOLUME_MISMATCH warning to explain first.
    A graph over 10 nodes into an existing document returns pending_confirmation. While a graph is pending,
    document writes are refused with GRAPH_PENDING_CONFIRMATION until it is confirmed
    or cancelled with cancel_action.

    A failed fresh graph may be rebuilt automatically only after recovery_status=discarded: the owned
    document is absent, earlier documents are unchanged and the job is unbound. Report
    operation_target separately from active_document_after_recovery. Never edit the latter.
    L4 permits at most two repair executions of one design after the initial attempt, persisted
    across jobs.
    Resubmit the full graph with repair_evidence_json (error_code matching last failure,
    cause, readback, change); geometry/validation failures require a changed graph, while a graph
    identical to an earlier attempt may be replayed only after a transient execution error (and it
    still consumes one of the two repair executions).
    Lock node count/ordered (type,operation), material name/library, all non-placement
    dimensions/specs/end types and intrinsic sketch shape (1e-9 m tolerance). Placement anchors, reversed,
    ref/datum/face/signed offset, frame and whole-sketch rigid motion/mirror may change.
    After PLAN_MISMATCH only expect is locked. Inadmissible, exhausted, context-changed, in_flight or unverified recovery requests user
    confirmation; approval archives closed_by=user_override and starts a new first attempt
    at count 0, as one prompt. It does not close residual documents.
    recovery_unverified / rollback_failed prohibits AUTOMATIC retry. Undo is not yet verified.

    A completed build also returns images of the part (front, top, left, isometric; hidden edges
    grey) with `views`: compare each with the drawing's matching view before saving.

    A completed result may carry non-fatal warnings. DIRECTION_FLIPPED means a null cut
    succeeded after opposite-direction retry: inspect that feature's location, depth and
    direction by readback AND front/top/side verification. MATERIAL_NOT_FOUND can be fixed
    later with apply_document_edits. Neither warning alone calls for graph replay/rollback.
    """
    return _with_views(
        job_id, job_token,
        lambda: orchestrator.feature_graph(
            job_id, job_token, graph_json, fresh_document, repair_evidence_json,
            require_expect=True,
        )
    )


@mcp.tool(structured_output=False)
def apply_document_edits(
    job_id: str,
    job_token: str,
    operations_json: str,
) -> str:
    """Apply a strict allowlist of parametric edits to the authenticated active document.

    operations_json is an array of {"tool": ..., "params": {...}}. Supported tools:
    modify_dimension, edit_feature, set_part_material, add_edge_feature, add_draft,
    create_pattern, add_reference_geometry, add_sketch_constraint, insert_toolbox_component,
    and create_exploded_view. Deletes and large batches require explicit confirmation.
    A failure reports recovery_status=recovery_unverified even if Undo returns COMPLETED.
    Automatic retries are prohibited; explicit continuation uses user confirmation. Blocks
    use normalized saved path or unsaved document_id, expire when absent, and can be released
    by that confirmation. Approval does not verify Undo or automatically close residual docs.
    """
    return _json_result(
        lambda: orchestrator.document_edits(
            job_id, job_token, operations_json
        )
    )


@mcp.tool(structured_output=False)
def drawing_workflow(
    job_id: str,
    job_token: str,
    workflow_json: str,
) -> str:
    """Create a drawing and orchestrate production drawing operations.

    workflow_json accepts model_path, views[], flat_pattern, section_views[],
    detail_views[], model_annotations, auto_dimensions, center_marks, bom,
    auto_balloons, hole_table, and standards_check. Long workflows require
    explicit confirmation.
    """
    return _json_result(
        lambda: orchestrator.drawing_workflow(
            job_id, job_token, workflow_json
        )
    )


@mcp.tool(structured_output=False)
def save_or_export(
    job_id: str,
    job_token: str,
    operation: Literal["save", "export", "batch_export", "close"],
    file_path: str = "",
    format: Literal["", "STEP", "IGES", "STL", "PDF", "DWG", "DXF"] = "",
    formats_json: str = "[]",
    save_before_close: bool = False,
    close_all: bool = False,
) -> str:
    """Save, export, batch-export, or close through the CAD safety policy.

    Existing-file overwrite, batch export, close-all, and discarding dirty changes return
    pending_confirmation. The FIRST save of the part this job created (proved by its stable
    document_id) to a path that does not exist runs at once. Any other save that names a path
    is a Save As that renames the open document and returns pending_confirmation (risk save_as,
    summary names document and target): call request_confirmation, then confirm_action at once
    — DSH asks the user; never end the turn to ask in chat. file_path is the full target for
    save/export and the extensionless base path for batch_export.

    A queued Feature Graph blocks this and other writes until confirm_action or cancel_action.
    Jobs started without target_document bind to the active document read-only; saving,
    exporting, closing, or editing it is refused with JOB_DOCUMENT_READ_ONLY. A fresh
    document created by a confirmed Feature Graph is writable by its job.
    """
    return _json_result(
        lambda: orchestrator.save_or_export(
            job_id,
            job_token,
            operation,
            file_path,
            format,
            formats_json,
            save_before_close,
            close_all,
        )
    )


@mcp.tool(structured_output=False)
def request_confirmation(
    job_id: str,
    job_token: str,
    action_id: str,
) -> str:
    """Issue fresh one-time confirmation data for a pending high-risk action.

    Show the returned action_summary to the user before calling confirm_action.
    """
    return _json_result(
        lambda: orchestrator.request_confirmation(
            job_id, job_token, action_id
        )
    )


@mcp.tool(structured_output=False)
def confirm_action(
    job_id: str,
    job_token: str,
    action_id: str,
    confirmation_token: str,
    user_confirmation: str,
    action_summary: str,
) -> str:
    """Execute one pending high-risk action after the user explicitly approves its exact summary.

    Pass the action_id, one-time confirmation_token and exact confirmation_text returned by
    request_confirmation. Never infer approval from prior conversation.
    """
    return _with_views(
        job_id, job_token,
        lambda: orchestrator.confirm_action(
            job_id,
            job_token,
            action_id,
            confirmation_token,
            user_confirmation,
            action_summary,
        )
    )


@mcp.tool(structured_output=False)
def cancel_action(job_id: str, job_token: str, action_id: str) -> str:
    """Cancel a queued confirmation action without executing it.

    Only when the user asks to cancel: it releases an unconfirmed Feature Graph's write guard.
    A pending action you submitted yourself is confirmed (request_confirmation, confirm_action),
    never cancelled on your own.
    Cancellation is final for that action; submit a new action if work is still wanted.
    """
    return _json_result(
        lambda: orchestrator.cancel_action(job_id, job_token, action_id)
    )


@mcp.tool(structured_output=False)
def finish_job(job_id: str, job_token: str, keep_open: bool = False, view_review_json: str = "") -> str:
    """Run final objective verification and mark the authenticated CAD job completed.

    For a part this job built, view_review_json is required: one entry per view
    {"view": "front"|"top"|"left"|..., "drawing": what the drawing's view shows, "model": what
    the part's image shows, "differences": missing/extra/misplaced structure or "none", "notes":
    optional, "verdict": "PASS"|"FAIL"|"N/A"}, covering front, top and a side view. FAIL is for a
    visible structural difference (hole, slot, step, boss, rib, outline, dimensioned fillet) and
    refuses the finish: fix the graph first. General-note fillets/chamfers, thread representation,
    surface finish, material, assumptions from a recommended reading and defaulted values go in
    notes with PASS, and in the final reply.

    After a verified finish the job's own document is closed, freeing SolidWorks memory,
    when the job created or opened it, it is saved to a path and it is not dirty. Pass
    keep_open=true to leave it open. Anything left open is reported with the reason.
    """
    return _json_result(
        lambda: orchestrator.finish_job(job_id, job_token, keep_open, view_review_json,
                                        require_view_review=True)
    )


@mcp.tool(structured_output=False)
def read_drawing_text(image_path: str, page: int = 1) -> str:
    """Optional OCR / deterministic vector-text & DXF facts reader; view the original drawing first.

    image_path accepts a local image, PDF, or DXF path, or sha256:<64 hex> in the current DSH home.
    page: 1-based page of a PDF (omit for an image/DXF). URLs are refused.
    For .dxf files, extracts deterministic CAD dimensions, texts and geometry facts directly.
    For electronic PDFs, probes the PDF vector/text layer alongside OCR (and succeeds from the PDF
    text layer even when Windows OCR is unavailable). For scanned/bitmap drawings, runs Windows OCR.
    Returns candidate/vector text, raw text, source-pixel boxes, grid cells, rotation and confidence.
    Check OCR candidates visually before using them as EXPLICIT evidence.
    Use EXPLICIT / DERIVED (formula + source facts) / USER / UNKNOWN. Only genuinely missing
    constraints become questions; combine every missing dimension, reading conclusion and
    compact plan approval in ONE ask_user_question round. User answers unblock building;
    do not ask again about the same matter unless those answers introduce a new contradiction.
    Tool failures are infrastructure failures, not missing dimensions.
    """
    try:
        return ocr.result_payload(image_path, page)
    except Exception as exc:  # noqa: BLE001
        return _compact(_error_payload(exc))


@mcp.tool(structured_output=False)
def read_drawing_region(image_path: str, region: str = "", zoom: int = 2,
                        regions: list[str] | None = None, page: int = 1):
    """Optional crop/zoom aid after directly viewing the original drawing.

    image_path: local image or PDF path OR sha256:<64 hex> in the current DSH home; URLs refused.
    A PDF attachment arrives as a file path, not an image: read its overview (empty region)
    first, then crop. page: 1-based PDF page (omit for an image); the overview lists every
    page with its size and title text so the drawing's page can be chosen.
    region: empty for a gridded overview, A1-H6 cell, or source-pixel x0,y0,x1,y1 box.
    zoom: integer 1-4. regions: optional 1-12 labels/boxes sharing the zoom; returns one
    image per successful region and explicit per-region errors. Read with ONE batch of
    whole-view pixel boxes at zoom 2 (front, top/side, sections, lettered views, notes):
    a dimension must stay with its dimension line and feature. Cells and zoom 3-4 are only
    for one unreadable number, boxed together with its feature.
    Input bytes/pixels, decode, output bytes/pixels, coordinates and batch size stay bounded.
    No crop quota, round cap, already-read refusal or reset argument. Host task-scoped
    no-progress detection handles repeated failed/redundant attempts without image-global state.
    Use EXPLICIT / DERIVED (formula + source constraints) / USER / UNKNOWN; never estimate
    dimensions from pixel proportions. OCR/crops are optional, not mandatory first stages.
    Combine reading conclusion, compact plan approval and ALL truly missing dimensions in
    ONE ask_user_question round. Build after the answer; ask again only for a new contradiction
    introduced by that answer. “接受/继续” is not a missing numeric value. Tool errors are
    technical failures, not missing dimensions. No CAD document or job is touched here.
    """
    if regions is not None:
        return _image_result(lambda: intake.result_batch(image_path, regions, zoom, page))
    return _image_result(lambda: intake.result_payload(image_path, region, zoom, page))


def read_skill_reference(name: str) -> str:
    """One solidworks-cad skill reference document, by bare file name.

    Resource URI: solidworks://skill/references/<file>.md — read it with read_mcp_resource
    (server "solidworks", that URI). `name` is the file name only: a path, a `..` segment or a
    drive letter is refused with SKILL_RESOURCE_TRAVERSAL_REFUSED, and a name that is not a served
    file with SKILL_RESOURCE_NOT_FOUND. The bytes come from the skill directory, which is a
    junction to the repository, so this is the same file SKILL.md links.

    SKILL.md links every reference by its exact URI; the SolidWorks preset does not expose the
    roster tool, so read only those URIs. A reference added after this server started is readable
    through this URI immediately.
    """
    return skill_resources.refuse_as_resource_error(skill_resources.read, name)


def _register_skill_resources():
    """Expose the skill's references as resources, because the preset has no file tool.

    The template's `name` parameter is exempt from the framework's own path checks on purpose: that
    check answers a `..` URI with a generic "unknown resource", which reads as a typo and invites
    retries, while the coded refusal states the rule. Containment is enforced in skill_resources
    against the resolved root instead, which is the stronger check (it also stops a symlink).
    """
    mcp.resource(
        skill_resources.TEMPLATE_URI,
        name=skill_resources.TEMPLATE_NAME,
        title="solidworks-cad skill reference",
        description=(
            "One reference document of the solidworks-cad skill, addressed by bare file name: "
            "solidworks://skill/references/<file>.md. No paths, no parent segments."
        ),
        mime_type="text/markdown",
        security=ResourceSecurity(exempt_params={"name"}),
    )(read_skill_reference)
    return skill_resources.register_on(mcp)


_register_skill_resources()


def _normalize_tool_surface():
    for tool in mcp._tool_manager.list_tools():
        if tool.description:
            tool.description = inspect.cleandoc(tool.description)
        schema = tool.parameters
        if isinstance(schema, dict):
            schema.pop("title", None)
            for prop in (schema.get("properties") or {}).values():
                if isinstance(prop, dict):
                    prop.pop("title", None)
            schema.setdefault("additionalProperties", False)


_normalize_tool_surface()


if __name__ == "__main__":
    mcp.run()
