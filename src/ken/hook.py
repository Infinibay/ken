"""Short-lived hook shims invoked by supported coding agents.

Each `ken hook ...` subcommand reads the agent's JSON event payload from
stdin, finds the installed project via walk-up, and POSTs an event to
the per-project daemon, spawning it if needed.

Hooks **never** raise to the caller:
  * If we can't find a project, we print to stderr and exit 0 — the
    user just isn't in a ken-installed project.
  * If the daemon can't be reached after a spawn attempt, we log
    silently and exit 0 — keeping ken from blocking the agent is more
    important than capturing every event.

Stdout is reserved for hook-driven context injection. On
`UserPromptSubmit`, the daemon may return a `<context-rank>` block and
the hook prints only that block so the host CLI can prepend it to the
model-visible prompt.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from ken import _paths
from ken.cli import _read_hook_payload
from ken.daemon import client


def dispatch_hook(args: argparse.Namespace) -> int:
    payload = _read_hook_payload()
    antigravity = _is_antigravity_host(args, payload)

    root = _resolve_project_root(payload)
    if root is None:
        print("ken: no .ken project at or above cwd, skipping hook", file=sys.stderr)
        if antigravity:
            _write_antigravity_output({})
        return 0

    session_id = _session_id(payload)
    if not session_id:
        print("ken: hook payload missing session_id; skipping", file=sys.stderr)
        if antigravity:
            _write_antigravity_output({})
        return 0

    block = ""
    try:
        if args.hook_cmd == "session-start":
            resp = client.post(
                root, "/sessions/start", {"session_id": session_id, "cwd": payload.get("cwd")}
            )
            # The daemon returns a resume brief ("where you left off").
            # Print it to stdout so the host CLI injects it as the new
            # session's context — no recall call from the model required.
            block = (resp or {}).get("context_block") or ""
        elif args.hook_cmd == "session-end":
            client.post(root, "/sessions/end", {"session_id": session_id})
        elif args.hook_cmd == "user-prompt":
            prompt_text = _prompt_text(payload)
            body: dict[str, Any] = {"session_id": session_id, "prompt": prompt_text}
            turn_key = _turn_key(payload, prompt_text)
            if turn_key is not None:
                body["turn_key"] = turn_key
            resp = client.post(root, "/prompts", body)
            # The daemon may want to inject context — print it to stdout so
            # the host CLI prepends it to the model's view of the prompt.
            block = (resp or {}).get("context_block") or ""
        elif args.hook_cmd == "tool-call":
            if antigravity and args.phase == "post":
                # Antigravity wires only PostToolUse so ken never overrides
                # PreToolUse permission decisions. Record the interaction on
                # successful completion, then report the post event.
                post_body = _tool_call_body(session_id, "post", payload)
                if post_body.get("success", True):
                    client.post(
                        root,
                        "/tools/pre",
                        _tool_call_body(session_id, "pre", payload),
                    )
                client.post(root, "/tools/post", post_body)
            else:
                phase_path = "/tools/pre" if args.phase == "pre" else "/tools/post"
                client.post(
                    root, phase_path, _tool_call_body(session_id, args.phase, payload)
                )
        elif args.hook_cmd == "stop":
            # Codex passes ``last_assistant_message`` directly in the
            # payload; Claude Code passes ``transcript_path`` and Antigravity
            # passes ``transcriptPath``. Prefer the direct field when present.
            direct = payload.get("last_assistant_message")
            if isinstance(direct, str) and direct:
                assistant_text = direct
            else:
                transcript = payload.get("transcript_path") or payload.get("transcriptPath")
                assistant_text = _extract_last_assistant_text(transcript)
            client.post(
                root,
                "/turn-end",
                {"session_id": session_id, "assistant_text": assistant_text},
            )
        else:
            print(f"ken: unknown hook subcommand: {args.hook_cmd}", file=sys.stderr)
            if antigravity:
                _write_antigravity_output({})
            return 0
    except Exception as exc:  # pragma: no cover - belt + suspenders
        print(f"ken: hook error ({args.hook_cmd}): {exc}", file=sys.stderr)

    if antigravity:
        if args.hook_cmd in {"session-start", "user-prompt"} and block.strip():
            _write_antigravity_output(
                {"injectSteps": [{"systemMessage": {"systemMessage": block}}]}
            )
        else:
            _write_antigravity_output({})
    elif block.strip():
        sys.stdout.write(block)
    return 0


def _is_antigravity_host(args: argparse.Namespace, payload: dict[str, Any]) -> bool:
    if getattr(args, "host", "default") == "antigravity":
        return True
    return "conversationId" in payload or "hookEventName" in payload


def _write_antigravity_output(data: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(data) + "\n")


def _resolve_project_root(payload: dict[str, Any]) -> Path | None:
    root = _paths.find_project_root()
    if root is not None:
        return root
    candidates: list[str] = []
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd:
        candidates.append(cwd)
    workspaces = payload.get("workspacePaths")
    if isinstance(workspaces, list):
        candidates.extend(p for p in workspaces if isinstance(p, str) and p)
    for raw in candidates:
        found = _paths.find_project_root(Path(raw))
        if found is not None:
            return found
    return None


def _session_id(payload: dict[str, Any]) -> str | None:
    for key in ("session_id", "conversationId"):
        sid = payload.get(key)
        if isinstance(sid, str) and sid:
            return sid
    return None


def _prompt_text(payload: dict[str, Any]) -> str:
    for key in ("prompt", "lastUserInput"):
        value = payload.get(key)
        if isinstance(value, str):
            return value
    return ""


def _turn_key(payload: dict[str, Any], prompt_text: str) -> str | None:
    """Identify a single Antigravity turn so PreInvocation ranks once per user prompt."""
    initial_steps = payload.get("initialNumSteps")
    if isinstance(initial_steps, int):
        return f"{initial_steps}:{prompt_text}"
    return None


def _tool_call_body(session_id: str, phase: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Project a hook tool payload into the daemon's tool-call API.

    Accepts Claude Code / Codex (`tool_name`, `tool_input`, `tool_response`),
    Antigravity (`toolCall: {name, args}`, `error`), and ken's normalized
    shape (`tool`, `input`, `output`).
    """
    tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    body: dict[str, Any] = {
        "session_id": session_id,
        "tool": (
            payload.get("tool_name")
            or tool_call.get("name")
            or payload.get("tool")
            or ""
        ),
        "input": (
            payload.get("tool_input")
            or tool_call.get("args")
            or payload.get("input")
            or {}
        ),
    }
    if phase == "post":
        body["output"] = payload.get("tool_response") or payload.get("output")
        if "error" in payload:
            body["success"] = not bool(payload.get("error"))
        else:
            body["success"] = bool(payload.get("success", True))
    return body


def _extract_last_assistant_text(
    transcript_path: Any, max_bytes: int = 50_000
) -> str:
    """Return concatenated text content of the most recent assistant entry.

    Some hosts provide the final assistant text directly; Claude Code
    instead gives us a transcript JSONL path on `Stop`. We tail the last
    ~50 KB, walk backwards to the latest ``type=assistant`` line, and
    pull out text content blocks. Returns ``""`` on any error because
    missing transcript signal should not block the hook.
    """
    if not isinstance(transcript_path, str) or not transcript_path:
        return ""
    p = Path(transcript_path)
    if not p.is_file():
        return ""
    try:
        size = p.stat().st_size
        with p.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                fh.readline()  # discard the partial first line
            chunk = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return ""

    for raw in reversed(chunk.splitlines()):
        line = raw.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if entry.get("type") != "assistant":
            continue
        msg = entry.get("message") or {}
        content = msg.get("content") or []
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            texts: list[str] = []
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    txt = block.get("text")
                    if isinstance(txt, str):
                        texts.append(txt)
            return "\n".join(texts)
        return ""
    return ""


__all__ = ["dispatch_hook"]
