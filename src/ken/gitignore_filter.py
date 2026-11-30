"""Walk a project tree honouring `.gitignore` and root `.kenignore`.

`pathspec` parses gitignore-format patterns. We accumulate every
`.gitignore` we encounter and apply them to descendants in scope —
matches git's compositional behaviour without shelling out to git
(which would also work but adds a fork per project).
The root `.kenignore` adds source exclusions without changing Git tracking.
It cannot re-include a path excluded by Git or the built-in rules.

Returned paths are *relative* to the supplied project root, with
forward slashes, mirroring how the DB stores `ci_files.path`.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

from pathspec import GitIgnoreSpec

PROJECT_IGNORE_FILE = ".kenignore"

# Ken-specific extra ignores. Git already ignores these for most users
# but we shouldn't depend on that — also, `.ken/` itself contains the
# database we're writing to and must never be indexed.
ALWAYS_IGNORE = (
    ".ken/",
    ".git/",
    ".hg/",
    ".svn/",
    ".claude/",        # claude code's local workspace state
    ".infinidev/",     # Infinidev's local workspace state
    ".agents/skills/", # assistant examples must not compete with project code
    ".agents/plugins/ken/",
    ".opencode/skills/",
    ".dsh/skills/",
    "__pycache__/",
    "*.pyc",
    ".venv/",
    "node_modules/",
    "vendor/",
    "third_party/",
    "target/",
    "dist/",
    "build/",
    ".DS_Store",
    # Lockfiles and minified/generated bundles carry high token volume with no source signal.
    "Cargo.lock",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "uv.lock",
    "poetry.lock",
    "composer.lock",
    "Gemfile.lock",
    "*.min.js",
    "*.min.css",
    "*.map",
    # Binary media, fonts, archives, compiled artifacts and model/database files.
    "*.png",
    "*.jpg",
    "*.jpeg",
    "*.gif",
    "*.webp",
    "*.ico",
    "*.pdf",
    "*.woff",
    "*.woff2",
    "*.ttf",
    "*.otf",
    "*.zip",
    "*.tar",
    "*.gz",
    "*.wasm",
    "*.onnx",
    "*.npy",
    "*.npz",
    "*.sqlite",
    "*.sqlite3",
    "*.db",
)


def _read_gitignore(path: Path) -> list[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []


def _make_spec(patterns: Iterable[str]) -> GitIgnoreSpec:
    return GitIgnoreSpec.from_lines(list(patterns))


@dataclass(frozen=True)
class _ScopedSpec:
    base: Path
    spec: GitIgnoreSpec
    prefix_length: int


class GitignoreMatcher:
    """Gitignore matcher that composes root and nested `.gitignore` files."""

    def __init__(self, project_root: Path) -> None:
        self.root = project_root.resolve()
        self._always_spec = _make_spec(ALWAYS_IGNORE)
        self._project_spec = _make_spec(_read_gitignore(self.root / PROJECT_IGNORE_FILE))
        self._specs: dict[Path, GitIgnoreSpec] = {
            Path("."): _make_spec(_read_gitignore(self.root / ".gitignore")),
        }

    def is_ignored(self, rel: Path, *, is_dir: bool = False) -> bool:
        """Return whether *rel* is ignored by applicable gitignore rules."""
        rel = Path(rel)
        always_path = rel.as_posix() + "/" if is_dir else rel.as_posix()
        if self._always_spec.match_file(always_path):
            return True
        if self._project_spec.match_file(always_path):
            return True
        ignored: bool | None = None
        for scoped in self._applicable_specs(rel):
            # Applicability already guarantees an ancestor directory. Strip its
            # complete path prefix without re-walking pathlib parents per rule.
            local = always_path[scoped.prefix_length:]
            result = scoped.spec.check_file(local)
            if result.include is not None:
                ignored = bool(result.include)
        return bool(ignored)

    def is_ignored_file(self, rel: Path) -> bool:
        """Check a known file without traversing its parent directories."""
        return self.is_ignored(rel) or any(
            parent != Path(".") and self.is_ignored(parent, is_dir=True)
            for parent in rel.parents
        )

    def _applicable_specs(self, rel: Path) -> list[_ScopedSpec]:
        specs: list[_ScopedSpec] = []
        parent = rel.parent
        for base in _ancestor_dirs(parent):
            spec = self._spec_for(base)
            if spec.patterns:
                prefix_length = 0 if base == Path(".") else len(base.as_posix()) + 1
                specs.append(_ScopedSpec(base, spec, prefix_length))
        return specs

    def _spec_for(self, rel_dir: Path) -> GitIgnoreSpec:
        rel_dir = Path(".") if rel_dir == Path("") else rel_dir
        spec = self._specs.get(rel_dir)
        if spec is not None:
            return spec
        gi = self.root / rel_dir / ".gitignore"
        if gi.is_file():
            spec = _make_spec(_read_gitignore(gi))
        else:
            spec = _make_spec(())
        self._specs[rel_dir] = spec
        return spec


def _ancestor_dirs(rel_dir: Path) -> Iterator[Path]:
    yield Path(".")
    if rel_dir == Path("."):
        return
    cur = Path(".")
    for part in rel_dir.parts:
        cur = cur / part
        yield cur


def iter_files(project_root: Path, *, path: str | Path = ".") -> Iterator[Path]:
    """Yield every file under *project_root* not ignored by gitignore.

    Composes nested `.gitignore` files with root `.kenignore` and the static
    `ALWAYS_IGNORE` set. We don't recurse into a directory that's
    itself ignored, which is the only way to avoid traversing
    `.venv/` and `node_modules/` on real-world projects (those can
    contain millions of files).
    """
    for relative, is_dir in iter_entries(project_root, path=path):
        if not is_dir:
            yield relative


def iter_entries(project_root: Path, *, path: str | Path = ".") -> Iterator[tuple[Path, bool]]:
    """Yield visible files and directories using the same authoritative ignores."""
    from ken._paths import resolve_project_path

    root = project_root.resolve()
    target = resolve_project_path(root, path)
    matcher = GitignoreMatcher(root)
    # Keep repository-relative identities and inherited ignore rules while
    # avoiding all sibling subtrees for a scoped search. An ignored ancestor
    # must still prune the target, even if a descendant negates the pattern.
    ancestor = Path()
    for part in target.relative_to(root).parts:
        ancestor /= part
        if matcher.is_ignored(ancestor, is_dir=True):
            return

    stack: list[Path] = [target]
    while stack:
        cur = stack.pop()
        try:
            entries = sorted(cur.iterdir())
        except OSError:
            continue
        for entry in entries:
            try:
                rel = entry.relative_to(root)
            except ValueError:
                continue
            rel_posix = rel.as_posix()
            is_dir = entry.is_dir()
            if matcher.is_ignored(Path(rel_posix), is_dir=is_dir):
                continue
            if is_dir:
                yield rel, True
                stack.append(entry)
            elif entry.is_file():
                yield rel, False
