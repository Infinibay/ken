"""Project-local Antigravity plugin wiring (`.agents/plugins/ken/`).

Antigravity discovers workspace customizations from `<project>/.agents/`:
  * Workspace skills in `.agents/skills/*/SKILL.md` (shared with Codex).
  * Workspace plugins in `.agents/plugins/<name>/` containing:
      - `plugin.json` — plugin manifest declaring the bundle.
      - `mcp_config.json` — project-scoped MCP server registration passing the
        resolved project root explicitly in `args` (Antigravity's stdio
        `mcp_config.json` schema supports `command`, `args`, and `env`, not
        `cwd`; `ken mcp` also falls back to `PLUGIN_ROOT` when invoked without
        an explicit path).
      - `hooks.json` — native Antigravity lifecycle hooks (`SessionStart`,
        `PreInvocation`, `PostToolUse`, `Stop`).

Hooks deliberately wire `PostToolUse` rather than `PreToolUse` so ken
never interferes with Antigravity's tool-permission decisions (`allow` /
`ask` / `deny`) and avoids doubling synchronous hook latency.
"""

from __future__ import annotations

import json
import sys
from copy import deepcopy
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

ANTIGRAVITY_PLUGIN_DIR = ".agents/plugins/ken"
ANTIGRAVITY_PLUGIN_MANIFEST = ".agents/plugins/ken/plugin.json"
ANTIGRAVITY_MCP_CONFIG = ".agents/plugins/ken/mcp_config.json"
ANTIGRAVITY_HOOKS_FILE = ".agents/plugins/ken/hooks.json"

ANTIGRAVITY_TOOL_MATCHER = (
    "read_file|view_file|edit_file|write_file|replace_file_content|"
    "multi_replace_file_content|write_to_file|find_by_name|grep_search|"
    "list_dir|run_command"
)

KEN_ANTIGRAVITY_PLUGIN_MANIFEST: dict[str, Any] = {
    "name": "ken",
    "description": "Ken code intelligence, semantic search, and project memory.",
}

KEN_ANTIGRAVITY_MCP_ENTRY: dict[str, Any] = {
    "command": "ken",
    "args": ["mcp"],
}


def build_antigravity_mcp_entry(project_root: Path | None = None) -> dict[str, Any]:
    """Build the Antigravity ``mcpServers.ken`` entry.

    When *project_root* is provided, pass the resolved project directory
    explicitly as ``ken mcp <root>`` so multi-workspace Antigravity hosts
    never bind the MCP server to another workspace's cwd.
    """
    if project_root is None:
        return deepcopy(KEN_ANTIGRAVITY_MCP_ENTRY)
    return {
        "command": "ken",
        "args": ["mcp", str(project_root.resolve())],
    }

KEN_ANTIGRAVITY_HOOKS: dict[str, Any] = {
    "SessionStart": [
        {
            "type": "command",
            "command": "ken hook session-start --host antigravity",
        }
    ],
    "PreInvocation": [
        {
            "type": "command",
            "command": "ken hook user-prompt --host antigravity",
        }
    ],
    "PostToolUse": [
        {
            "matcher": ANTIGRAVITY_TOOL_MATCHER,
            "hooks": [
                {
                    "type": "command",
                    "command": "ken hook tool-call --phase post --host antigravity",
                }
            ],
        }
    ],
    "Stop": [
        {
            "type": "command",
            "command": "ken hook stop --host antigravity",
        }
    ],
}

# Workspace markers that uniquely identify Antigravity (not `.agents/skills/`
# alone, which Codex also uses).
_LOCAL_FILES = (
    ".agents/hooks.json",
    ".agents/mcp_config.json",
    ".agents/rules.json",
    ".agents/skills.json",
    ".agents/plugins.json",
    "GEMINI.md",
)
_LOCAL_DIRS = (
    ".agents/plugins",
    ".agents/rules",
    ".agent",
)


def project_uses_antigravity(
    root: Path, *, projects_dir: Path | None = None
) -> bool:
    """True when *root* has Antigravity project markers or is registered in Antigravity."""
    resolved = root.resolve()
    if (resolved / ANTIGRAVITY_PLUGIN_DIR).is_dir():
        return True
    for rel in _LOCAL_FILES:
        if (resolved / rel).is_file():
            return True
    for rel in _LOCAL_DIRS:
        candidate = resolved / rel
        if candidate.is_dir() and _has_entries(candidate):
            return True
    return _is_registered_antigravity_project(resolved, projects_dir=projects_dir)


def _has_entries(path: Path) -> bool:
    try:
        return any(path.iterdir())
    except OSError:
        return False


def _is_registered_antigravity_project(
    resolved_root: Path, *, projects_dir: Path | None = None
) -> bool:
    """Check whether Antigravity's local project registry references *resolved_root*."""
    base = (
        projects_dir
        if projects_dir is not None
        else Path.home() / ".gemini" / "config" / "projects"
    )
    if not base.is_dir():
        return False
    try:
        entries = list(base.glob("*.json"))
    except OSError:
        return False
    for path in entries:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for uri in _iter_folder_uris(data):
            folder = _file_uri_to_path(uri)
            if folder is not None and folder == resolved_root:
                return True
    return False


def _iter_folder_uris(obj: Any) -> list[str]:
    uris: list[str] = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key == "folderUri" and isinstance(value, str):
                uris.append(value)
            else:
                uris.extend(_iter_folder_uris(value))
    elif isinstance(obj, list):
        for item in obj:
            uris.extend(_iter_folder_uris(item))
    return uris


def _file_uri_to_path(uri: str) -> Path | None:
    parsed = urlparse(uri)
    if parsed.scheme != "file":
        return None
    raw_path = unquote(parsed.path)
    if not raw_path:
        return None
    try:
        return Path(raw_path).resolve()
    except OSError:
        return None


def merge_antigravity_mcp(
    existing: dict[str, Any] | None,
    *,
    project_root: Path | None = None,
) -> tuple[dict[str, Any], bool]:
    """Return ``(merged_config, touched)`` for Antigravity ``mcp_config.json``."""
    merged = deepcopy(existing) if isinstance(existing, dict) else {}
    servers = merged.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError("Expected `mcpServers` to be a JSON object")
    desired = build_antigravity_mcp_entry(project_root)
    if servers.get("ken") == desired:
        return merged, False
    servers["ken"] = desired
    return merged, True


def remove_ken_antigravity_mcp(existing: dict[str, Any]) -> dict[str, Any]:
    """Inverse of merge: drop only ``mcpServers.ken``."""
    out = deepcopy(existing)
    servers = out.get("mcpServers")
    if not isinstance(servers, dict):
        return out
    servers.pop("ken", None)
    if not servers:
        out.pop("mcpServers", None)
    return out


def merge_antigravity_hooks(
    existing: dict[str, Any] | None,
) -> tuple[dict[str, Any], bool]:
    """Return ``(merged_hooks_doc, touched)`` for Antigravity ``hooks.json``.

    Antigravity ``hooks.json`` maps top-level named hooks (e.g. ``"ken"``) to
    their event specs. Any sibling hook groups authored by the user are
    preserved untouched.
    """
    merged = deepcopy(existing) if isinstance(existing, dict) else {}
    if merged.get("ken") == KEN_ANTIGRAVITY_HOOKS:
        return merged, False
    merged["ken"] = deepcopy(KEN_ANTIGRAVITY_HOOKS)
    return merged, True


def remove_ken_antigravity_hooks(existing: dict[str, Any]) -> dict[str, Any]:
    """Inverse of merge: drop ken-owned hook entries while preserving user hooks."""
    out = deepcopy(existing)
    ken_group = out.get("ken")
    if isinstance(ken_group, dict) and _is_ken_hook_group(ken_group):
        out.pop("ken", None)
    return out


def _is_ken_hook_group(group: dict[str, Any]) -> bool:
    """True if every command handler in *group* invokes ``ken hook``."""
    commands = _collect_hook_commands(group)
    return bool(commands) and all(cmd.startswith("ken hook") for cmd in commands)


def _collect_hook_commands(group: dict[str, Any]) -> list[str]:
    commands: list[str] = []
    for event, entries in group.items():
        if event == "enabled" or not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if "command" in entry and isinstance(entry["command"], str):
                commands.append(entry["command"])
            nested = entry.get("hooks")
            if isinstance(nested, list):
                for handler in nested:
                    if isinstance(handler, dict) and isinstance(
                        handler.get("command"), str
                    ):
                        commands.append(handler["command"])
    return commands


def _ensure_not_symlink(root: Path, relative: str) -> Path:
    path = root
    for part in Path(relative).parts:
        path = path / part
        if path.is_symlink():
            raise ValueError(f"Antigravity config path is a symlink: {relative}")
    return path


def _read_json_object(path: Path, label: str) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        print(
            f"[antigravity] {path} is not valid JSON ({exc}); aborting",
            file=sys.stderr,
        )
        raise SystemExit(2) from None
    if not isinstance(parsed, dict):
        print(
            f"[antigravity] {label} must be a JSON object; aborting",
            file=sys.stderr,
        )
        raise SystemExit(2)
    return parsed


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def wire_antigravity(root: Path, *, verbose: bool) -> None:
    """Create or update the project-local Antigravity plugin for ken."""
    resolved = root.resolve()
    manifest_p = _ensure_not_symlink(resolved, ANTIGRAVITY_PLUGIN_MANIFEST)
    mcp_p = _ensure_not_symlink(resolved, ANTIGRAVITY_MCP_CONFIG)
    hooks_p = _ensure_not_symlink(resolved, ANTIGRAVITY_HOOKS_FILE)

    # 1. plugin.json
    existing_manifest = _read_json_object(manifest_p, ANTIGRAVITY_PLUGIN_MANIFEST)
    if existing_manifest is None:
        _write_json(manifest_p, KEN_ANTIGRAVITY_PLUGIN_MANIFEST)
        if verbose:
            print(f"[antigravity] created {ANTIGRAVITY_PLUGIN_MANIFEST}")
    else:
        merged_manifest = {**KEN_ANTIGRAVITY_PLUGIN_MANIFEST, **existing_manifest}
        merged_manifest["name"] = "ken"
        if merged_manifest != existing_manifest:
            _write_json(manifest_p, merged_manifest)
            if verbose:
                print(f"[antigravity] updated {ANTIGRAVITY_PLUGIN_MANIFEST}")

    # 2. mcp_config.json
    existing_mcp = _read_json_object(mcp_p, ANTIGRAVITY_MCP_CONFIG)
    merged_mcp, mcp_touched = merge_antigravity_mcp(existing_mcp, project_root=resolved)
    if mcp_touched or not mcp_p.is_file():
        _write_json(mcp_p, merged_mcp)
        if verbose:
            print(
                f"[antigravity] registered `ken` MCP server in {ANTIGRAVITY_MCP_CONFIG}"
            )
    elif verbose:
        print(
            f"[antigravity] {ANTIGRAVITY_MCP_CONFIG} already registers ken — leaving alone"
        )

    # 3. hooks.json
    existing_hooks = _read_json_object(hooks_p, ANTIGRAVITY_HOOKS_FILE)
    merged_hooks, hooks_touched = merge_antigravity_hooks(existing_hooks)
    if hooks_touched or not hooks_p.is_file():
        _write_json(hooks_p, merged_hooks)
        if verbose:
            print(f"[antigravity] wired lifecycle hooks into {ANTIGRAVITY_HOOKS_FILE}")
    elif verbose:
        print(
            f"[antigravity] {ANTIGRAVITY_HOOKS_FILE} already had ken hooks — left alone"
        )


def unwire_antigravity(root: Path) -> None:
    """Remove ken's Antigravity plugin entries while preserving user additions."""
    resolved = root.resolve()
    plugin_dir = resolved / ANTIGRAVITY_PLUGIN_DIR
    if not plugin_dir.exists() or plugin_dir.is_symlink():
        return

    mcp_p = resolved / ANTIGRAVITY_MCP_CONFIG
    if mcp_p.is_file() and not mcp_p.is_symlink():
        try:
            existing = json.loads(mcp_p.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            existing = None
        if isinstance(existing, dict):
            cleaned = remove_ken_antigravity_mcp(existing)
            if cleaned != existing:
                if cleaned:
                    _write_json(mcp_p, cleaned)
                    print(
                        f"[antigravity] removed ken entry from {ANTIGRAVITY_MCP_CONFIG}"
                    )
                else:
                    mcp_p.unlink()
                    print(
                        f"[antigravity] {ANTIGRAVITY_MCP_CONFIG} now empty — deleted"
                    )

    hooks_p = resolved / ANTIGRAVITY_HOOKS_FILE
    if hooks_p.is_file() and not hooks_p.is_symlink():
        try:
            existing = json.loads(hooks_p.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            existing = None
        if isinstance(existing, dict):
            cleaned = remove_ken_antigravity_hooks(existing)
            if cleaned != existing:
                if cleaned:
                    _write_json(hooks_p, cleaned)
                    print(
                        f"[antigravity] removed ken hooks from {ANTIGRAVITY_HOOKS_FILE}"
                    )
                else:
                    hooks_p.unlink()
                    print(
                        f"[antigravity] {ANTIGRAVITY_HOOKS_FILE} now empty — deleted"
                    )

    manifest_p = resolved / ANTIGRAVITY_PLUGIN_MANIFEST
    if manifest_p.is_file() and not manifest_p.is_symlink():
        siblings = [p for p in plugin_dir.iterdir() if p != manifest_p]
        if not siblings:
            try:
                manifest = json.loads(manifest_p.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                manifest = None
            if manifest == KEN_ANTIGRAVITY_PLUGIN_MANIFEST:
                manifest_p.unlink()

    # Prune empty `.agents/plugins/ken` and `.agents/plugins` without touching
    # unrelated files or `.agents/` itself.
    for directory in (plugin_dir, plugin_dir.parent):
        try:
            directory.rmdir()
        except OSError:
            break
