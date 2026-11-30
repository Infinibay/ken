"""gitignore-aware project tree walk."""

from __future__ import annotations

from pathlib import Path

from ken.gitignore_filter import iter_files


def _touch(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("")


def test_iter_files_respects_root_gitignore(tmp_path):
    _touch(tmp_path / "a.py")
    _touch(tmp_path / "secret.env")
    _touch(tmp_path / "src" / "b.py")
    (tmp_path / ".gitignore").write_text("*.env\n")
    rels = sorted(p.as_posix() for p in iter_files(tmp_path))
    assert "a.py" in rels
    assert "src/b.py" in rels
    assert "secret.env" not in rels
    # .gitignore itself is NOT ignored (it's not in ALWAYS_IGNORE).
    assert ".gitignore" in rels


def test_iter_files_skips_always_ignore(tmp_path):
    """Built-in patterns: .ken/, .git/, node_modules/, __pycache__/, etc."""
    _touch(tmp_path / "good.py")
    _touch(tmp_path / ".ken" / "ken.db")
    _touch(tmp_path / ".git" / "HEAD")
    _touch(tmp_path / "node_modules" / "x" / "y.js")
    _touch(tmp_path / "__pycache__" / "x.pyc")
    rels = {p.as_posix() for p in iter_files(tmp_path)}
    assert "good.py" in rels
    assert all(not r.startswith(".ken/") for r in rels)
    assert all(not r.startswith(".git/") for r in rels)
    assert all(not r.startswith("node_modules/") for r in rels)
    assert all(not r.startswith("__pycache__/") for r in rels)


def test_iter_files_works_without_gitignore(tmp_path):
    """No .gitignore → just the ALWAYS_IGNORE set applies."""
    _touch(tmp_path / "a.py")
    _touch(tmp_path / "b.py")
    rels = {p.as_posix() for p in iter_files(tmp_path)}
    assert rels == {"a.py", "b.py"}


def test_kenignore_excludes_archives_without_changing_git_rules(tmp_path, monkeypatch):
    _touch(tmp_path / "src/current.py")
    _touch(tmp_path / "docs/validation/project/src/old.py")
    (tmp_path / ".kenignore").write_text("docs/validation/\n")
    original = Path.iterdir

    def iterdir(path):
        assert path != tmp_path / "docs/validation", "Ignored archive was traversed"
        return original(path)

    monkeypatch.setattr(Path, 'iterdir', iterdir)
    paths = set(iter_files(tmp_path))
    assert Path("src/current.py") in paths
    assert Path("docs/validation/project/src/old.py") not in paths
    assert list(iter_files(tmp_path, path="docs/validation/project")) == []
    assert (tmp_path / "docs/validation/project/src/old.py").is_file()
    assert not (tmp_path / ".gitignore").exists()


def test_kenignore_negation_cannot_override_git_or_builtin_exclusions(tmp_path):
    for name in ("src/drop.py", "src/keep.py", "secret.env", ".ken/cache.py"):
        _touch(tmp_path / name)
    (tmp_path / ".gitignore").write_text("*.env\n")
    (tmp_path / ".kenignore").write_text("src/*.py\n!src/keep.py\n!secret.env\n!.ken/\n")
    paths = {p.as_posix() for p in iter_files(tmp_path)}
    assert "src/keep.py" in paths
    assert not paths.intersection({"src/drop.py", "secret.env", ".ken/cache.py"})


def test_iter_files_yields_only_files_not_directories(tmp_path):
    _touch(tmp_path / "src" / "a.py")
    rels = list(iter_files(tmp_path))
    # Each entry is a file; no directory entries.
    for r in rels:
        full = tmp_path / r
        assert full.is_file()


def test_iter_files_skips_pyc_via_glob_pattern(tmp_path):
    _touch(tmp_path / "x.py")
    _touch(tmp_path / "x.pyc")
    rels = {p.as_posix() for p in iter_files(tmp_path)}
    assert "x.py" in rels
    assert "x.pyc" not in rels


def test_iter_files_respects_nested_gitignore(tmp_path):
    _touch(tmp_path / "pkg" / "app.py")
    _touch(tmp_path / "pkg" / "local.env")
    _touch(tmp_path / "pkg" / "cache" / "data.json")
    (tmp_path / "pkg" / ".gitignore").write_text("*.env\ncache/\n")

    rels = {p.as_posix() for p in iter_files(tmp_path)}

    assert "pkg/app.py" in rels
    assert "pkg/.gitignore" in rels
    assert "pkg/local.env" not in rels
    assert "pkg/cache/data.json" not in rels


def test_iter_files_nested_gitignore_scope_does_not_escape(tmp_path):
    _touch(tmp_path / "app.py")
    _touch(tmp_path / "keep.env")
    _touch(tmp_path / "nested" / "drop.env")
    (tmp_path / "nested" / ".gitignore").write_text("*.env\n")

    rels = {p.as_posix() for p in iter_files(tmp_path)}

    assert "keep.env" in rels
    assert "nested/drop.env" not in rels


def test_iter_files_respects_subrepo_gitignore(tmp_path):
    _touch(tmp_path / "service-a" / "src" / "app.py")
    _touch(tmp_path / "service-a" / "out" / "bundle.js")
    _touch(tmp_path / "service-b" / "out" / "bundle.js")
    (tmp_path / "service-a" / ".git").mkdir(parents=True)
    (tmp_path / "service-a" / ".gitignore").write_text("out/\n")

    rels = {p.as_posix() for p in iter_files(tmp_path)}

    assert "service-a/src/app.py" in rels
    assert "service-a/out/bundle.js" not in rels
    assert "service-b/out/bundle.js" in rels


def test_scoped_walk_keeps_ancestor_rules_and_never_visits_siblings(tmp_path, monkeypatch):
    _touch(tmp_path / "pkg/src/keep.py")
    _touch(tmp_path / "pkg/src/drop.py")
    _touch(tmp_path / "sibling/unrelated.py")
    (tmp_path / ".gitignore").write_text("drop.py\n")
    (tmp_path / "pkg/.gitignore").write_text("*.py\n!src/keep.py\n")
    expected = {p for p in iter_files(tmp_path) if p.is_relative_to("pkg/src")}
    original = Path.iterdir

    def iterdir(path):
        assert path != tmp_path / "sibling", "Scoped scan visited an unrelated subtree"
        return original(path)

    monkeypatch.setattr(Path, "iterdir", iterdir)
    actual = set(iter_files(tmp_path, path="pkg/src"))
    assert actual == expected == {Path("pkg/src/keep.py")}


def test_scoped_walk_cannot_reenter_an_ignored_ancestor(tmp_path):
    _touch(tmp_path / "ignored/src/keep.py")
    (tmp_path / ".gitignore").write_text("ignored/\n")
    (tmp_path / "ignored/src/.gitignore").write_text("!keep.py\n")
    assert list(iter_files(tmp_path, path="ignored/src")) == []


def test_scoped_walk_rejects_escape_and_resolves_internal_target(tmp_path):
    import pytest

    _touch(tmp_path / "pkg/a.py")
    (tmp_path / "alias").symlink_to(tmp_path / "pkg", target_is_directory=True)
    assert list(iter_files(tmp_path, path="alias")) == [Path("pkg/a.py")]
    with pytest.raises(ValueError, match="escapes project"):
        list(iter_files(tmp_path, path=".."))


def test_iter_files_skips_vendor_lockfiles_and_binaries(tmp_path):
    _touch(tmp_path / "src" / "main.rs")
    _touch(tmp_path / "vendor" / "dep" / "lib.rs")
    _touch(tmp_path / "third_party" / "ext" / "code.c")
    _touch(tmp_path / "Cargo.lock")
    _touch(tmp_path / "assets" / "logo.png")
    rels = {p.as_posix() for p in iter_files(tmp_path)}
    assert rels == {"src/main.rs"}
