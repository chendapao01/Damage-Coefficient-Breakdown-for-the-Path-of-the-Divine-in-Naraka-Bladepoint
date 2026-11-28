"""Call a running Unreal Editor through the Remote Control HTTP API.

Disk tools live in project.py. Functions here return error \"not_connected\"
when the editor is not accepting HTTP connections, and they never raise for that.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any

DEFAULT_REMOTE_URL = "http://127.0.0.1:30010"
PYTHON_OBJECT = "/Script/PythonScriptPlugin.Default__PythonScriptLibrary"
PYTHON_FUNCTION = "ExecutePythonCommandEx"
MARKER = "UE_MCP_JSON:"
EXECUTION_MODES = {"ExecuteFile", "ExecuteStatement", "EvaluateStatement"}
MAX_CODE_CHARS = 100_000
LOG_LIMIT = 8_000

_HELPERS = """
def _call(obj, name, *args):
    if obj is None:
        return None
    fn = getattr(obj, name, None)
    if not callable(fn):
        return None
    try:
        return fn(*args)
    except Exception:
        return None


def _safe(fn, default=None):
    try:
        return fn()
    except Exception:
        return default
"""


class ConnectFailure(Exception):
    """Raised when the remote URL does not accept a TCP connection."""


def editor_status() -> dict[str, Any]:
    """Check GET /remote/info. A closed editor returns error not_connected."""
    url, failure = _remote_url()
    if failure is not None:
        return failure
    timeout, _call_timeout = _timeouts()
    try:
        status, body = _request_json("GET", f"{url}/remote/info", None, timeout)
    except ConnectFailure as exc:
        return _not_connected(url, str(exc))
    if status == 404:
        return _not_connected(
            url,
            "GET /remote/info returned 404. Enable the Remote Control API plugin.",
        )
    if status >= 400:
        return _editor_error(url, status, body, "Remote Control info request failed.")
    return _info_summary(url, body)


def run_python(code: str, execution_mode: str = "ExecuteFile") -> dict[str, Any]:
    """Run a Python snippet in the editor via ExecutePythonCommandEx.

    ExecuteFile runs a multi-line script. If the text is a path to a .py file
    that exists on the editor machine, Unreal runs that file instead.
    """
    mode_error = _check_mode(execution_mode)
    if mode_error is not None:
        return mode_error
    if not code or not code.strip():
        return {
            "ok": False,
            "error": "empty_code",
            "message": "code is empty. Pass a Python snippet to run in the editor.",
        }
    if len(code) > MAX_CODE_CHARS:
        return {
            "ok": False,
            "error": "code_too_large",
            "message": f"code is longer than {MAX_CODE_CHARS} characters.",
        }
    result = _execute(code, execution_mode)
    if not result.get("connected"):
        return result
    if result.get("error"):
        return result
    return_value = result.get("return_value")
    payload: dict[str, Any] = {
        "ok": return_value is not False,
        "connected": True,
        "url": result.get("url"),
        "execution_mode": execution_mode,
        "return_value": return_value,
        "command_result": result.get("command_result") or "",
        "log": result.get("log") or "",
        "log_truncated": bool(result.get("log_truncated")),
    }
    if return_value is False:
        payload["error"] = "python_failed"
        payload["message"] = "Unreal Editor ran the snippet and reported failure."
    return payload


def list_levels(limit: int = 200) -> dict[str, Any]:
    """List the open world and World assets. Requires a connected editor."""
    return _finish_query(_levels_source(limit))


def list_actors(
    name_contains: str = "",
    class_contains: str = "",
    limit: int = 200,
) -> dict[str, Any]:
    """List actors in the open editor world. Requires a connected editor."""
    return _finish_query(_actors_source(name_contains, class_contains, limit))


def _levels_source(limit: int) -> str:
    params = json.dumps({"limit": _clamp_limit(limit)})
    return f"""# ue-mcp:list-levels
import json
import unreal
{_HELPERS}
params = json.loads({json.dumps(params)})
limit = int(params["limit"])

world = None
editor = _safe(lambda: unreal.get_editor_subsystem(unreal.UnrealEditorSubsystem))
if editor is not None:
    world = _call(editor, "get_editor_world")
if world is None:
    library = getattr(unreal, "EditorLevelLibrary", None)
    world = _call(library, "get_editor_world")

current = None
level_editor = _safe(lambda: unreal.get_editor_subsystem(unreal.LevelEditorSubsystem))
if level_editor is not None:
    current_level = _call(level_editor, "get_current_level")
    if current_level is not None:
        current = _call(current_level, "get_path_name")

loaded_levels = []
streaming_levels = []
if world is not None:
    persistent = getattr(world, "persistent_level", None)
    if persistent is not None:
        loaded_levels.append({{
            "name": _call(persistent, "get_name"),
            "path": _call(persistent, "get_path_name"),
            "persistent": True,
        }})
    for streaming in list(getattr(world, "streaming_levels", []) or []):
        if len(streaming_levels) >= limit:
            break
        entry = {{
            "name": _call(streaming, "get_name"),
            "path": _call(streaming, "get_path_name"),
        }}
        package = _call(streaming, "get_world_asset_package_name")
        if package:
            entry["package"] = str(package)
        loaded = _call(streaming, "get_loaded_level")
        if loaded is not None:
            entry["loaded_level"] = _call(loaded, "get_path_name")
        streaming_levels.append(entry)

maps = []
helpers = getattr(unreal, "AssetRegistryHelpers", None)
if helpers is not None and hasattr(unreal, "ARFilter") and hasattr(unreal, "TopLevelAssetPath"):
    registry = _call(helpers, "get_asset_registry")
    if registry is not None:
        try:
            filt = unreal.ARFilter(
                class_paths=[unreal.TopLevelAssetPath("/Script/Engine", "World")],
                recursive_classes=True,
            )
            assets = registry.get_assets(filt) or []
        except Exception:
            assets = []
        for asset in assets:
            if len(maps) >= limit:
                break
            maps.append({{
                "name": str(getattr(asset, "asset_name", "")),
                "path": str(getattr(asset, "package_name", "")),
            }})

payload = {{
    "world": _call(world, "get_path_name") if world is not None else None,
    "current_level": current,
    "loaded_levels": loaded_levels,
    "streaming_levels": streaming_levels,
    "maps": maps,
}}
print("{MARKER}" + json.dumps(payload, separators=(",", ":")))
"""


def _actors_source(name_contains: str, class_contains: str, limit: int) -> str:
    params = json.dumps(
        {
            "limit": _clamp_limit(limit),
            "name_contains": name_contains or "",
            "class_contains": class_contains or "",
        }
    )
    return f"""# ue-mcp:list-actors
import json
import unreal
{_HELPERS}
params = json.loads({json.dumps(params)})
limit = int(params["limit"])
name_contains = str(params["name_contains"]).lower()
class_contains = str(params["class_contains"]).lower()

actors = None
subsystem = _safe(lambda: unreal.get_editor_subsystem(unreal.EditorActorSubsystem))
if subsystem is not None:
    actors = _call(subsystem, "get_all_level_actors")
if actors is None:
    library = getattr(unreal, "EditorLevelLibrary", None)
    actors = _call(library, "get_all_level_actors")
if actors is None:
    actors = []

rows = []
matched = 0
for actor in actors:
    if actor is None:
        continue
    try:
        label = _call(actor, "get_actor_label")
        if not label:
            label = _call(actor, "get_name")
        label = "" if label is None else str(label)
        cls_obj = _call(actor, "get_class")
        cls_name = "" if cls_obj is None else str(_call(cls_obj, "get_name") or "")
        if name_contains and name_contains not in label.lower():
            continue
        if class_contains and class_contains not in cls_name.lower():
            continue
        matched += 1
        if len(rows) >= limit:
            continue
        folder = _call(actor, "get_folder_path")
        loc = _call(actor, "get_actor_location")
        location = None
        if loc is not None:
            try:
                location = [float(loc.x), float(loc.y), float(loc.z)]
            except Exception:
                location = None
        rows.append({{
            "label": label,
            "class": cls_name,
            "path": _call(actor, "get_path_name"),
            "folder": "" if folder is None else str(folder),
            "location": location,
        }})
    except Exception:
        continue

payload = {{"actors": rows, "matched": matched, "truncated": matched > len(rows)}}
print("{MARKER}" + json.dumps(payload, separators=(",", ":")))
"""


def _finish_query(code: str) -> dict[str, Any]:
    result = _execute(code, "ExecuteFile")
    if not result.get("connected") or result.get("error"):
        return result
    if result.get("return_value") is False:
        return {
            "ok": False,
            "error": "python_failed",
            "connected": True,
            "url": result.get("url"),
            "message": "Unreal Editor ran the query and reported failure.",
            "log": result.get("log") or "",
            "log_truncated": bool(result.get("log_truncated")),
        }
    parsed = _parse_marker(result.get("log") or "")
    if parsed is None:
        parsed = _parse_marker(result.get("command_result") or "")
    if parsed is None:
        return {
            "ok": False,
            "error": "editor_output",
            "connected": True,
            "url": result.get("url"),
            "message": "The editor ran the query but did not return UE_MCP_JSON output.",
            "log": result.get("log") or "",
            "log_truncated": bool(result.get("log_truncated")),
        }
    parsed["ok"] = True
    parsed["connected"] = True
    parsed["url"] = result.get("url")
    return parsed


def _execute(code: str, execution_mode: str) -> dict[str, Any]:
    url, failure = _remote_url()
    if failure is not None:
        return failure
    status_timeout, call_timeout = _timeouts()
    try:
        info_status, info_body = _request_json("GET", f"{url}/remote/info", None, status_timeout)
    except ConnectFailure as exc:
        return _not_connected(url, str(exc))
    if info_status == 404:
        return _not_connected(
            url,
            "GET /remote/info returned 404. Enable the Remote Control API plugin.",
        )
    if info_status >= 400:
        return _editor_error(url, info_status, info_body, "Remote Control info request failed.")

    payload = {
        "objectPath": PYTHON_OBJECT,
        "functionName": PYTHON_FUNCTION,
        "parameters": {
            "PythonCommand": code,
            "ExecutionMode": execution_mode,
        },
        "generateTransaction": False,
    }
    try:
        status, body = _request_json("PUT", f"{url}/remote/object/call", payload, call_timeout)
    except ConnectFailure as exc:
        return _not_connected(url, str(exc))
    if status >= 400:
        return _editor_error(url, status, body, "Remote Control rejected the Python call.")
    if not isinstance(body, dict):
        return _editor_error(url, status, body, "Remote Control returned a non-JSON object.")
    if "ReturnValue" not in body and _error_text(body):
        return _editor_error(url, status, body, "Remote Control rejected the Python call.")

    log, log_truncated = _clip(_log_text(body))
    command_result, _ = _clip(str(body.get("CommandResult") or ""))
    return {
        "ok": True,
        "connected": True,
        "url": url,
        "return_value": body.get("ReturnValue"),
        "command_result": command_result,
        "log": log,
        "log_truncated": log_truncated,
    }


def _remote_url() -> tuple[str, dict[str, Any] | None]:
    raw = os.environ.get("UE_REMOTE_URL", "").strip().rstrip("/")
    if not raw:
        raw = DEFAULT_REMOTE_URL
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return "", {
            "ok": False,
            "error": "invalid_remote_url",
            "url": raw,
            "message": "UE_REMOTE_URL must be an http or https URL, for example http://127.0.0.1:30010.",
        }
    return raw, None


def _timeouts() -> tuple[float, float]:
    return (
        _env_float("UE_STATUS_TIMEOUT", 2.0, 0.2, 30.0),
        _env_float("UE_REMOTE_TIMEOUT", 30.0, 1.0, 300.0),
    )


def _env_float(name: str, default: float, low: float, high: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return min(high, max(low, value))


def _check_mode(execution_mode: str) -> dict[str, Any] | None:
    if execution_mode in EXECUTION_MODES:
        return None
    return {
        "ok": False,
        "error": "invalid_execution_mode",
        "message": "execution_mode must be ExecuteFile, ExecuteStatement, or EvaluateStatement.",
    }


def _clamp_limit(limit: int) -> int:
    try:
        value = int(limit)
    except (TypeError, ValueError):
        return 200
    return max(1, min(value, 2000))


def _request_json(
    method: str,
    url: str,
    payload: dict[str, Any] | None,
    timeout: float,
) -> tuple[int, Any]:
    data = None
    headers = {"Accept": "application/json", "User-Agent": "unreal-mcp/0.1.0"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", errors="replace")
            return response.status, _decode_body(raw)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        return exc.code, _decode_body(raw)
    except urllib.error.URLError as exc:
        raise ConnectFailure(str(exc.reason or exc)) from exc
    except (TimeoutError, OSError) as exc:
        raise ConnectFailure(str(exc)) from exc


def _decode_body(raw: str) -> Any:
    text = raw.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def _info_summary(url: str, body: Any) -> dict[str, Any]:
    paths: list[str] = []
    if isinstance(body, dict):
        for route in body.get("HttpRoutes") or []:
            if isinstance(route, dict) and isinstance(route.get("Path"), str):
                paths.append(route["Path"])
    return {
        "ok": True,
        "connected": True,
        "url": url,
        "route_count": len(paths),
        "has_object_call": "/remote/object/call" in paths,
    }


def _not_connected(url: str, detail: str) -> dict[str, Any]:
    return {
        "ok": False,
        "error": "not_connected",
        "connected": False,
        "url": url,
        "message": (
            f"Unreal Editor is not connected at {url}. Start the editor with the "
            "Remote Control API and Python Editor Script Plugin enabled."
        ),
        "detail": detail,
    }


def _editor_error(url: str, status: int, body: Any, message: str) -> dict[str, Any]:
    detail = _error_text(body) if isinstance(body, dict) else _clip(str(body or ""))[0]
    return {
        "ok": False,
        "error": "editor_error",
        "connected": True,
        "url": url,
        "status": status,
        "message": message,
        "detail": detail,
    }


def _error_text(body: dict[str, Any]) -> str:
    for key in ("errorMessage", "error", "message"):
        value = body.get(key)
        if isinstance(value, str) and value.strip():
            clipped, _ = _clip(value, 2000)
            return clipped
    return ""


def _log_text(body: dict[str, Any]) -> str:
    parts: list[str] = []
    for entry in body.get("LogOutput") or []:
        if isinstance(entry, str):
            parts.append(entry)
        elif isinstance(entry, dict):
            output = entry.get("Output", entry.get("output", ""))
            parts.append(str(output))
    return "".join(parts)


def _parse_marker(text: str) -> dict[str, Any] | None:
    index = text.rfind(MARKER)
    if index < 0:
        return None
    line = text[index + len(MARKER) :].strip().splitlines()
    if not line or not line[0].strip():
        return None
    try:
        value = json.loads(line[0].strip())
    except json.JSONDecodeError:
        return None
    if isinstance(value, dict):
        return value
    return {"value": value}


def _clip(text: str, limit: int = LOG_LIMIT) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit], True
