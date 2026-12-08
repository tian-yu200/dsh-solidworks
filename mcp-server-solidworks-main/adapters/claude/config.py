import os
from dotenv import load_dotenv

# Load adapters/claude/.env by EXPLICIT path. A bare load_dotenv() searches the current working
# directory, but the MCP host launches server.py from an arbitrary cwd, so the adapter's own .env
# was silently missed. Anchor it to this file's directory.
load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

EXECUTION_BASE_URL = os.getenv("EXECUTION_BASE_URL", "http://localhost:5000")
EXECUTE_ENDPOINT = f"{EXECUTION_BASE_URL}/api/tool/execute"
STATE_ENDPOINT = f"{EXECUTION_BASE_URL}/api/tool/state"
HEALTH_ENDPOINT = f"{EXECUTION_BASE_URL}/health"
ENSURE_ENDPOINT = f"{EXECUTION_BASE_URL}/ensure_ready"
HTTP_TIMEOUT = float(os.getenv("HTTP_TIMEOUT", "30"))
# CAD ops legitimately run long: one complex sketch posts many entities, an extrude/analyze
# triggers a rebuild, and COM can stall behind a SolidWorks dialog. A single 30s budget killed
# large graphs mid-build (observed on the 阀体 rebuild, 2026-08-17: sketch nodes timed out and
# the model responded by simplifying the part), so /api/tool/execute gets its own budget;
# /health and /state stay on HTTP_TIMEOUT.
TOOL_EXEC_TIMEOUT = float(os.getenv("HTTP_TOOL_TIMEOUT", "120"))
# ensure_ready may cold-launch SolidWorks, which can take tens of seconds — give it room.
ENSURE_TIMEOUT = float(os.getenv("ENSURE_TIMEOUT", "120"))

# Auto-start of the execution server (so the user never has to launch the exe by hand).
# Prefer x64 Release build output, falling back to Release / x64 Debug / Debug.
def _discover_default_exe() -> str:
    bin_root = os.path.normpath(
        os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "..", "..",
            "execution", "solidworks", "SolidworksExecution", "bin",
        )
    )
    candidates = [
        os.path.join(bin_root, "x64", "Release", "SolidworksExecution.exe"),
        os.path.join(bin_root, "Release", "SolidworksExecution.exe"),
        os.path.join(bin_root, "x64", "Debug", "SolidworksExecution.exe"),
        os.path.join(bin_root, "Debug", "SolidworksExecution.exe"),
    ]
    for cand in candidates:
        if os.path.isfile(cand):
            return cand
    return candidates[0]


_DEFAULT_EXE = _discover_default_exe()
EXECUTION_EXE_PATH = os.getenv("EXECUTION_EXE_PATH", _DEFAULT_EXE)
# How long to wait for a freshly-spawned server to answer /health before giving up.
SERVER_SPAWN_TIMEOUT = float(os.getenv("SERVER_SPAWN_TIMEOUT", "20"))
