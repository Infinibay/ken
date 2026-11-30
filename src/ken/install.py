"""`ken install` — wire a project up for ken.

Steps:
  1. Validate / create `.ken/` inside the project root.
  2. Generate a project_id (uuid) + auth token, persist to `.ken/meta.json`.
  3. Open / create the SQLite DB, apply the schema.
  4. Add `.ken/` to the project's `.gitignore` (if there is one and the
     entry isn't there yet).
  5. Merge ken's hook entries into `.claude/settings.json` when Claude is
     requested/detected, or by default for a fresh project.
  6. Register ken in `.mcp.json` for Claude installs.
  7. Merge Codex hooks and MCP config into `.codex/` when Codex is
     requested/detected.
  8. Register the ken MCP server in ``opencode.json`` / ``opencode.jsonc``
     for OpenCode, create a project-local Cordis overlay for DeepSeek, or
     create a project-local plugin in ``.agents/plugins/ken/`` for Antigravity.
  9. Install bundled, problem-oriented skills for the selected agents.
  10. Run the initial code index, verbose by default. Embeddings are
     optional via ``ken install --embed`` because full-repo embedding can
     be expensive on very large codebases.

``ken install --claude`` / ``--codex`` / ``--opencode`` / ``--deepseek`` /
``--antigravity`` force wiring for their respective agents. Without explicit
flags, install detects existing `.claude/` / `.codex/` / `opencode.json` /
`.dsh/` / Antigravity project config; fresh projects default to Claude.

Idempotent. Re-running on an installed project re-applies the schema
(noop), re-merges hooks (dedup), and runs an incremental re-index
(unchanged files short-circuit on hash).
"""

from __future__ import annotations

import json
import secrets
import stat
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from ken import _paths
from ken.antigravity_template import project_uses_antigravity, wire_antigravity
from ken.db import connect, init_schema, set_meta
from ken.deepseek_template import launch_command, wire_deepseek
from ken.gitignore_filter import iter_files
from ken.hooks_template import merge_settings, write_settings
from ken.indexer import index_files
from ken.skills.installation import install_skills

CLAUDE_SETTINGS = ".claude/settings.json"
MCP_SETTINGS = ".mcp.json"
CODEX_HOOKS_FILE = ".codex/hooks.json"
CODEX_CONFIG_FILE = ".codex/config.toml"
# OpenCode looks for an opencode.json / opencode.jsonc at the project
# root. We try both — whichever exists is the one we'll merge into.
# If both exist we leave them alone (the user has chosen a convention).
OPENCODE_CONFIG_FILES = ("opencode.json", "opencode.jsonc")
EMBED_PRIORITY_SUFFIXES = {
    ".py",
    ".rs",
    ".js",
    ".jsx",
    ".ts",
    ".tsx",
    ".go",
    ".java",
    ".c",
    ".h",
}
LOW_PRIORITY_PARTS = {
    ".github",
    "docs",
    "doc",
    "documentation",
    "examples",
    "fixtures",
    "samples",
    "test",
    "tests",
    "tools",
    "vendor",
}


@dataclass
class InstallResult:
    project_root: Path
    project_id: str
    db_path: Path
    files_indexed: int
    symbols: int
    elapsed_s: float


def install(
    project_path: Path,
    *,
    verbose: bool = True,
    force_claude: bool = False,
    force_codex: bool = False,
    force_opencode: bool = False,
    force_deepseek: bool = False,
    force_antigravity: bool = False,
    embed: bool = False,
    embed_limit: int | None = None,
    no_wire: bool = False,
    agents_md: bool | None = None,
    prepare_retrieval: bool = True,
) -> InstallResult:
    """Install ken into *project_path*.  Prints progress to stdout.

    ``no_wire=True`` indexes the project and provisions ``.ken/`` (meta,
    DB, schema) but skips assistant hooks, MCP config, and skills. Use it
    when an external host (e.g. the Infinidev desktop app) drives ken's
    daemon directly and should not touch ``.claude/`` / ``.codex/`` /
    ``.mcp.json``.
    """
    if embed_limit is not None and embed_limit < 0:
        raise SystemExit("error: --embed-limit must be >= 0")
    root = project_path.resolve()
    if not root.is_dir():
        raise SystemExit(f"error: not a directory: {root}")

    ken_dir = _paths.ken_dir(root)
    ken_dir.mkdir(parents=True, exist_ok=True)

    # Step 1: meta.json — generate a project id + auth token if missing.
    meta_p = _paths.meta_path(root)
    if meta_p.is_file():
        meta = json.loads(meta_p.read_text(encoding="utf-8"))
        if verbose:
            print(f"[meta] reusing existing project_id={meta['project_id']}")
    else:
        meta = {
            "project_id": str(uuid.uuid4()),
            "auth_token": secrets.token_urlsafe(32),
            "created_at_ms": int(time.time() * 1000),
            "project_path": str(root),
        }
        meta_p.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
        if verbose:
            print(f"[meta] created .ken/meta.json (project_id={meta['project_id']})")

    # Step 2: DB schema.
    db_p = _paths.db_path(root)
    fresh_db = not db_p.is_file()
    conn = connect(db_p)
    try:
        init_schema(conn)
        from ken.retrieval.embedding_store import IndexVersionError
        from ken.retrieval.indexing import ProjectionIndexer

        try:
            ProjectionIndexer.for_active(conn)
        except IndexVersionError as exc:
            raise SystemExit(
                f"error: {exc}\n"
                "From the project root, run `ken retrieval index --path . --prune`, "
                "then retry installation if you need to update the wiring."
            ) from None
        set_meta(conn, "project_id", meta["project_id"])
        set_meta(conn, "ken_version", _ken_version())
        # Pin the project's embedding model (records the recommended default
        # for a fresh DB; keeps an existing DB's model on re-install).
        from ken.embedder import configure_for_project

        active_model = configure_for_project(conn)
        if verbose:
            print(
                f"[db] {'created' if fresh_db else 'opened'} {db_p.relative_to(root)}"
            )
            print(f"[embed] model: {active_model}")

        # Step 3: .gitignore — add `.ken/` if there's a gitignore at project root.
        _ensure_gitignore(root, verbose=verbose)

        if no_wire:
            (
                install_claude,
                install_codex,
                install_opencode,
                install_deepseek,
                install_antigravity,
            ) = (
                False,
                False,
                False,
                False,
                False,
            )
            if verbose:
                print("[hooks] --no-wire: skipping assistant hooks, MCP, and skills")
        else:
            (
                install_claude,
                install_codex,
                install_opencode,
                install_deepseek,
                install_antigravity,
            ) = _detect_agent_wiring(
                root,
                force_claude=force_claude,
                force_codex=force_codex,
                force_opencode=force_opencode,
                force_deepseek=force_deepseek,
                force_antigravity=force_antigravity,
            )

        # Step 4: Claude Code hooks + MCP registration.
        if install_claude:
            _wire_claude_hooks(root, verbose=verbose)
            _wire_mcp(root, verbose=verbose)
        elif verbose:
            print(
                "[hooks] Claude config not detected — skipping .claude/.mcp.json wiring"
            )

        # Step 4b: Codex CLI hooks + MCP.
        if install_codex:
            _wire_codex(root, verbose=verbose, force=force_codex)
        elif verbose:
            print("[codex] Codex config not detected — skipping .codex wiring")

        # Step 4c: OpenCode MCP registration.
        if install_opencode:
            _wire_opencode(root, verbose=verbose)
        elif verbose:
            print(
                "[opencode] OpenCode config not detected — skipping opencode.json wiring"
            )

        # Step 4d: Antigravity plugin (MCP + hooks).
        if install_antigravity:
            try:
                wire_antigravity(root, verbose=verbose)
            except ValueError as exc:
                raise SystemExit(f"error: {exc}") from exc
        elif verbose:
            print(
                "[antigravity] Antigravity config not detected — skipping .agents/plugins/ken wiring"
            )

        # Skills follow the same host selection as hooks and MCP.
        try:
            if install_deepseek:
                wire_deepseek(root, verbose=verbose)
            install_skills(
                root,
                claude=install_claude,
                codex=install_codex,
                opencode=install_opencode,
                deepseek=install_deepseek,
                antigravity=install_antigravity,
            ).report(verbose=verbose, root=root)
            if verbose:
                shared = [
                    name
                    for name, enabled in (
                        ("Codex", install_codex),
                        ("Antigravity", install_antigravity),
                        ("DeepSeek", install_deepseek),
                    )
                    if enabled
                ]
                if len(shared) >= 2 and (install_codex or install_antigravity):
                    joined = (
                        " and ".join(shared)
                        if len(shared) == 2
                        else f"{', '.join(shared[:-1])}, and {shared[-1]}"
                    )
                    print(f"[skills] {joined} share .agents/skills")
        except ValueError as exc:
            raise SystemExit(f"error: {exc}") from exc

        # Step 5: initial index.
        if verbose:
            print("[index] walking project (respecting .gitignore)…")
        rels = list(iter_files(root))
        if verbose:
            print(f"[index] {len(rels)} candidate files; parsing…")
        embedder = None
        if embed:
            from ken.embedder import get_embedder

            if verbose:
                print("[index] embedding enabled; warming file + symbol embeddings…")
            embedder = get_embedder()

        def progress(rel: str, status: str) -> None:
            if not verbose:
                return
            # Compact one-line-per-file format. `indexed:noparse` files are
            # the silent majority on a real project (assets, configs, docs)
            # so we suppress them unless --very-verbose later.
            if status == "indexed":
                print(f"  + {rel}")
            elif status.startswith("skipped:"):
                print(f"  ! {rel}  ({status[len('skipped:') :]})")

        if embedder is not None and embed_limit is not None and embed_limit < len(rels):
            embed_rels = _prioritize_embed_rels(rels)[:embed_limit]
            embed_set = set(embed_rels)
            rest = [rel for rel in rels if rel not in embed_set]
            if verbose:
                print(
                    f"[index] embedding limited to {len(embed_rels)} prioritized files; "
                    f"{len(rest)} files indexed structurally"
                )
            stats = index_files(
                conn, root, embed_rels, on_progress=progress, embedder=embedder
            )
            rest_stats = index_files(
                conn, root, rest, on_progress=progress, embedder=None
            )
            stats.visited += rest_stats.visited
            stats.parsed += rest_stats.parsed
            stats.unchanged += rest_stats.unchanged
            stats.skipped_no_lang += rest_stats.skipped_no_lang
            stats.skipped_too_large += rest_stats.skipped_too_large
            stats.skipped_io_error += rest_stats.skipped_io_error
            stats.symbols += rest_stats.symbols
            stats.imports += rest_stats.imports
            stats.elapsed_s += rest_stats.elapsed_s
        else:
            stats = index_files(
                conn, root, rels, on_progress=progress, embedder=embedder
            )
        # An index built before the vector store still has its vectors inline.
        # Reads fall back to that, so nothing is broken — just slow — which is
        # exactly why the conversion belongs here rather than behind a flag the
        # user has to discover.
        _migrate_vectors_if_needed(conn, root, verbose=verbose)
        if verbose:
            print()
            print(
                f"[index] done in {stats.elapsed_s:.1f}s — "
                f"parsed={stats.parsed}, unchanged={stats.unchanged}, "
                f"no-parser={stats.skipped_no_lang}, too-large={stats.skipped_too_large}, "
                f"io-errors={stats.skipped_io_error}, "
                f"symbols={stats.symbols}, imports={stats.imports}"
            )
        if embed and prepare_retrieval:
            _prepare_retrieval(conn, root, verbose=verbose)
    finally:
        conn.close()

    if not no_wire:
        from ken.project_instructions import configure_instructions
        configure_instructions(root, choice=agents_md, claude=install_claude, verbose=verbose)

    if verbose:
        print()
        print(f"✓ ken installed in {root}")
        if install_claude:
            print(f"  next: cd {root} && claude")
        if install_codex:
            print(f"        (Codex users: open {root} with `codex` and approve")
            print(f'         project trust, OR add `[projects."{root}"]`')
            print(f'         `trust_level = "trusted"` to ~/.codex/config.toml)')
        if install_opencode:
            print(f"  next: cd {root} && opencode")
        if install_antigravity:
            print(f"  next: open {root} in Antigravity (or `cd {root} && agy`)")

    # Even --quiet must surface the explicit overlay required by this host.
    if install_deepseek:
        print(f"[deepseek] next: {launch_command(root)}")

    return InstallResult(
        project_root=root,
        project_id=meta["project_id"],
        db_path=db_p,
        files_indexed=stats.parsed,
        symbols=stats.symbols,
        elapsed_s=stats.elapsed_s,
    )


def _detect_agent_wiring(
    root: Path,
    *,
    force_claude: bool,
    force_codex: bool,
    force_opencode: bool = False,
    force_deepseek: bool = False,
    force_antigravity: bool = False,
) -> tuple[bool, bool, bool, bool, bool]:
    """Return selected Claude, Codex, OpenCode, DeepSeek, and Antigravity integrations.

    Fresh projects keep the original Claude-first default. Once a
    project has agent-local config, re-installs follow those signals so
    `ken reinstall .` does not create config for an agent the project
    does not use.
    """
    if (
        force_claude
        or force_codex
        or force_opencode
        or force_deepseek
        or force_antigravity
    ):
        return (
            force_claude,
            force_codex,
            force_opencode,
            force_deepseek,
            force_antigravity,
        )
    uses_claude = _project_uses_claude(root)
    uses_codex = _project_uses_codex(root)
    uses_opencode = _project_uses_opencode(root)
    uses_deepseek = (root / ".dsh").is_dir()
    uses_antigravity = _project_uses_antigravity(root)
    if (
        not uses_claude
        and not uses_codex
        and not uses_opencode
        and not uses_deepseek
        and not uses_antigravity
    ):
        uses_claude = True
    return (
        uses_claude,
        uses_codex,
        uses_opencode,
        uses_deepseek,
        uses_antigravity,
    )


def _project_uses_antigravity(root: Path) -> bool:
    return project_uses_antigravity(root)


def _project_uses_claude(root: Path) -> bool:
    return (root / ".claude").exists() or (root / MCP_SETTINGS).is_file()


def _project_uses_codex(root: Path) -> bool:
    return (root / ".codex").exists()


def _project_uses_opencode(root: Path) -> bool:
    """True when the project has any OpenCode marker on disk.

    Either an ``opencode.json`` / ``opencode.jsonc`` at the root, or a
    populated ``.opencode/`` directory (plugins, agents, commands, …).
    Any of these means the user has installed OpenCode against this
    project and we should register the ken MCP server.
    """
    for name in OPENCODE_CONFIG_FILES:
        if (root / name).is_file():
            return True
    opencode_dir = root / ".opencode"
    return opencode_dir.is_dir() and any(opencode_dir.iterdir())


def _prepare_retrieval(conn, root: Path, *, verbose: bool) -> dict[str, str | int]:
    """Prepare the local semantic search profile after eager embedding."""
    import inspect

    from ken.retrieval.best_search import prepare_best

    def progress(message: str) -> None:
        print(f"[retrieval] {message}", flush=True)

    if verbose:
        print("[retrieval] preparing local semantic search profile…", flush=True)
    kwargs: dict[str, object] = {"progress": progress if verbose else None}
    if "background_contextual" in inspect.signature(prepare_best).parameters:
        kwargs["background_contextual"] = True
    try:
        result = prepare_best(conn, root, **kwargs)
    except (ValueError, OSError, ImportError, RuntimeError) as exc:
        raise SystemExit(f"error: retrieval preparation failed: {exc}") from None
    if verbose and result.get("indexed_files"):
        print(
            f"[retrieval] prepared best search: "
            f"{result['indexed_files']} files, {result['owners']} owners"
        )
    return result


def _migrate_vectors_if_needed(conn, root: Path, *, verbose: bool) -> None:
    """Move any leftover inline vectors into the mapped store.

    Best-effort by design: a failure here costs speed, never correctness, since
    every read path still falls back to the `embedding` column for rows that
    have no slot. Refusing to install because a sidecar could not be written
    would be the wrong trade.
    """
    from ken.vectors import SPACES, migrate_inline_vectors

    pending = 0
    for table in SPACES.values():
        try:
            pending += conn.execute(
                f"SELECT COUNT(*) FROM {table} "
                f"WHERE embedding IS NOT NULL AND vec_slot IS NULL"
            ).fetchone()[0]
        except Exception:
            return
    if pending == 0:
        return
    if verbose:
        print(f"[vectors] moving {pending:,} inline vectors into .ken/vectors/…")
    try:
        from ken.embedder import active_model, get_embedder

        moved = migrate_inline_vectors(
            conn, root, dim=int(get_embedder().dim), model=active_model()
        )
        total = sum(moved.values())
        if verbose:
            print(f"[vectors] moved {total:,}; reclaiming freed pages…")
        if total:
            from ken.vectors import reclaim_database

            before, after = reclaim_database(conn)
            if verbose and before:
                print(
                    f"[vectors] ken.db {before / 1e6:,.1f} MB -> {after / 1e6:,.1f} MB"
                )
    except Exception as exc:  # pragma: no cover - degrades to the inline path
        if verbose:
            print(f"[vectors] skipped ({exc}); embeddings stay inline")


def _ensure_gitignore(root: Path, *, verbose: bool) -> None:
    gi = root / ".gitignore"
    line = ".ken/"
    if not gi.is_file():
        if verbose:
            print(
                f"[gitignore] no .gitignore at project root — skipping (you may want to add `{line}`)"
            )
        return
    existing = gi.read_text(encoding="utf-8", errors="replace").splitlines()
    if any(s.strip() == line.rstrip("/") or s.strip() == line for s in existing):
        if verbose:
            print(f"[gitignore] `{line}` already present — leaving alone")
        return
    sep = "" if (existing and existing[-1].strip() == "") else "\n"
    appended = f"{sep}\n# ken — local index, daemon socket, logs\n{line}\n"
    with gi.open("a", encoding="utf-8") as fh:
        fh.write(appended)
    if verbose:
        print(f"[gitignore] appended `{line}` to .gitignore")


def _prioritize_embed_rels(rels: list[Path]) -> list[Path]:
    """Order files for bounded eager embedding.

    The goal is not perfect semantic selection; it is a cheap cold-start
    heuristic that spends the limited embedding budget on source files an
    agent is most likely to edit or inspect first.
    """
    return sorted(rels, key=_embed_priority_key)


def _embed_priority_key(rel: Path) -> tuple[int, int, int, str]:
    parts = {part.lower() for part in rel.parts}
    suffix = rel.suffix.lower()
    is_code = suffix in EMBED_PRIORITY_SUFFIXES
    low_priority = bool(parts & LOW_PRIORITY_PARTS)
    # Shorter source paths tend to be core modules; generated/vendor/docs
    # trees often sit deeper and are less useful for first-turn retrieval.
    return (
        0 if is_code else 1,
        1 if low_priority else 0,
        len(rel.parts),
        rel.as_posix(),
    )


def _wire_claude_hooks(root: Path, *, verbose: bool) -> None:
    settings_p = root / CLAUDE_SETTINGS
    existing: dict | None = None
    if settings_p.is_file():
        try:
            existing = json.loads(settings_p.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            print(
                f"[hooks] {settings_p} is not valid JSON ({exc}); aborting",
                file=sys.stderr,
            )
            raise SystemExit(2)
    merged, touched = merge_settings(existing)
    write_settings(settings_p, merged)
    if verbose:
        if touched:
            print(f"[hooks] wired {', '.join(touched)} into {CLAUDE_SETTINGS}")
        else:
            print(f"[hooks] {CLAUDE_SETTINGS} already had ken hooks — left alone")


def _wire_codex(root: Path, *, verbose: bool, force: bool = False) -> None:
    """Wire Codex CLI hooks (`.codex/hooks.json`) + MCP (`.codex/config.toml`).

    Project-local Codex hooks only fire if the user has marked the
    project as trusted in their user-level config — we print an
    instruction at the end of install rather than auto-editing
    ``~/.codex/config.toml``.
    """
    from ken.codex_hooks_template import (
        append_ken_mcp_block,
        has_ken_mcp_block,
        merge_codex_hooks,
        write_codex_hooks,
    )

    codex_dir = root / ".codex"
    _ensure_codex_dir(codex_dir, verbose=verbose, force=force)

    hooks_p = root / CODEX_HOOKS_FILE
    existing: dict | None = None
    if hooks_p.is_file():
        try:
            existing = json.loads(hooks_p.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            if not force:
                print(
                    f"[codex] {hooks_p} is not valid JSON ({exc}); aborting",
                    file=sys.stderr,
                )
                raise SystemExit(2)
            if verbose:
                print(f"[codex] replacing invalid {CODEX_HOOKS_FILE} ({exc})")
            existing = None
    merged, touched = merge_codex_hooks(existing)
    write_codex_hooks(hooks_p, merged)
    if verbose:
        if touched:
            print(f"[codex] wired {', '.join(touched)} into {CODEX_HOOKS_FILE}")
        else:
            print(f"[codex] {CODEX_HOOKS_FILE} already had ken hooks — left alone")

    config_p = root / CODEX_CONFIG_FILE
    config_p.parent.mkdir(parents=True, exist_ok=True)
    cur_text = config_p.read_text(encoding="utf-8") if config_p.is_file() else ""
    if has_ken_mcp_block(cur_text):
        if verbose:
            print(
                f"[codex] {CODEX_CONFIG_FILE} already registers ken MCP — leaving alone"
            )
    else:
        config_p.write_text(append_ken_mcp_block(cur_text), encoding="utf-8")
        if verbose:
            print(f"[codex] registered `ken` MCP server in {CODEX_CONFIG_FILE}")


def _ensure_codex_dir(codex_dir: Path, *, verbose: bool, force: bool) -> None:
    if codex_dir.exists() and not codex_dir.is_dir():
        raise SystemExit(f"error: {codex_dir} exists and is not a directory")
    codex_dir.mkdir(parents=True, exist_ok=True)
    if not force:
        return
    mode = codex_dir.stat().st_mode
    if mode & stat.S_IWUSR:
        return
    codex_dir.chmod(mode | stat.S_IWUSR)
    if verbose:
        print("[codex] enabled owner write permission on .codex/")


def _wire_mcp(root: Path, *, verbose: bool) -> None:
    """Add ken's MCP server to the project's `.mcp.json`. Preserves any
    existing `mcpServers` entries — we only touch the `ken` key.
    """
    mcp_p = root / MCP_SETTINGS
    existing: dict = {}
    if mcp_p.is_file():
        try:
            existing = json.loads(mcp_p.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            print(f"[mcp] {mcp_p} is not valid JSON ({exc}); aborting", file=sys.stderr)
            raise SystemExit(2)
    servers = existing.setdefault("mcpServers", {})
    desired = {"command": "ken", "args": ["mcp"]}
    if servers.get("ken") == desired:
        if verbose:
            print(f"[mcp] {MCP_SETTINGS} already registers ken — leaving alone")
        return
    servers["ken"] = desired
    mcp_p.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
    if verbose:
        print(f"[mcp] registered `ken` MCP server in {MCP_SETTINGS}")


def _wire_opencode(root: Path, *, verbose: bool) -> None:
    """Register ``ken`` as a local MCP server in the project's OpenCode config.

    OpenCode reads ``opencode.json`` / ``opencode.jsonc`` from the
    project root (JSONC is allowed). We merge only the ``mcp.ken`` block
    into the existing file so user-authored ``model``, ``provider``,
    custom commands, plugins, etc. stay intact.

    The hook lifecycle ken uses for Claude/Codex has no OpenCode
    equivalent — OpenCode's plugin system is JS/TS-based and would
    require node to run. The MCP path is the documented, fully supported
    way to expose structured tools to OpenCode.
    """
    from ken.opencode_template import (
        merge_opencode_config,
        read_opencode_jsonc,
        write_opencode_json,
    )

    config_p, ambiguous = _resolve_opencode_config_path(root)
    if ambiguous:
        # Two configs coexisting is the user's problem to resolve, not
        # ours to clobber. _resolve_opencode_config_path already printed
        # a warning to stderr — just stop here.
        return
    if config_p is None:
        # No existing opencode.json(c); create the canonical .json one.
        # The user is opting into OpenCode by running `--opencode`, so we
        # don't need to ask before laying down a starter config.
        config_p = root / OPENCODE_CONFIG_FILES[0]
        merged, touched = merge_opencode_config(None)
        write_opencode_json(config_p, merged)
        if verbose:
            print(f"[opencode] registered `ken` MCP server in {config_p.name}")
        return

    existing = read_opencode_jsonc(config_p)
    if existing is None:
        # read_opencode_jsonc returns None only when the file vanished
        # between the existence check and the read — extremely rare, but
        # we fall back to the no-config path rather than crashing.
        merged, _ = merge_opencode_config(None)
        write_opencode_json(config_p, merged)
        if verbose:
            print(f"[opencode] registered `ken` MCP server in {config_p.name}")
        return

    merged, touched = merge_opencode_config(existing)
    if not touched:
        if verbose:
            print(f"[opencode] {config_p.name} already registers ken — leaving alone")
        return
    write_opencode_json(config_p, merged)
    if verbose:
        print(f"[opencode] registered `ken` MCP server in {config_p.name}")


def _resolve_opencode_config_path(root: Path) -> tuple[Path | None, bool]:
    """Pick the existing ``opencode.json``/``opencode.jsonc`` if any.

    Returns ``(config_path, ambiguous)``:

    * ``(path, False)`` — exactly one variant exists; merge into it.
    * ``(None, True)`` — both variants exist; don't clobber either,
      the caller should print the warning already printed here and
      leave the project untouched.
    * ``(None, False)`` — no config exists yet; the caller may create
      the canonical ``opencode.json``.
    """
    found = [root / name for name in OPENCODE_CONFIG_FILES if (root / name).is_file()]
    if len(found) == 1:
        return found[0], False
    if len(found) > 1:
        print(
            f"[opencode] both opencode.json and opencode.jsonc exist at {root}; "
            f"leaving them alone to avoid clobbering either",
            file=sys.stderr,
        )
        return None, True
    return None, False


def _ken_version() -> str:
    from ken import __version__

    return __version__
