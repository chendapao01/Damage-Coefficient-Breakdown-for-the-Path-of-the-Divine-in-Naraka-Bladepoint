"""Offline checks for the Unreal MCP server. No Unreal Editor required."""

from __future__ import annotations

import asyncio
import io
import json
import os
import socket
import sys
import threading
import types
import unittest
from contextlib import redirect_stdout
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from unreal_mcp import editor, project, server

ROOT = Path(__file__).resolve().parents[1]
PYTHON = ROOT / ".venv" / "bin" / "python"
EXPECTED_TOOLS = [
    "editor_status",
    "list_actors",
    "list_levels",
    "list_project_assets",
    "run_python",
    "summarize_uproject",
]


class ProjectTests(unittest.TestCase):
    def setUp(self) -> None:
        self._env = os.environ.get("UE_PROJECT_PATH")
        self.root = self._tmp()
        content = self.root / "Content"
        (content / "Heroes").mkdir(parents=True)
        (content / "Maps").mkdir()
        (content / "Heroes" / "Hero.uasset").write_bytes(b"hero")
        (content / "Maps" / "Main.umap").write_bytes(b"map-bytes")
        (self.root / "Intermediate").mkdir()
        (self.root / "Intermediate" / "Junk.uasset").write_bytes(b"nope")
        plugin = self.root / "Plugins" / "Arena" / "Content" / "UI"
        plugin.mkdir(parents=True)
        (plugin / "HUD.uasset").write_bytes(b"hud")
        uproject = {
            "FileVersion": 3,
            "EngineAssociation": "5.4",
            "Category": "Game",
            "Description": "Demo",
            "Modules": [{"Name": "Demo", "Type": "Runtime", "LoadingPhase": "Default"}],
            "Plugins": [
                {"Name": "PythonScriptPlugin", "Enabled": True},
                {"Name": "RemoteControl", "Enabled": False},
            ],
        }
        self.uproject = self.root / "Demo.uproject"
        self.uproject.write_text(json.dumps(uproject), encoding="utf-8")
        os.environ["UE_PROJECT_PATH"] = str(self.uproject)

    def tearDown(self) -> None:
        if self._env is None:
            os.environ.pop("UE_PROJECT_PATH", None)
        else:
            os.environ["UE_PROJECT_PATH"] = self._env

    def _tmp(self) -> Path:
        import tempfile

        path = Path(tempfile.mkdtemp(prefix="ue-mcp-"))
        self.addCleanup(lambda: _rmtree(path))
        return path

    def test_summarize_uproject(self) -> None:
        summary = project.summarize()
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["name"], "Demo")
        self.assertEqual(summary["engine_association"], "5.4")
        self.assertEqual(summary["modules"][0]["name"], "Demo")
        self.assertEqual(summary["plugins"][1]["enabled"], False)
        self.assertTrue(summary["content_dir_exists"])
        self.assertEqual(len(summary["plugin_content_dirs"]), 1)

    def test_list_assets_maps_game_and_plugin_paths(self) -> None:
        listed = project.list_assets()
        self.assertTrue(listed["ok"])
        paths = {item["asset_path"]: item for item in listed["assets"]}
        self.assertEqual(set(paths), {"/Game/Heroes/Hero", "/Game/Maps/Main", "/Arena/UI/HUD"})
        self.assertEqual(paths["/Game/Maps/Main"]["extension"], ".umap")
        self.assertEqual(paths["/Game/Maps/Main"]["bytes"], len(b"map-bytes"))
        self.assertNotIn("Junk", " ".join(paths))

    def test_extension_and_subdir_filters(self) -> None:
        maps = project.list_assets(extension="umap")
        self.assertEqual([item["asset_path"] for item in maps["assets"]], ["/Game/Maps/Main"])
        heroes = project.list_assets(subdir="Heroes")
        self.assertEqual([item["asset_path"] for item in heroes["assets"]], ["/Game/Heroes/Hero"])

    def test_subdir_cannot_escape_the_project(self) -> None:
        escaped = project.list_assets(subdir="../../etc")
        self.assertEqual(escaped["error"], "invalid_subdir")

    def test_missing_project(self) -> None:
        os.environ["UE_PROJECT_PATH"] = str(self.root / "missing")
        missing = project.summarize()
        self.assertEqual(missing["error"], "project_not_found")

    def test_invalid_uproject_json(self) -> None:
        self.uproject.write_text("{", encoding="utf-8")
        broken = project.summarize()
        self.assertEqual(broken["error"], "invalid_uproject")


class EditorOfflineTests(unittest.TestCase):
    def setUp(self) -> None:
        self._url = os.environ.get("UE_REMOTE_URL")
        self._status = os.environ.get("UE_STATUS_TIMEOUT")

    def tearDown(self) -> None:
        _restore("UE_REMOTE_URL", self._url)
        _restore("UE_STATUS_TIMEOUT", self._status)

    def test_closed_editor_returns_not_connected(self) -> None:
        os.environ["UE_REMOTE_URL"] = _closed_url()
        os.environ["UE_STATUS_TIMEOUT"] = "1"
        for result in (
            editor.editor_status(),
            editor.run_python("print('hello')"),
            editor.list_levels(),
            editor.list_actors(name_contains="Floor"),
        ):
            self.assertFalse(result["ok"])
            self.assertEqual(result["error"], "not_connected")
            self.assertFalse(result["connected"])
            self.assertIn("not connected", result["message"])

    def test_invalid_url_and_empty_code_do_not_require_the_editor(self) -> None:
        os.environ["UE_REMOTE_URL"] = "ftp://127.0.0.1:9"
        invalid = editor.editor_status()
        self.assertEqual(invalid["error"], "invalid_remote_url")
        empty = editor.run_python("   ")
        self.assertEqual(empty["error"], "empty_code")
        bad_mode = editor.run_python("print(1)", execution_mode="Nope")
        self.assertEqual(bad_mode["error"], "invalid_execution_mode")


class EditorStubTests(unittest.TestCase):
    def setUp(self) -> None:
        self._url = os.environ.get("UE_REMOTE_URL")
        self.stub = _Stub()
        self.stub.start()
        os.environ["UE_REMOTE_URL"] = self.stub.url

    def tearDown(self) -> None:
        self.stub.stop()
        _restore("UE_REMOTE_URL", self._url)

    def test_status_and_python_call(self) -> None:
        status = editor.editor_status()
        self.assertTrue(status["ok"])
        self.assertTrue(status["connected"])
        self.assertTrue(status["has_object_call"])
        result = editor.run_python("print('ping')", execution_mode="ExecuteStatement")
        self.assertTrue(result["ok"])
        self.assertEqual(result["log"], "hello-from-editor\n")
        self.assertEqual(result["return_value"], True)
        sent = self.stub.calls[-1]
        self.assertEqual(sent["objectPath"], editor.PYTHON_OBJECT)
        self.assertEqual(sent["functionName"], editor.PYTHON_FUNCTION)
        self.assertEqual(sent["parameters"]["PythonCommand"], "print('ping')")
        self.assertEqual(sent["parameters"]["ExecutionMode"], "ExecuteStatement")
        self.assertFalse(sent["generateTransaction"])

    def test_list_levels_and_actors_parse_editor_json(self) -> None:
        levels = editor.list_levels()
        self.assertTrue(levels["ok"])
        self.assertEqual(levels["world"], "/Game/Maps/Main.Main")
        self.assertEqual(levels["loaded_levels"][0]["name"], "PersistentLevel")
        actors = editor.list_actors(name_contains="Floor", class_contains="Static")
        self.assertTrue(actors["ok"])
        self.assertEqual(actors["actors"][0]["label"], "Floor")
        self.assertFalse(actors["truncated"])
        code = self.stub.calls[-1]["parameters"]["PythonCommand"]
        self.assertIn("Floor", code)
        self.assertIn("Static", code)


class SnippetTests(unittest.TestCase):
    def test_actor_snippet_filters_against_a_fake_editor(self) -> None:
        payload = _exec_snippet(
            editor._actors_source(name_contains="Flo", class_contains="mesh", limit=1),
            _fake_unreal_for_actors(),
        )
        self.assertEqual(payload["matched"], 2)
        self.assertTrue(payload["truncated"])
        self.assertEqual(len(payload["actors"]), 1)
        self.assertEqual(payload["actors"][0]["label"], "Floor")
        self.assertEqual(payload["actors"][0]["location"], [1.0, 2.0, 3.0])

    def test_level_snippet_reads_the_open_world(self) -> None:
        payload = _exec_snippet(editor._levels_source(limit=10), _fake_unreal_for_levels())
        self.assertEqual(payload["world"], "/Game/Maps/Main.Main")
        self.assertEqual(payload["current_level"], "/Game/Maps/Main.Main:PersistentLevel")
        self.assertEqual(payload["loaded_levels"][0]["persistent"], True)
        self.assertEqual(payload["streaming_levels"][0]["package"], "/Game/Maps/Stream")
        self.assertEqual(payload["maps"][0]["path"], "/Game/Maps/Main")


class ToolRegistrationTests(unittest.TestCase):
    def test_tools_are_listed_without_an_editor(self) -> None:
        os.environ["UE_REMOTE_URL"] = _closed_url()
        tools = asyncio.run(server.mcp.list_tools())
        self.assertEqual(sorted(tool.name for tool in tools), EXPECTED_TOOLS)


class StdioTests(unittest.TestCase):
    def test_stdio_lists_tools_and_reports_not_connected(self) -> None:
        if not PYTHON.is_file():
            self.skipTest("venv python is not installed")
        project_dir = Path(self._make_project())
        url = _closed_url()
        env = os.environ.copy()
        env.update(
            {
                "UE_PROJECT_PATH": str(project_dir / "Demo.uproject"),
                "UE_REMOTE_URL": url,
                "UE_STATUS_TIMEOUT": "1",
                "PYTHONUNBUFFERED": "1",
            }
        )
        result = asyncio.run(_stdio_session(env))
        self.assertEqual(result["tools"], EXPECTED_TOOLS)
        self.assertEqual(result["status"]["error"], "not_connected")
        self.assertTrue(result["summary"]["ok"])
        self.assertEqual(result["summary"]["name"], "Demo")
        self.assertEqual(result["levels"]["error"], "not_connected")
        self.assertEqual(result["python"]["error"], "not_connected")
        self.assertEqual(len(result["assets"]["assets"]), 1)

    def _make_project(self) -> Path:
        import tempfile

        path = Path(tempfile.mkdtemp(prefix="ue-mcp-stdio-"))
        self.addCleanup(lambda: _rmtree(path))
        (path / "Content").mkdir()
        (path / "Content" / "Only.uasset").write_bytes(b"x")
        (path / "Demo.uproject").write_text(
            json.dumps({"EngineAssociation": "5.5", "Modules": [], "Plugins": []}),
            encoding="utf-8",
        )
        return path


class _Stub:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.url = f"http://127.0.0.1:{self._httpd.server_address[1]}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                if self.path.split("?", 1)[0] == "/remote/info":
                    _send_json(
                        self,
                        200,
                        {
                            "HttpRoutes": [
                                {"Path": "/remote/info", "Verb": "Get"},
                                {"Path": "/remote/object/call", "Verb": "Put"},
                            ]
                        },
                    )
                    return
                _send_json(self, 404, {"error": "missing"})

            def do_PUT(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length).decode())
                owner.calls.append(payload)
                code = payload.get("parameters", {}).get("PythonCommand", "")
                if code.startswith("# ue-mcp:list-levels"):
                    body = _marked(
                        {
                            "world": "/Game/Maps/Main.Main",
                            "current_level": "/Game/Maps/Main.Main:PersistentLevel",
                            "loaded_levels": [
                                {"name": "PersistentLevel", "path": "/Game/Maps/Main.Main:PersistentLevel"}
                            ],
                            "streaming_levels": [],
                            "maps": [{"name": "Main", "path": "/Game/Maps/Main"}],
                        }
                    )
                elif code.startswith("# ue-mcp:list-actors"):
                    body = _marked(
                        {
                            "actors": [
                                {
                                    "label": "Floor",
                                    "class": "StaticMeshActor",
                                    "path": "/Game/Maps/Main.Main:PersistentLevel.Floor",
                                }
                            ],
                            "matched": 1,
                            "truncated": False,
                        }
                    )
                else:
                    body = {
                        "ReturnValue": True,
                        "CommandResult": "done",
                        "LogOutput": [{"Type": "Info", "Output": "hello-from-editor\n"}],
                    }
                _send_json(self, 200, body)

            def log_message(self, fmt: str, *args: object) -> None:
                return

        return Handler

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)


def _send_json(handler: BaseHTTPRequestHandler, status: int, payload: dict[str, Any]) -> None:
    data = json.dumps(payload).encode()
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(data)))
    handler.end_headers()
    handler.wfile.write(data)


def _marked(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "ReturnValue": True,
        "CommandResult": "",
        "LogOutput": [{"Type": "Info", "Output": editor.MARKER + json.dumps(payload) + "\n"}],
    }


def _closed_url() -> str:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    return f"http://127.0.0.1:{port}"


def _restore(name: str, value: str | None) -> None:
    if value is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = value


def _rmtree(path: Path) -> None:
    import shutil

    shutil.rmtree(path, ignore_errors=True)


def _exec_snippet(source: str, unreal_module: types.ModuleType) -> dict[str, Any]:
    previous = sys.modules.get("unreal")
    sys.modules["unreal"] = unreal_module
    buffer = io.StringIO()
    try:
        with redirect_stdout(buffer):
            exec(compile(source, "<ue-snippet>", "exec"), {"__name__": "__main__"})
    finally:
        if previous is None:
            sys.modules.pop("unreal", None)
        else:
            sys.modules["unreal"] = previous
    text = buffer.getvalue()
    index = text.rfind(editor.MARKER)
    assert index >= 0, text
    return json.loads(text[index + len(editor.MARKER) :])


def _obj(**methods: Any) -> Any:
    return types.SimpleNamespace(**methods)


def _fake_unreal_for_actors() -> types.ModuleType:
    module = types.ModuleType("unreal")

    def actor(label: str, class_name: str) -> Any:
        return _obj(
            get_actor_label=lambda: label,
            get_name=lambda: label,
            get_class=lambda: _obj(get_name=lambda: class_name),
            get_path_name=lambda: f"/Game/Maps/Main.{label}",
            get_folder_path=lambda: "Props",
            get_actor_location=lambda: _obj(x=1, y=2, z=3),
        )

    subsystem = _obj(
        get_all_level_actors=lambda: [
            actor("Floor", "StaticMeshActor"),
            actor("Sky", "SkyLight"),
            actor("FloorTrim", "StaticMeshActor"),
        ]
    )

    def get_editor_subsystem(cls: type) -> Any:
        if cls.__name__ == "EditorActorSubsystem":
            return subsystem
        raise RuntimeError(cls.__name__)

    module.EditorActorSubsystem = type("EditorActorSubsystem", (), {})
    module.get_editor_subsystem = get_editor_subsystem
    return module


def _fake_unreal_for_levels() -> types.ModuleType:
    module = types.ModuleType("unreal")
    persistent = _obj(
        get_name=lambda: "PersistentLevel",
        get_path_name=lambda: "/Game/Maps/Main.Main:PersistentLevel",
    )
    streaming = _obj(
        get_name=lambda: "Stream",
        get_path_name=lambda: "/Game/Maps/Stream.Stream",
        get_world_asset_package_name=lambda: "/Game/Maps/Stream",
        get_loaded_level=lambda: persistent,
    )
    world = _obj(
        get_path_name=lambda: "/Game/Maps/Main.Main",
        persistent_level=persistent,
        streaming_levels=[streaming],
    )
    subsystems = {
        "UnrealEditorSubsystem": _obj(get_editor_world=lambda: world),
        "LevelEditorSubsystem": _obj(get_current_level=lambda: persistent),
    }

    def get_editor_subsystem(cls: type) -> Any:
        return subsystems[cls.__name__]

    asset = _obj(asset_name="Main", package_name="/Game/Maps/Main")
    registry = _obj(get_assets=lambda filt: [asset])
    module.UnrealEditorSubsystem = type("UnrealEditorSubsystem", (), {})
    module.LevelEditorSubsystem = type("LevelEditorSubsystem", (), {})
    module.EditorActorSubsystem = type("EditorActorSubsystem", (), {})
    module.get_editor_subsystem = get_editor_subsystem
    module.AssetRegistryHelpers = _obj(get_asset_registry=lambda: registry)
    module.ARFilter = lambda **kwargs: kwargs
    module.TopLevelAssetPath = lambda package, name: f"{package}.{name}"
    return module


async def _stdio_session(env: dict[str, str]) -> dict[str, Any]:
    import tempfile

    params = StdioServerParameters(
        command=str(PYTHON),
        args=["-m", "unreal_mcp"],
        cwd=str(ROOT),
        env=env,
    )
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as err:
        try:
            async with stdio_client(params, errlog=err) as (read, write):
                async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=20)) as session:
                    await session.initialize()
                    listed = await session.list_tools()
                    status = _tool_json(await session.call_tool("editor_status", {}))
                    summary = _tool_json(await session.call_tool("summarize_uproject", {}))
                    levels = _tool_json(await session.call_tool("list_levels", {}))
                    python = _tool_json(await session.call_tool("run_python", {"code": "print(1)"}))
                    assets = _tool_json(await session.call_tool("list_project_assets", {}))
        except Exception as exc:
            err.seek(0)
            detail = err.read()
            raise AssertionError(f"{exc}\n--- stderr ---\n{detail}") from exc
    return {
        "tools": sorted(tool.name for tool in listed.tools),
        "status": status,
        "summary": summary,
        "levels": levels,
        "python": python,
        "assets": assets,
    }


def _tool_json(result: Any) -> dict[str, Any]:
    if result.isError:
        text = " ".join(getattr(block, "text", "") for block in result.content)
        raise AssertionError(text)
    text = "\n".join(getattr(block, "text", "") for block in result.content)
    return json.loads(text)


if __name__ == "__main__":
    unittest.main()
