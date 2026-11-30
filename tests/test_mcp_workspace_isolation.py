"""Tests for justification.evidence path handling, recall workspace isolation, and <context-rank> filtering."""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path

import numpy as np
import pytest

from ken.daemon.server import DaemonState, _record_tool_pre
from ken.db import connect, init_schema
from ken.mcp import server
from ken.memory import list_findings, recall, remember
from ken.ranker import RankedItem, _filter_workspace_paths, is_ephemeral_scratch_path, rank
from ken.ranker.channels import finding_scores
from ken.ranker.output import render_block, visible_file_paths


class _FakeEmbedder:
    def embed_passages(self, texts: list[str]) -> list[np.ndarray]:
        return [self.embed_query(t) for t in texts]

    def embed_query(self, text: str) -> np.ndarray:
        return np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)


@pytest.fixture
def workspaces(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("ken.memory.get_embedder", _FakeEmbedder)
    monkeypatch.setattr("ken.embedder.get_embedder", _FakeEmbedder)

    red = tmp_path / "red"
    other = tmp_path / "LeftToSolve"
    (red / ".ken").mkdir(parents=True)
    (red / ".ken" / "meta.json").write_text("{}", encoding="utf-8")
    (red / "src").mkdir()
    (red / "train.py").write_text("EPOCHS = 10\n", encoding="utf-8")
    (red / "src" / "model.py").write_text("class Model:\n    pass\n", encoding="utf-8")

    (other / ".ken").mkdir(parents=True)
    (other / ".ken" / "meta.json").write_text("{}", encoding="utf-8")
    (other / "solver.py").write_text("SOLVED = True\n", encoding="utf-8")

    conn = connect(red / ".ken" / "ken.db")
    init_schema(conn)
    monkeypatch.setattr(server, "_PROJECT_ROOT", red)
    yield red, other, conn
    conn.close()


# ---- 1. ken_remember justification.evidence -------------------------------


def test_ken_remember_evidence_relative_absolute_and_unindexed_new_file(workspaces):
    red, _other, conn = workspaces
    # Brand-new file created on disk, never indexed into ci_files.
    new_file = red / "fresh_eval.py"
    new_file.write_text("METRIC = 0.99\n", encoding="utf-8")
    assert conn.execute("SELECT COUNT(*) FROM ci_files").fetchone()[0] == 0

    res = server.ken_remember(
        topic="training-pipeline",
        content="Training uses 10 epochs and fresh_eval computes the metric.",
        justification={
            "kind": "observation",
            "rationale": "Read directly from the training and evaluation scripts.",
            "evidence": [
                {"path": "train.py", "note": "relative root path"},
                {"path": str(red / "src" / "model.py"), "note": "absolute workspace path"},
                {"path": "fresh_eval.py", "note": "newly created unindexed file"},
            ],
            "assumptions": ["Default CLI flags are used."],
            "recheck": "Re-read train.py if epochs change.",
        },
    )
    assert res["ok"], res

    recalled = server.ken_recall(topic="training-pipeline")["finding"]
    assert recalled["validity"]["state"] == "unchanged"
    evidence_paths = [e["path"] for e in recalled["justification"]["evidence"]]
    assert evidence_paths == ["train.py", "src/model.py", "fresh_eval.py"]

    deps_by_path = {
        d["path"]: d["sha256"] for d in recalled["justification"]["dependencies"]
    }
    assert deps_by_path["train.py"] == sha256((red / "train.py").read_bytes()).hexdigest()
    assert deps_by_path["src/model.py"] == sha256((red / "src" / "model.py").read_bytes()).hexdigest()
    assert deps_by_path["fresh_eval.py"] == sha256(new_file.read_bytes()).hexdigest()


def test_ken_remember_evidence_invalid_paths_return_actionable_errors(workspaces):
    red, other, _conn = workspaces
    resolved_red = str(red.resolve())

    missing = server.ken_remember(
        topic="missing-evidence",
        content="Should fail with exact missing path.",
        justification={
            "kind": "observation",
            "rationale": "Testing missing file error.",
            "evidence": [{"path": "does_not_exist.py"}],
        },
    )
    assert not missing["ok"]
    assert "does_not_exist.py" in missing["error"]
    assert "not found" in missing["error"]
    assert resolved_red in missing["error"]
    assert "dependency file missing or unsupported" not in missing["error"]

    outside_file = other / "solver.py"
    outside = server.ken_remember(
        topic="outside-evidence",
        content="Should fail with outside workspace error.",
        justification={
            "kind": "observation",
            "rationale": "Testing outside workspace error.",
            "evidence": [{"path": str(outside_file)}],
        },
    )
    assert not outside["ok"]
    assert str(outside_file) in outside["error"]
    assert "outside workspace root" in outside["error"]
    assert resolved_red in outside["error"]

    directory = server.ken_remember(
        topic="dir-evidence",
        content="Should fail when a directory is passed as file evidence.",
        justification={
            "kind": "observation",
            "rationale": "Testing directory error.",
            "evidence": [{"path": "src"}],
        },
    )
    assert not directory["ok"]
    assert "src" in directory["error"]
    assert "directory" in directory["error"]
    assert resolved_red in directory["error"]


# ---- 2. Workspace isolation in ken_recall ---------------------------------


def test_ken_recall_isolates_by_workspace_by_default_and_supports_scope_all(workspaces):
    red, other, conn = workspaces

    # Save 1 finding for `red` first.
    assert server.ken_remember(
        topic="red-lr",
        content="Learning rate for red is 3e-4.",
        anchor_file="train.py",
    )["ok"]

    # Save 5 newer findings belonging to `LeftToSolve` in the same DB (e.g. shared DB
    # or cross-project MCP usage, including inferred workspace from absolute anchor_file).
    for i in range(5):
        out = remember(
            conn,
            f"lts-finding-{i}",
            f"LeftToSolve note {i} about solver heuristics.",
            anchors={"file": str(other / "solver.py")},
            project_root=red,
        )
        assert out["ok"], out

    # Default ken_recall() with no arguments must NOT return LeftToSolve findings.
    default_hits = server.ken_recall(limit=5)
    assert [h["topic"] for h in default_hits] == ["red-lr"]
    assert default_hits[0]["workspace"] == red.resolve().as_posix()

    # Semantic query with default scope also stays inside `red`.
    query_hits = server.ken_recall(query="solver heuristics", limit=5, min_score=0.0)
    assert [h["topic"] for h in query_hits] == ["red-lr"]

    # Global query via scope="all" returns findings across workspaces.
    all_hits = server.ken_recall(limit=10, scope="all")
    all_topics = {h["topic"] for h in all_hits}
    assert "red-lr" in all_topics
    assert "lts-finding-0" in all_topics
    assert "lts-finding-4" in all_topics

    # Invalid scope returns a clear error.
    bad_scope = server.ken_recall(scope="invalid")  # type: ignore[arg-type]
    assert not bad_scope["ok"]
    assert "scope" in bad_scope["error"]


def test_ken_recall_legacy_null_workspace_handling(workspaces):
    red, other, conn = workspaces

    # Legacy finding without workspace, project-local: should still be returned.
    assert remember(conn, "legacy-local", "Local note saved before workspace column.")["ok"]
    conn.execute("UPDATE cr_findings SET workspace = NULL WHERE topic = 'legacy-local'")

    # Legacy finding without workspace, but anchored to an absolute path in another project.
    assert remember(
        conn,
        "legacy-foreign",
        "Foreign note with absolute anchor.",
        anchors={"file": str(other / "solver.py")},
    )["ok"]
    conn.execute("UPDATE cr_findings SET workspace = NULL WHERE topic = 'legacy-foreign'")

    local_hits = list_findings(conn, limit=10, workspace=red)
    assert [h["topic"] for h in local_hits] == ["legacy-local"]

    global_hits = list_findings(conn, limit=10, workspace=None)
    assert {h["topic"] for h in global_hits} == {"legacy-local", "legacy-foreign"}


# ---- 3. <context-rank> workspace & scratch filtering ----------------------


def test_context_rank_filters_out_of_workspace_and_foreign_scratch_paths(
    workspaces, tmp_path: Path
):
    red, other, conn = workspaces

    # Create a real foreign scratch file on disk mimicking Antigravity brain scratch.
    scratch_file = (
        tmp_path
        / ".gemini"
        / "antigravity"
        / "brain"
        / "other-conv-uuid"
        / "scratch"
        / "reply_supermicro.md"
    )
    scratch_file.parent.mkdir(parents=True)
    scratch_file.write_text("# old scratch reply\n", encoding="utf-8")

    assert is_ephemeral_scratch_path(str(scratch_file))
    assert not is_ephemeral_scratch_path("src/model.py")

    files = [
        RankedItem(target=str(scratch_file), target_type="file", score=9.0, reason="reactive:read"),
        RankedItem(target=str(other / "solver.py"), target_type="file", score=8.0, reason="reactive:read"),
        RankedItem(target="../LeftToSolve/solver.py", target_type="file", score=7.5, reason="reactive:read"),
        RankedItem(target=str(red / "train.py"), target_type="file", score=5.0, reason="reactive:edit"),
        RankedItem(target="train.py", target_type="file", score=4.0, reason="fuzzy:0.80"),
        RankedItem(target="src/model.py", target_type="file", score=3.0, reason="fuzzy:0.70"),
    ]
    symbols = [
        RankedItem(target=f"solve ({other / 'solver.py'}:1)", target_type="symbol", score=6.0),
        RankedItem(target=f"Model ({red / 'src' / 'model.py'}:1)", target_type="symbol", score=4.0),
    ]

    kept_files, kept_symbols = _filter_workspace_paths(red, files, symbols)
    assert [f.target for f in kept_files] == ["train.py", "src/model.py"]
    assert kept_files[0].score == 5.0  # deduplicated keeping higher score
    assert [s.target for s in kept_symbols] == ["Model (src/model.py:1)"]

    # End-to-end through rank() + render_block() with a poisoned cr_interactions table.
    conn.execute(
        "INSERT INTO cr_sessions(agent_id, started_at) VALUES (?, 1)",
        ("sess-1",),
    )
    sess_pk = conn.execute("SELECT id FROM cr_sessions WHERE agent_id='sess-1'").fetchone()["id"]
    for bad_path in (str(scratch_file), str(other / "solver.py")):
        conn.execute(
            """
            INSERT INTO cr_interactions(session_id, iteration, event_type, target_kind, target_path, weight, created_at)
            VALUES (?, 1, 'edit', 'file', ?, 2.0, 1)
            """,
            (sess_pk, bad_path),
        )
    conn.execute(
        """
        INSERT INTO cr_interactions(session_id, iteration, event_type, target_kind, target_path, weight, created_at)
        VALUES (?, 1, 'edit', 'file', ?, 2.0, 1)
        """,
        (sess_pk, str(red / "train.py")),
    )

    result = rank(
        conn,
        agent_id="sess-1",
        current_iteration=1,
        prompt="update training loop",
        prompt_embedding=_FakeEmbedder().embed_query("update training loop"),
        project_root=red,
    )
    block = render_block(conn, result, verbose=0)
    exposed = visible_file_paths(block)
    assert exposed == ["train.py"]
    assert "reply_supermicro.md" not in block
    assert "LeftToSolve" not in block


def test_daemon_tool_recording_drops_foreign_and_normalizes_workspace_paths(
    workspaces, tmp_path: Path
):
    red, other, _conn = workspaces
    scratch_file = (
        tmp_path
        / ".gemini"
        / "antigravity"
        / "brain"
        / "conv-123"
        / "scratch"
        / "notes.md"
    )
    scratch_file.parent.mkdir(parents=True)
    scratch_file.write_text("scratch", encoding="utf-8")

    st = DaemonState(red, auth_token="test")
    try:
        st.session_start("sess-rec")
        _record_tool_pre(
            st,
            {"session_id": "sess-rec", "tool": "read_file", "input": {"Path": str(scratch_file)}},
        )
        _record_tool_pre(
            st,
            {"session_id": "sess-rec", "tool": "read_file", "input": {"Path": str(other / "solver.py")}},
        )
        _record_tool_pre(
            st,
            {"session_id": "sess-rec", "tool": "read_file", "input": {"Path": str(red / "src" / "model.py")}},
        )
        rows = st.conn.execute(
            "SELECT target_path FROM cr_interactions ORDER BY id"
        ).fetchall()
        assert [r["target_path"] for r in rows] == ["src/model.py"]
    finally:
        st.conn.close()


def test_ranker_finding_scores_respect_workspace(workspaces):
    red, other, conn = workspaces
    assert remember(conn, "red-note", "Red workspace training note.", project_root=red)["ok"]
    assert remember(conn, "lts-note", "Other workspace solver note.", project_root=other)["ok"]

    hits = finding_scores(
        conn, _FakeEmbedder().embed_query("note"), project_root=red
    )
    assert [h.topic for h in hits] == ["red-note"]
