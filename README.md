# Unreal Engine MCP

Stdio MCP server for Cursor. It reads an Unreal `.uproject` and Content assets from disk, and it runs Python in a live editor through the [Remote Control HTTP API](https://dev.epicgames.com/documentation/en-us/unreal-engine/remote-control-api-http-reference-for-unreal-engine) (`PUT /remote/object/call`).

The process lists every tool with the editor closed. Live tools then return `"error": "not_connected"`.

## Install

```bash
cd /workspace
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

## Cursor MCP config

Paste this into Cursor MCP settings (Cursor Settings → MCP, or your `mcp.json`):

```json
{
  "mcpServers": {
    "unreal-engine": {
      "command": "/workspace/.venv/bin/python",
      "args": ["-m", "unreal_mcp"],
      "cwd": "/workspace",
      "env": {
        "UE_PROJECT_PATH": "/absolute/path/to/YourProject.uproject",
        "UE_REMOTE_URL": "http://127.0.0.1:30010"
      }
    }
  }
}
```

Set `UE_PROJECT_PATH` to the `.uproject` you want to manage. `UE_REMOTE_URL` is the editor HTTP endpoint. Leave it on localhost.

## Editor setup for live tools

In the editor, enable **Python Editor Script Plugin** and **Remote Control API**, then restart.

Unreal 5.4 and later also need an allowlist before remote Python calls succeed. Put this in the project’s `Config/DefaultRemoteControl.ini`:

```ini
[/Script/RemoteControlCommon.RemoteControlSettings]
RemoteControlHttpServerPort=30010
bRestrictServerAccess=True
bAllowAnyRemoteFunctionCall=False
bEnableRemotePythonExecution=True
+CustomAllowedRemoteFunctionCalls=(ClassPath="/Script/PythonScriptPlugin.PythonScriptLibrary",FunctionName="ExecutePythonCommandEx",bAllowChildClasses=False)
```

Keep the HTTP server on `127.0.0.1`. `run_python` executes inside the editor with that machine’s privileges.

## Tools

| Tool | Editor |
| --- | --- |
| `summarize_uproject` | Closed editor is fine. Reads engine association, modules, and plugins. |
| `list_project_assets` | Closed editor is fine. Lists `.uasset` and `.umap` files under `Content` and plugin `Content` folders. |
| `editor_status` | Reports whether `UE_REMOTE_URL` is up. |
| `run_python` | Runs a snippet via `ExecutePythonCommandEx`. |
| `list_levels` | Open world, streaming levels, and World assets. |
| `list_actors` | Actors in the open level. Optional `name_contains` and `class_contains` filters. |

`execution_mode` for `run_python` is `ExecuteFile` (multi-line script, the default), `ExecuteStatement`, or `EvaluateStatement`. If the `ExecuteFile` text is a `.py` path that exists on the editor machine, Unreal runs that file.

## Limit

Disk tools work while Unreal Editor is closed, and the server still advertises every tool. `run_python`, `list_levels`, and `list_actors` need the editor running with Remote Control listening. Until then they return JSON like:

```json
{
  "ok": false,
  "error": "not_connected",
  "connected": false,
  "url": "http://127.0.0.1:30010",
  "message": "Unreal Editor is not connected at http://127.0.0.1:30010. Start the editor with the Remote Control API and Python Editor Script Plugin enabled."
}
```

Check the server without an editor:

```bash
/workspace/.venv/bin/python -m unittest discover -s /workspace/tests -v
```
