"""Antigravity install wiring, autodetection, hooks, and embed indexing perf checks."""

from __future__ import annotations

import argparse
import io
import json
from pathlib import Path

import numpy as np
import pytest

from ken.antigravity_template import (
    ANTIGRAVITY_HOOKS_FILE,
    ANTIGRAVITY_MCP_CONFIG,
    ANTIGRAVITY_PLUGIN_DIR,
    ANTIGRAVITY_PLUGIN_MANIFEST,
    KEN_ANTIGRAVITY_HOOKS,
    KEN_ANTIGRAVITY_MCP_ENTRY,
    KEN_ANTIGRAVITY_PLUGIN_MANIFEST,
    build_antigravity_mcp_entry,
    merge_antigravity_hooks,
    merge_antigravity_mcp,
    project_uses_antigravity,
    remove_ken_antigravity_hooks,
    remove_ken_antigravity_mcp,
    unwire_antigravity,
    wire_antigravity,
)
from ken.cli import main
from ken.daemon.server import DaemonState, _classify_tool, _extract_target, _handle_prompt
from ken.db import connect, init_schema
from ken.gitignore_filter import iter_files
from ken.hook import dispatch_hook
from ken.install import _detect_agent_wiring, install
from ken.install_uninstall import uninstall


# ── Template merge / remove ────────────────────────────────────────


def test_merge_and_remove_antigravity_mcp_preserves_siblings():
    existing = {
        "mcpServers": {
            "other": {"command": "other-mcp", "args": []},
        }
    }
    merged, touched = merge_antigravity_mcp(existing)
    assert touched is True
    assert merged["mcpServers"]["ken"] == KEN_ANTIGRAVITY_MCP_ENTRY
    assert merged["mcpServers"]["other"] == {"command": "other-mcp", "args": []}

    _, touched_again = merge_antigravity_mcp(merged)
    assert touched_again is False

    cleaned = remove_ken_antigravity_mcp(merged)
    assert "ken" not in cleaned["mcpServers"]
    assert cleaned["mcpServers"]["other"] == {"command": "other-mcp", "args": []}

    empty = remove_ken_antigravity_mcp({"mcpServers": {"ken": KEN_ANTIGRAVITY_MCP_ENTRY}})
    assert empty == {}


def test_merge_and_remove_antigravity_hooks_preserves_siblings():
    existing = {
        "user-lint": {
            "PostToolUse": [
                {"matcher": "run_command", "hooks": [{"command": "./lint.sh"}]}
            ]
        }
    }
    merged, touched = merge_antigravity_hooks(existing)
    assert touched is True
    assert merged["ken"] == KEN_ANTIGRAVITY_HOOKS
    assert merged["user-lint"] == existing["user-lint"]
    # Antigravity hooks deliberately avoid PreToolUse so ken never overrides permissions.
    assert "PreToolUse" not in merged["ken"]
    assert set(merged["ken"]) == {"SessionStart", "PreInvocation", "PostToolUse", "Stop"}

    _, touched_again = merge_antigravity_hooks(merged)
    assert touched_again is False

    cleaned = remove_ken_antigravity_hooks(merged)
    assert cleaned == existing


# ── Autodetection ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    "marker_rel, is_dir",
    [
        (".agents/plugins/ken", True),
        (".agents/plugins/custom", True),
        (".agents/hooks.json", False),
        (".agents/mcp_config.json", False),
        (".agents/rules.json", False),
        (".agents/skills.json", False),
        (".agents/plugins.json", False),
        (".agents/rules/style.md", False),
        (".agent/rules.md", False),
        ("GEMINI.md", False),
    ],
)
def test_autodetects_antigravity_from_local_markers(tmp_path, marker_rel, is_dir):
    target = tmp_path / marker_rel
    if is_dir:
        target.mkdir(parents=True)
        (target / "plugin.json").write_text("{}\n", encoding="utf-8")
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("{}\n", encoding="utf-8")

    assert project_uses_antigravity(tmp_path, projects_dir=tmp_path / "no-registry") is True
    assert _detect_agent_wiring(tmp_path, force_claude=False, force_codex=False) == (
        False,
        False,
        False,
        False,
        True,
    )


def test_codex_agents_skills_alone_does_not_trigger_antigravity(tmp_path):
    (tmp_path / ".codex").mkdir()
    skill = tmp_path / ".agents" / "skills" / "ken-locate-code" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("# skill\n", encoding="utf-8")

    assert project_uses_antigravity(tmp_path, projects_dir=tmp_path / "no-registry") is False
    assert _detect_agent_wiring(tmp_path, force_claude=False, force_codex=False) == (
        False,
        True,
        False,
        False,
        False,
    )


@pytest.mark.parametrize("shape", ["gitFolder", "direct"])
def test_autodetects_antigravity_from_projects_registry(tmp_path, shape):
    project = tmp_path / "my repo"
    project.mkdir()
    registry = tmp_path / "projects"
    registry.mkdir()
    if shape == "gitFolder":
        resource = {"gitFolder": {"folderUri": project.resolve().as_uri()}}
    else:
        resource = {"folderUri": project.resolve().as_uri()}
    (registry / "proj-1.json").write_text(
        json.dumps({"id": "proj-1", "projectResources": {"resources": [resource]}}),
        encoding="utf-8",
    )

    assert project_uses_antigravity(project, projects_dir=registry) is True
    other = tmp_path / "other"
    other.mkdir()
    assert project_uses_antigravity(other, projects_dir=registry) is False


# ── End-to-end install / reinstall / uninstall ─────────────────────


def test_cli_install_antigravity_wires_plugin_skills_and_uninstalls(tmp_path, capsys):
    (tmp_path / "app.py").write_text("def hello():\n    return 1\n", encoding="utf-8")

    rc = main(["install", str(tmp_path), "--antigravity"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Antigravity" in out

    manifest = json.loads((tmp_path / ANTIGRAVITY_PLUGIN_MANIFEST).read_text(encoding="utf-8"))
    mcp_cfg = json.loads((tmp_path / ANTIGRAVITY_MCP_CONFIG).read_text(encoding="utf-8"))
    hooks_cfg = json.loads((tmp_path / ANTIGRAVITY_HOOKS_FILE).read_text(encoding="utf-8"))

    assert manifest == KEN_ANTIGRAVITY_PLUGIN_MANIFEST
    assert mcp_cfg["mcpServers"]["ken"] == build_antigravity_mcp_entry(tmp_path)
    assert "cwd" not in mcp_cfg["mcpServers"]["ken"]
    assert hooks_cfg["ken"] == KEN_ANTIGRAVITY_HOOKS
    assert not (tmp_path / ".claude").exists()
    assert not (tmp_path / ".mcp.json").exists()
    assert len(list((tmp_path / ".agents" / "skills").glob("*/SKILL.md"))) == 8

    # Plugin metadata is excluded from indexed project source files.
    assert list(iter_files(tmp_path)) == [Path("app.py")]

    # Re-running install without flags autodetects Antigravity via `.agents/plugins/ken/`.
    assert _detect_agent_wiring(tmp_path, force_claude=False, force_codex=False) == (
        False,
        False,
        False,
        False,
        True,
    )
    assert main(["install", str(tmp_path), "-q"]) == 0
    assert not (tmp_path / ".claude").exists()

    # Uninstall removes ken plugin files and skills cleanly.
    assert uninstall(tmp_path, keep_db=False) == 0
    assert not (tmp_path / ANTIGRAVITY_PLUGIN_DIR).exists()
    assert not list((tmp_path / ".agents" / "skills").glob("*/SKILL.md"))


def test_unwire_antigravity_preserves_user_additions(tmp_path):
    wire_antigravity(tmp_path, verbose=False)
    mcp_p = tmp_path / ANTIGRAVITY_MCP_CONFIG
    mcp_data = json.loads(mcp_p.read_text(encoding="utf-8"))
    mcp_data["mcpServers"]["custom"] = {"command": "custom-mcp"}
    mcp_p.write_text(json.dumps(mcp_data, indent=2) + "\n", encoding="utf-8")

    unwire_antigravity(tmp_path)

    assert not (tmp_path / ANTIGRAVITY_HOOKS_FILE).exists()
    assert mcp_p.is_file()
    remaining = json.loads(mcp_p.read_text(encoding="utf-8"))
    assert remaining == {"mcpServers": {"custom": {"command": "custom-mcp"}}}
    assert (tmp_path / ANTIGRAVITY_PLUGIN_MANIFEST).is_file()


def test_install_combines_codex_and_antigravity_without_duplicating_skills(tmp_path, capsys):
    install(tmp_path, verbose=True, force_codex=True, force_antigravity=True)
    out = capsys.readouterr().out
    assert (tmp_path / ".codex" / "hooks.json").is_file()
    assert (tmp_path / ANTIGRAVITY_HOOKS_FILE).is_file()
    assert "[skills] Codex and Antigravity share .agents/skills" in out


def test_cli_help_mentions_antigravity_flag(capsys):
    with pytest.raises(SystemExit):
        main(["install", "--help"])
    assert "--antigravity" in capsys.readouterr().out


# ── Antigravity hook protocol & daemon classification ──────────────


def test_antigravity_hooks_emit_valid_json_protocol(tmp_path, monkeypatch, capsys):
    (tmp_path / ".ken").mkdir()
    (tmp_path / ".ken" / "meta.json").write_text("{}", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    posted: list[tuple[str, dict]] = []

    def fake_post(root, endpoint, body):
        posted.append((endpoint, body))
        if endpoint == "/prompts":
            return {"ok": True, "context_block": "<context-rank>\napp.py\n</context-rank>"}
        return {"ok": True}

    monkeypatch.setattr("ken.hook.client.post", fake_post)

    # 1. PreInvocation -> user-prompt injects systemMessage JSON and sends turn_key.
    payload = {
        "conversationId": "conv-42",
        "lastUserInput": "find auth bug",
        "initialNumSteps": 4,
        "hookEventName": "PreInvocation",
        "cwd": str(tmp_path),
    }
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    rc = dispatch_hook(argparse.Namespace(hook_cmd="user-prompt", host="antigravity"))
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out == {
        "injectSteps": [
            {"systemMessage": {"systemMessage": "<context-rank>\napp.py\n</context-rank>"}}
        ]
    }
    assert posted[-1] == (
        "/prompts",
        {
            "session_id": "conv-42",
            "prompt": "find auth bug",
            "turn_key": "4:find auth bug",
        },
    )

    # 2. PostToolUse success -> records pre + post and outputs {}.
    posted.clear()
    tool_payload = {
        "conversationId": "conv-42",
        "hookEventName": "PostToolUse",
        "toolCall": {"id": "t1", "name": "edit_file", "args": {"Path": "src/a.py"}},
    }
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(tool_payload)))
    rc = dispatch_hook(
        argparse.Namespace(hook_cmd="tool-call", phase="post", host="antigravity")
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == {}
    assert [ep for ep, _ in posted] == ["/tools/pre", "/tools/post"]
    assert posted[0][1]["tool"] == "edit_file"
    assert posted[0][1]["input"] == {"Path": "src/a.py"}
    assert posted[1][1]["success"] is True

    # 3. PostToolUse failure -> only posts /tools/post with success=False.
    posted.clear()
    err_payload = {**tool_payload, "error": "permission denied"}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(err_payload)))
    rc = dispatch_hook(
        argparse.Namespace(hook_cmd="tool-call", phase="post", host="antigravity")
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == {}
    assert [ep for ep, _ in posted] == ["/tools/post"]
    assert posted[0][1]["success"] is False


def test_antigravity_hook_outputs_empty_json_when_project_missing(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "sys.stdin",
        io.StringIO(json.dumps({"conversationId": "conv-1", "hookEventName": "SessionStart"})),
    )
    rc = dispatch_hook(argparse.Namespace(hook_cmd="session-start", host="antigravity"))
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == {}


def test_daemon_classifies_antigravity_tools_and_deduplicates_turn_key(tmp_path, monkeypatch):
    assert _extract_target({"Path": "src/app.py"}) == "src/app.py"
    assert _extract_target({"TargetFile": "src/app.py"}) == "src/app.py"
    assert _extract_target({"CommandLine": "pytest src/app.py"}) == "src/app.py"
    assert _classify_tool("read_file", {"Path": "src/app.py"}) == ("read", "src/app.py")
    assert _classify_tool("multi_replace_file_content", {"TargetFile": "src/app.py"}) == (
        "edit",
        "src/app.py",
    )
    assert _classify_tool("run_command", {"CommandLine": "python src/app.py"}) == (
        "read",
        "src/app.py",
    )

    (tmp_path / ".ken").mkdir()
    state = DaemonState(tmp_path, auth_token="tok")
    try:
        class FakeEmbedder:
            def embed_query(self, _text):
                return np.ones(4, dtype=np.float32)

        monkeypatch.setattr("ken.embedder.get_embedder", lambda: FakeEmbedder())
        rank_calls = []

        def fake_rank(*_args, **_kwargs):
            rank_calls.append(1)
            return argparse.Namespace(prompt="q", files=[], symbols=[], findings=[])

        monkeypatch.setattr("ken.ranker.rank", fake_rank)
        monkeypatch.setattr("ken.ranker.output.render_block", lambda *_a, **_k: "block")

        first = _handle_prompt(state, "conv-1", "fix bug", turn_key="0:fix bug")
        second = _handle_prompt(state, "conv-1", "fix bug", turn_key="0:fix bug")
        third = _handle_prompt(state, "conv-1", "fix bug", turn_key="5:fix bug")
        assert first == "block"
        assert second == ""
        assert third == "block"
        assert len(rank_calls) == 2
    finally:
        state.conn.close()


# ── Embed indexing performance fixes ───────────────────────────────


def test_bounded_passage_texts_matches_scalar_implementation():
    from ken.retrieval.model import EntityKey, Passage, Span
    from ken.retrieval.profile import EncoderSpec, RetrievalProfile
    from ken.retrieval.representations import bounded_passage_text, bounded_passage_texts

    class BatchTokenizer:
        def token_count(self, text: str) -> int:
            return len(text.split())

        def token_counts(self, texts: list[str]) -> list[int]:
            return [len(t.split()) for t in texts]

        def token_offsets(self, texts: list[str]) -> list[list[tuple[int, int]]]:
            import re
            return [[(m.start(), m.end()) for m in re.finditer(r"\S+", t)] for t in texts]

    spec = EncoderSpec("fake/model", "a" * 40, "provided", sequence_length=64)
    profile = RetrievalProfile(spec, spec, max_tokens=20)
    passages = [
        Passage(
            EntityKey("a.py", "function", "f"),
            Span(1, 3),
            {
                "identity": "function f",
                "path": "a.py",
                "signature": "def f():",
                "body": "return 1",
                "documentation": "",
            },
            "h",
            Span(1, 3),
            "python",
            "implementation",
            None,
        ),
        Passage(
            EntityKey("b.py", "function", "g"),
            Span(1, 20),
            {
                "identity": "function g " + " ".join(f"id{i}" for i in range(40)),
                "path": "b.py",
                "signature": "def g(" + " ".join(f"arg{i}" for i in range(40)) + "):",
                "body": " ".join(f"tok{i}" for i in range(60)),
                "documentation": " ".join(f"doc{i}" for i in range(50)),
            },
            "h",
            Span(1, 20),
            "python",
            "implementation",
            None,
        ),
        Passage(
            EntityKey("c.py", "function", "h"),
            Span(1, 5),
            {
                "identity": "function h",
                "path": "c.py",
                "signature": "def h():",
                "body": "x = 1",
                "documentation": "Short helpful doc.",
            },
            "h",
            Span(1, 5),
            "python",
            "implementation",
            None,
        ),
    ]
    tok = BatchTokenizer()
    for view in ("identity", "behavior"):
        expected = [bounded_passage_text(p, view, profile, tok) for p in passages]
        actual = bounded_passage_texts(passages, view, profile, tok)
        assert actual == expected


def test_put_embeddings_uses_covering_dimension_index(tmp_path):
    from ken.retrieval.embedding_store import IndexVersionError, put_embeddings

    conn = connect(tmp_path / "ken.db")
    try:
        init_schema(conn)
        plan = conn.execute(
            "EXPLAIN QUERY PLAN "
            "SELECT 1 FROM ci_retrieval_embeddings "
            "WHERE view=? AND model_revision=? AND dimension < ? LIMIT 1",
            ("behavior", "rev-1", 256),
        ).fetchall()
        details = " ".join(str(row["detail"]) for row in plan)
        assert "idx_ci_retrieval_embeddings_dim" in details

        conn.execute(
            "INSERT INTO ci_files(path, content_hash, mtime, indexed_at) VALUES ('a.py', X'00', 0, 0)"
        )
        fid = conn.execute("SELECT id FROM ci_files WHERE path='a.py'").fetchone()[0]
        conn.execute(
            "INSERT INTO ci_passages(file_id, line_start, line_end, fields_json, role) "
            "VALUES (?, 1, 1, '{}', 'implementation')",
            (fid,),
        )
        pid = conn.execute("SELECT id FROM ci_passages LIMIT 1").fetchone()[0]
        from ken.vectors import immediate

        with immediate(conn):
            put_embeddings(
                conn, "behavior", "rev-1", {pid: "hello"}, {pid: np.ones(4, dtype=np.float32)}
            )
        with pytest.raises(IndexVersionError, match="dimension"):
            with immediate(conn):
                put_embeddings(
                    conn, "behavior", "rev-1", {pid: "world"}, {pid: np.ones(8, dtype=np.float32)}
                )
    finally:
        conn.close()


def test_merge_antigravity_mcp_upgrades_legacy_cwd_and_binds_project_root(tmp_path):
    legacy = {
        "mcpServers": {
            "ken": {"command": "ken", "args": ["mcp"], "cwd": "${PLUGIN_ROOT}"},
        }
    }
    merged, touched = merge_antigravity_mcp(legacy, project_root=tmp_path)
    assert touched is True
    assert merged["mcpServers"]["ken"] == {
        "command": "ken",
        "args": ["mcp", str(tmp_path.resolve())],
    }
    assert "cwd" not in merged["mcpServers"]["ken"]
    _, touched_again = merge_antigravity_mcp(merged, project_root=tmp_path)
    assert touched_again is False


def test_mcp_resolve_root_prefers_explicit_then_env_then_plugin_root_then_cwd(
    tmp_path, monkeypatch
):
    from ken.mcp.server import resolve_mcp_root

    proj_a = tmp_path / "proj_a"
    proj_b = tmp_path / "proj_b"
    for p in (proj_a, proj_b):
        (p / ".ken").mkdir(parents=True)
        (p / ".ken" / "meta.json").write_text("{}", encoding="utf-8")
    plugin_b = proj_b / ".agents" / "plugins" / "ken"
    plugin_b.mkdir(parents=True)

    # Even when cwd is proj_a (another workspace), PLUGIN_ROOT resolves proj_b.
    monkeypatch.chdir(proj_a)
    monkeypatch.delenv("KEN_PROJECT_ROOT", raising=False)
    monkeypatch.setenv("PLUGIN_ROOT", str(plugin_b))
    assert resolve_mcp_root(None) == proj_b.resolve()

    # KEN_PROJECT_ROOT overrides PLUGIN_ROOT when explicit start is omitted.
    monkeypatch.setenv("KEN_PROJECT_ROOT", str(proj_a))
    assert resolve_mcp_root(None) == proj_a.resolve()

    # Explicit CLI path overrides both KEN_PROJECT_ROOT and PLUGIN_ROOT.
    assert resolve_mcp_root(proj_b) == proj_b.resolve()

    # Without env vars or explicit path, falls back to cwd.
    monkeypatch.delenv("KEN_PROJECT_ROOT", raising=False)
    monkeypatch.delenv("PLUGIN_ROOT", raising=False)
    assert resolve_mcp_root(None) == proj_a.resolve()
