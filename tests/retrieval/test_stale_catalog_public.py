"""Source snapshot failures remain actionable without certifying empty search."""
import asyncio
import hashlib
import json
import sys
from pathlib import Path

import pytest

from ken.db import connect, init_schema
from ken.indexer import index_files


@pytest.fixture
def catalog_project(tmp_path):
    (tmp_path / ".ken").mkdir()
    (tmp_path / ".ken/meta.json").write_text("{}")
    source = tmp_path / "target.py"
    source.write_text("def capture_target():\n    return 1\n")
    with connect(tmp_path / ".ken/ken.db") as conn:
        init_schema(conn)
        index_files(conn, tmp_path, [Path("target.py")])
    return tmp_path


@pytest.mark.parametrize("change", ["missing", "changed"])
def test_best_search_reports_stale_source_without_mutating_index(catalog_project, change):
    from ken.retrieval.public import find_best, render

    source = catalog_project / "target.py"
    indexed_hash = hashlib.sha256(source.read_bytes()).hexdigest()
    if change == "missing":
        source.unlink()
    else:
        source.write_text("def capture_target():\n    return 2\n")
    with connect(catalog_project / ".ken/ken.db") as conn:
        changes = conn.total_changes
        response = find_best(conn, catalog_project, "capture_target", piece_kind="symbol")
        assert conn.total_changes == changes
    assert response["ok"] is False
    assert response["code"] == "source_catalog_stale"
    assert response["results"] == []
    assert response["coverage"]["complete"] is False
    validity = response["source_validity"]
    assert validity["state"] == "stale"
    assert validity["reason"] == change
    assert validity["path"] == "target.py"
    assert validity["indexed_source_hashes"] == [indexed_hash]
    if change == "missing":
        assert validity["current_source_hash"] is None
    else:
        assert validity["current_source_hash"] == hashlib.sha256(source.read_bytes()).hexdigest()
    text = render(response)
    assert "target.py" in text
    assert "incomplete" in text.lower()
    assert "explicit" in response["next_action"].lower()


def test_cli_returns_nonzero_and_structured_diagnostic_for_deleted_source(catalog_project, capsys):
    from ken.cli import main

    (catalog_project / "target.py").unlink()
    assert main(["search-symbols", "capture_target", "--path", str(catalog_project), "--json"]) == 1
    response = json.loads(capsys.readouterr().out)
    assert response["code"] == "source_catalog_stale"
    assert response["source_validity"]["path"] == "target.py"
    assert response["coverage"]["complete"] is False


def test_retrieval_index_can_prune_missing_rows_without_reinstall(catalog_project, monkeypatch, capsys):
    import numpy as np
    from ken.cli import main
    from ken.retrieval.profile import EncoderSpec, RetrievalProfile

    class Encoder:
        def embed_passages(self, texts):
            return [np.array([1., 0.], dtype=np.float32) for _ in texts]

    spec = EncoderSpec("test/provided", "d" * 40, "provided")
    profile = RetrievalProfile(spec, spec)
    monkeypatch.setattr("ken.retrieval.candidates.active_profile", lambda *_a, **_kw: profile)
    monkeypatch.setattr("ken.retrieval.indexing.load_encoder", lambda _spec: Encoder())
    monkeypatch.setattr("ken.retrieval.representations.load_encoder", lambda _spec: Encoder())
    (catalog_project / "target.py").unlink()
    (catalog_project / "live.py").write_text("def live_helper():\n    return 7\n")
    runtime_file = Path(".infinidev/infinidev.db")
    (catalog_project / runtime_file.parent).mkdir()
    (catalog_project / runtime_file).write_text("runtime state")
    with connect(catalog_project / ".ken/ken.db") as conn:
        index_files(conn, catalog_project, [runtime_file])

    assert main(["retrieval", "index", "--path", str(catalog_project), "--prune", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["pruned_files"] == 2
    with connect(catalog_project / ".ken/ken.db") as conn:
        assert [row["path"] for row in conn.execute("SELECT path FROM ci_files")] == ["live.py"]
    assert (catalog_project / runtime_file).read_text() == "runtime state"


def test_install_explains_profile_mismatch(catalog_project):
    from ken.install import install
    from ken.retrieval.profile import EncoderSpec, RetrievalProfile
    from ken.status import status_report

    spec = EncoderSpec("test/provided", "d" * 40, "provided")
    profile = RetrievalProfile(spec, spec)
    (catalog_project / ".ken/meta.json").write_text('{"project_id":"test-project"}')
    with connect(catalog_project / ".ken/ken.db") as conn:
        conn.executemany("INSERT INTO meta(key,value) VALUES (?,?)", [
            ("retrieval_profile", json.dumps(profile.to_dict())),
            ("retrieval_profile_fingerprint", "outdated"),
        ])
    with pytest.raises(SystemExit, match="ken retrieval index --path . --prune"):
        install(catalog_project, no_wire=True, verbose=False)
    report = status_report(catalog_project)
    assert report["index_health"]["profile_reindex_required"] is True
    assert any("ken retrieval index --path . --prune" in item
               for item in report["recommendations"])


def test_mcp_text_search_honors_scope_and_excludes_runtime_db(catalog_project, monkeypatch):
    from ken.mcp import server

    monkeypatch.setattr(server, "_PROJECT_ROOT", catalog_project)
    files = {
        "src/target.py": b"needle\n",
        "src/local.db": b"SQLite format 3\0needle\n",
        ".infinidev/infinidev.db": b"needle\n",
        "elsewhere.py": b"needle\n",
    }
    for name, data in files.items():
        path = catalog_project / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(data)
    with connect(catalog_project / ".ken/ken.db") as conn:
        index_files(conn, catalog_project, list(map(Path, files)))
    for literal in (True, False):
        scoped = server.ken_find("needle", scope="text", literal=literal, path="src")
        assert [row["path"] for row in scoped["results"]] == ["src/target.py"]
    exact = server.ken_find("needle", scope="text", literal=True, path="src/target.py")
    assert [row["path"] for row in exact["results"]] == ["src/target.py"]
    broad = server.ken_find("needle", scope="text", literal=True)
    assert {row["path"] for row in broad["results"]} == {"src/target.py", "elsewhere.py"}


def test_blast_radius_identifies_a_symbol_target_as_wrong_contract(catalog_project, monkeypatch):
    from ken.mcp import server

    monkeypatch.setattr(server, "_PROJECT_ROOT", catalog_project)
    response = server.ken_related("target.py::capture_target", relation="blast_radius")
    assert response["ok"] is False
    assert response["code"] == "invalid_target"
    assert "relation=impact" in response["next_action"]


def test_unrelated_deleted_document_is_reported_before_models_or_projection(catalog_project, monkeypatch):
    from ken.retrieval import best_search
    from ken.retrieval.public import find_best

    document = catalog_project / "notes.md"
    document.write_text("# Prior contract\nAn indexed document that later disappears.\n")
    with connect(catalog_project / ".ken/ken.db") as conn:
        index_files(conn, catalog_project, [Path("notes.md")])
        document.unlink()

        def unavailable_models():
            raise AssertionError("stale sources must not trigger model preparation")

        monkeypatch.setattr(best_search, "default_resources", unavailable_models)
        changes = conn.total_changes
        response = find_best(conn, catalog_project, "Find the function that captures output for presentation")
        assert conn.total_changes == changes
    assert response["code"] == "source_catalog_stale"
    assert response["source_validity"]["path"] == "notes.md"
    assert response["coverage"]["complete"] is False
    assert response["results"] == []


def test_unreadable_indexed_source_has_unknown_validity(catalog_project, monkeypatch):
    from ken.retrieval.public import find_best

    original = Path.read_bytes
    source = catalog_project / "target.py"

    def read(path):
        if path == source:
            raise PermissionError("fixture source is unreadable")
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", read)
    with connect(catalog_project / ".ken/ken.db") as conn:
        response = find_best(conn, catalog_project, "capture_target")
    assert response["code"] == "source_catalog_stale"
    assert response["source_validity"]["state"] == "unknown"
    assert response["source_validity"]["reason"] == "unreadable"
    assert response["coverage"]["complete"] is False


def test_stdio_mcp_returns_diagnostic_instead_of_unexpected_tool_error(catalog_project):
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client
    from ken.mcp import server

    (catalog_project / "target.py").unlink()

    async def exercise():
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "ken", "mcp", str(catalog_project)],
            env={"PYTHONPATH": str(Path(server.__file__).resolve().parents[2]),
                 "PYTHONDONTWRITEBYTECODE": "1", "HF_HUB_OFFLINE": "1"},
        )
        with (catalog_project / "mcp.log").open("w") as log:
            async with stdio_client(params, errlog=log) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    result = await session.call_tool("ken_find", {
                        "query": "capture_target", "scope": "symbols",
                        "piece_kind": "symbol", "output_format": "json",
                    })
                    assert not result.is_error
                    response = json.loads("\n".join(c.text for c in result.content if c.type == "text"))
                    assert response["code"] == "source_catalog_stale"
                    assert response["coverage"]["complete"] is False
                    compact = await session.call_tool("ken_find", {
                        "query": "capture_target", "scope": "symbols",
                    })
                    assert not compact.is_error
                    text = "\n".join(c.text for c in compact.content if c.type == "text")
                    assert "target.py" in text
                    assert "source_catalog_stale" in text

    asyncio.run(exercise())
