"""Read an Unreal project from disk. These calls do not need a running editor."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Iterator

SKIP_DIRS = {
    ".git",
    ".venv",
    "Binaries",
    "DerivedDataCache",
    "Intermediate",
    "Saved",
    "__pycache__",
    "node_modules",
}
DEFAULT_EXTENSIONS = {".uasset", ".umap"}
SCAN_CAP = 100_000
MAX_LIMIT = 2000


def find_project() -> tuple[Path | None, dict[str, Any] | None]:
    """Resolve the .uproject from UE_PROJECT_PATH, or from the working directory."""
    raw = os.environ.get("UE_PROJECT_PATH", "").strip()
    if raw:
        path = Path(raw).expanduser()
        if path.is_file() and path.suffix.lower() == ".uproject":
            return path.resolve(), None
        if path.is_dir():
            found = _search_uproject(path.resolve(), max_depth=2)
            if found is not None:
                return found, None
            return None, _project_error(f"No .uproject file under {path}.")
        return None, _project_error(
            f"UE_PROJECT_PATH is not a .uproject file or a directory: {path}."
        )
    found = _search_uproject(Path.cwd().resolve(), max_depth=2)
    if found is not None:
        return found, None
    return None, _project_error(
        "No .uproject file found. Set UE_PROJECT_PATH to a .uproject file "
        "or to a directory that contains one."
    )


def summarize() -> dict[str, Any]:
    """Return engine association, modules, and plugins from the .uproject file."""
    project_file, error = find_project()
    if error is not None or project_file is None:
        return error or _project_error("No .uproject file found.")
    try:
        data = json.loads(project_file.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        return {
            "ok": False,
            "error": "invalid_uproject",
            "file": str(project_file),
            "message": f"Could not read {project_file} as JSON: {exc}",
        }
    if not isinstance(data, dict):
        return {
            "ok": False,
            "error": "invalid_uproject",
            "file": str(project_file),
            "message": f"{project_file} must contain a JSON object.",
        }
    root = project_file.parent
    content = root / "Content"
    plugin_dirs = _plugin_content_dirs(root)
    return {
        "ok": True,
        "file": str(project_file),
        "name": project_file.stem,
        "directory": str(root),
        "file_version": data.get("FileVersion"),
        "engine_association": data.get("EngineAssociation"),
        "category": data.get("Category") or "",
        "description": data.get("Description") or "",
        "modules": _modules(data),
        "plugins": _plugins(data),
        "target_platforms": _string_list(data.get("TargetPlatforms")),
        "additional_plugin_directories": _string_list(data.get("AdditionalPluginDirectories")),
        "content_dir": str(content),
        "content_dir_exists": content.is_dir(),
        "plugin_content_dirs": [str(path) for path in plugin_dirs],
        "keys": sorted(str(key) for key in data.keys()),
    }


def list_assets(subdir: str = "", extension: str = "", limit: int = 200) -> dict[str, Any]:
    """List .uasset and .umap files under Content and plugin Content folders."""
    project_file, error = find_project()
    if error is not None or project_file is None:
        return error or _project_error("No .uproject file found.")
    root = project_file.parent
    extensions = _extensions(extension)
    if extensions is None:
        return {
            "ok": False,
            "error": "invalid_extension",
            "message": "extension must be a file suffix such as uasset or umap.",
        }
    roots, root_error = _scan_roots(root, subdir)
    if root_error is not None:
        root_error["file"] = str(project_file)
        return root_error
    capped = max(1, min(int(limit), MAX_LIMIT))
    assets: list[dict[str, Any]] = []
    matched = 0
    scan_capped = False
    try:
        for path in _iter_files(roots):
            if path.suffix.lower() not in extensions:
                continue
            matched += 1
            if matched > SCAN_CAP:
                scan_capped = True
                matched -= 1
                break
            if len(assets) < capped:
                rel = path.relative_to(root).as_posix()
                assets.append(
                    {
                        "asset_path": _asset_path(root, path),
                        "relative_file": rel,
                        "extension": path.suffix.lower(),
                        "bytes": path.stat().st_size,
                    }
                )
    except OSError as exc:
        return {
            "ok": False,
            "error": "scan_failed",
            "file": str(project_file),
            "message": f"Could not scan project files: {exc}",
        }
    assets.sort(key=lambda item: item["asset_path"])
    return {
        "ok": True,
        "file": str(project_file),
        "directory": str(root),
        "content_roots": [str(path) for path in roots],
        "count": len(assets),
        "matched": matched,
        "truncated": matched > len(assets) or scan_capped,
        "scan_capped": scan_capped,
        "assets": assets,
    }


def _project_error(message: str) -> dict[str, Any]:
    return {"ok": False, "error": "project_not_found", "message": message}


def _search_uproject(root: Path, max_depth: int) -> Path | None:
    matches: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        current = Path(dirpath)
        try:
            depth = len(current.relative_to(root).parts)
        except ValueError:
            dirnames.clear()
            continue
        dirnames[:] = sorted(name for name in dirnames if name not in SKIP_DIRS)
        if depth > max_depth:
            dirnames.clear()
            continue
        for name in filenames:
            if name.lower().endswith(".uproject"):
                matches.append(current / name)
        if depth >= max_depth:
            dirnames.clear()
    if not matches:
        return None
    matches.sort(key=lambda path: (len(path.relative_to(root).parts), str(path)))
    return matches[0].resolve()


def _modules(data: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for item in data.get("Modules") or []:
        if not isinstance(item, dict):
            continue
        rows.append(
            {
                "name": item.get("Name"),
                "type": item.get("Type"),
                "loading_phase": item.get("LoadingPhase"),
            }
        )
    return rows


def _plugins(data: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for item in data.get("Plugins") or []:
        if isinstance(item, str):
            rows.append({"name": item, "enabled": True})
        elif isinstance(item, dict):
            rows.append(
                {
                    "name": item.get("Name"),
                    "enabled": bool(item.get("Enabled", True)),
                }
            )
    return rows


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value]


def _extensions(extension: str) -> set[str] | None:
    text = extension.strip().lower()
    if not text:
        return set(DEFAULT_EXTENSIONS)
    if any(sep in text for sep in ("/", "\\", " ")):
        return None
    if not text.startswith("."):
        text = f".{text}"
    if len(text) < 2:
        return None
    return {text}


def _scan_roots(root: Path, subdir: str) -> tuple[list[Path], dict[str, Any] | None]:
    text = subdir.strip()
    if not text:
        return _default_roots(root), None
    candidate = _candidate_dir(root, text)
    if isinstance(candidate, dict):
        return [], candidate
    if candidate.is_dir() and _inside(root, candidate):
        return [candidate], None
    return [], {
        "ok": False,
        "error": "subdir_not_found",
        "message": f"No directory named {text!r} under {root} or {root / 'Content'}.",
    }


def _candidate_dir(root: Path, text: str) -> Path | dict[str, Any]:
    raw = Path(text)
    if raw.is_absolute():
        options = [raw.expanduser().resolve()]
    else:
        relative = Path(text.replace("\\", "/").lstrip("/"))
        if ".." in relative.parts:
            return _invalid_subdir()
        direct = (root / relative).resolve()
        under_content = (root / "Content" / relative).resolve()
        options = [path for path in (direct, under_content) if path.is_dir()] or [direct]
    for candidate in options:
        if _inside(root, candidate):
            return candidate
    return _invalid_subdir()


def _default_roots(root: Path) -> list[Path]:
    found: list[Path] = []
    content = root / "Content"
    if content.is_dir():
        found.append(content.resolve())
    plugins = root / "Plugins"
    if plugins.is_dir():
        for pattern in ("*/Content", "*/*/Content"):
            for path in sorted(plugins.glob(pattern)):
                if path.is_dir():
                    resolved = path.resolve()
                    if resolved not in found and _inside(root, resolved):
                        found.append(resolved)
    return found


def _iter_files(roots: list[Path]) -> Iterator[Path]:
    for root in roots:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(name for name in dirnames if name not in SKIP_DIRS)
            for name in sorted(filenames):
                yield Path(dirpath) / name


def _asset_path(project_root: Path, file: Path) -> str:
    parts = file.relative_to(project_root).parts
    mount = ""
    rest = parts
    if parts and parts[0] == "Content":
        mount = "/Game"
        rest = parts[1:]
    elif "Content" in parts:
        index = parts.index("Content")
        if index > 0:
            mount = "/" + parts[index - 1]
            rest = parts[index + 1 :]
    if not rest:
        return mount or "/"
    stem = Path(rest[-1]).stem
    body = "/".join((*rest[:-1], stem))
    return f"{mount}/{body}" if mount else body


def _plugin_content_dirs(root: Path) -> list[Path]:
    return [path for path in _default_roots(root) if path.name == "Content" and path.parent != root]


def _invalid_subdir() -> dict[str, Any]:
    return {
        "ok": False,
        "error": "invalid_subdir",
        "message": "subdir must stay inside the project directory.",
    }


def _inside(root: Path, path: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True
