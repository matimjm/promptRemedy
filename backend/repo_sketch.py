"""Deterministic, offline sketch of the active workspace.

The wait-session questionnaire is only useful when its questions are about
*this* repository, so every session starts by reading the workspace locally --
no network, no git subprocess, no third-party dependency. The result is a small,
capped, path-sorted :class:`RepoSketch` that is cheap enough to rebuild every
session (~200 ms on this repo) and stable enough to use as a cache key.

Everything here is stdlib and side-effect free apart from the two SQLite
helpers at the bottom. Paths are always workspace-relative POSIX strings: the
user's drive layout never leaves the machine, and the privacy firewall's
filesystem-path recognizer does not tokenize away the very names the questions
need to reference.

EGRESS INVARIANT. :class:`SketchFacet` evidence is the *only* part of a sketch
that is ever rendered into an LLM call (``prompts/qgen_facet.j2`` renders
``facet.evidence``, ``workspace``, ``file_count``, ``truncated`` and
``languages`` -- nothing else). An evidence line may therefore contain only:
workspace-relative file and directory names, counts, literal words written in
this module, and Markdown headings taken from README/CLAUDE.md. It must never
contain a line read from a configuration or source file: those contents are the
credential-bearing surface (a ``docker-compose.yml`` ``environment:`` block, a
``Makefile`` export, a ``requirements.txt`` index URL with a token), and the
privacy firewall recognizes credential *shapes*, not ordinary ``key = value``
lines. ``RepoSketch.config_files`` keeps file heads for local rules only; they
are read here and never put into a facet.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import logging
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

__all__ = [
    "MAX_SKETCH_CHARS",
    "RepoSketch",
    "SketchFacet",
    "FACET_ORDER",
    "latest_fingerprint",
    "load_cached_sketch",
    "sketch_tokens",
    "sketch_workspace",
    "store_sketch",
]

logger = logging.getLogger(__name__)

# Walk bounds -- a monorepo must not stall session ignition.
MAX_WALK_ENTRIES = 20_000
WALK_DEADLINE_S = 3.0
MAX_DIR_DEPTH = 6

# Sketch bounds -- the whole point is that a free model can read this.
MAX_TREE_ENTRIES = 400
MAX_READ_BYTES = 262_144
MAX_CONFIG_FILES = 8
MAX_CONFIG_CHARS = 1_200
MAX_DOC_CHARS = 4_000
MAX_SKETCH_CHARS = 24_000
MAX_FACET_LINES = 24
MAX_FACET_LINE_CHARS = 120

# Import-edge scan bounds. Source heads are read locally to derive observable
# "dir a/ imports dir b/" layering facts; only the boolean edge leaves this
# module, never a line from a file, so the egress invariant still holds.
MAX_IMPORT_SCAN_FILES = 200
MAX_IMPORT_HEAD_BYTES = 4_096
MAX_IMPORT_DIRS = 3

DEFAULT_IGNORE_DIRS: frozenset[str] = frozenset(
    {
        ".git", ".hg", ".svn", "__pycache__", "node_modules", ".venv", "venv",
        "env", ".tox", ".mypy_cache", ".pytest_cache", ".ruff_cache", "dist",
        "build", "out", "target", ".next", ".nuxt", ".idea", ".vscode",
        "site-packages", ".gradle", ".terraform", "coverage", "htmlcov",
        ".cache", "vendor", "obj", "Pods", "DerivedData", ".eggs",
    }
)

DEFAULT_IGNORE_SUFFIXES: frozenset[str] = frozenset(
    {
        ".pyc", ".pyo", ".so", ".dll", ".dylib", ".exe", ".bin", ".lock",
        ".png", ".jpg", ".jpeg", ".gif", ".ico", ".svg", ".pdf", ".zip",
        ".gz", ".tar", ".7z", ".mp4", ".mp3", ".woff", ".woff2", ".ttf",
        ".eot", ".class", ".jar", ".war", ".wasm", ".pdb", ".map",
        ".sqlite", ".db", ".egg-info",
    }
)

# Hidden directories are pruned except these -- CI config is real signal.
KEEP_HIDDEN_DIRS: frozenset[str] = frozenset({".github", ".claude"})

CONFIG_FILENAMES: tuple[str, ...] = (
    "pyproject.toml", "setup.cfg", "setup.py", "requirements.txt",
    "package.json", "tsconfig.json", "Cargo.toml", "go.mod", "pom.xml",
    "build.gradle", "Makefile", "justfile", "Dockerfile",
    "docker-compose.yml", "pytest.ini", "tox.ini", ".pre-commit-config.yaml",
    "CMakeLists.txt", "providers.toml", ".editorconfig",
)

ENTRYPOINT_NAMES: tuple[str, ...] = (
    "main.py", "app.py", "__main__.py", "manage.py", "cli.py", "index.js",
    "index.ts", "main.ts", "main.go", "main.rs", "Program.cs", "wsgi.py",
    "asgi.py", "conftest.py",
)

DOC_NAMES: tuple[str, ...] = (
    "README.md", "README.rst", "README.txt", "CLAUDE.md", "CONTRIBUTING.md",
    "ARCHITECTURE.md", "DESIGN.md",
)

SOURCE_SUFFIXES: frozenset[str] = frozenset(
    {
        ".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java", ".kt",
        ".cs", ".rb", ".php", ".c", ".h", ".cpp", ".hpp", ".swift", ".scala",
        ".qml", ".sql", ".sh", ".ps1", ".typ",
    }
)

RISK_PATH_RE = re.compile(
    r"(auth|payment|billing|crypto|secret|credential|migration|schema|policy|"
    r"gateway|privacy|vault|firewall)",
    re.IGNORECASE,
)

# Run/test declarations we look for inside configuration files. Only the label
# on the right ever reaches a facet -- never the matched line -- so the token
# that leaves the machine provably comes from this module, not from the user's
# file. See the egress invariant in the module docstring.
RUN_CONFIG_MARKERS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^\[project\.scripts\]"), "console scripts"),
    (re.compile(r"^\[tool\.poetry\.scripts\]"), "console scripts"),
    (re.compile(r"^\[tool\.pytest"), "pytest configuration"),
    (re.compile(r"^\[testenv"), "tox environments"),
    (re.compile(r"^testpaths"), "pytest testpaths"),
    (re.compile(r"^python_files"), "pytest file pattern"),
    (re.compile(r"^addopts"), "pytest default options"),
    (re.compile(r"^\"?scripts\"?\s*[:=]"), "npm scripts"),
)

# Source suffixes whose import statements we scan to derive layering edges.
_IMPORT_SUFFIXES: frozenset[str] = frozenset(
    {".py", ".js", ".ts", ".tsx", ".jsx"}
)
# Python `import x` / `from x import ...`; only the leading dotted path matters.
_PY_IMPORT_RE = re.compile(r"^[ \t]*(?:from|import)[ \t]+([.\w]+)", re.MULTILINE)
# JS/TS `from '…'`, `require('…')`, `import('…')` -- the quoted specifier only.
_JS_IMPORT_RE = re.compile(r"""(?:from|require\(|import\()\s*['"]([^'"]+)['"]""")

FACET_ORDER: tuple[str, ...] = (
    "entrypoints",
    "architecture",
    "conventions",
    "risk_domain",
)

_FACET_TITLES: dict[str, str] = {
    "entrypoints": "how this project is run and tested",
    "architecture": "how the code is laid out and what owns what",
    "conventions": "the conventions and configuration this project commits to",
    "risk_domain": "risky areas and domain vocabulary",
}

# Words too generic to prove a question is about this repository.
_TOKEN_STOPLIST: frozenset[str] = frozenset(
    {
        "src", "lib", "app", "test", "tests", "main", "index", "core",
        "utils", "util", "config", "data", "build", "docs", "doc", "common",
        "internal", "public", "assets", "static", "types", "helpers", "new",
        "old", "temp", "code", "file", "files", "project", "repo",
    }
)


def _cap(text: str, limit: int) -> str:
    """Hard-truncate ``text`` with a visible marker."""
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "\n…[truncated]"


def _clip_line(line: str) -> str:
    flat = " ".join(str(line).split())
    if len(flat) <= MAX_FACET_LINE_CHARS:
        return flat
    return flat[: MAX_FACET_LINE_CHARS - 1] + "…"


def _gitignore_matcher(lines: Iterable[str]) -> Callable[[str, bool], bool]:
    """Minimal ``.gitignore`` matcher over workspace-relative POSIX paths.

    Supports comments, blank lines, trailing-slash directory patterns,
    leading-slash anchored patterns, and fnmatch globs against both the full
    relative path and the basename. Negation (``!``) and mid-path ``**``
    semantics are deliberately unsupported -- such lines are skipped, so we
    under-ignore rather than mis-ignore, and the default deny-list still holds.
    """
    dir_patterns: list[str] = []
    any_patterns: list[str] = []
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("!"):
            continue
        if "**" in line:
            continue
        is_dir = line.endswith("/")
        pattern = line.rstrip("/").lstrip("/")
        if not pattern:
            continue
        (dir_patterns if is_dir else any_patterns).append(pattern)

    def matches(rel_posix: str, is_dir: bool) -> bool:
        base = rel_posix.rsplit("/", 1)[-1]
        pool = any_patterns + (dir_patterns if is_dir else [])
        for pattern in pool:
            if fnmatch.fnmatch(rel_posix, pattern) or fnmatch.fnmatch(base, pattern):
                return True
            if "/" not in pattern and f"/{pattern}/" in f"/{rel_posix}/":
                return True
        return False

    return matches


def _is_probably_text(path: Path) -> bool:
    """Reject binaries before any read (NUL byte or undecodable head)."""
    try:
        with path.open("rb") as fh:
            head = fh.read(8192)
    except OSError:
        return False
    if b"\x00" in head:
        return False
    try:
        head.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _read_head(path: Path, limit: int) -> str:
    try:
        if path.stat().st_size > MAX_READ_BYTES:
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                return _cap(fh.read(limit + 1), limit)
        text = path.read_text(encoding="utf-8", errors="replace")
    except (OSError, UnicodeDecodeError):
        return ""
    return _cap(text, limit)


def _imported_segments(text: str, *, is_python: bool) -> set[str]:
    """Lowercased top-level module segments referenced by import statements.

    Only the derived edge (dir -> dir, present/absent) built from this ever
    leaves the machine; the raw import line does not, so this stays inside the
    egress invariant.
    """
    segments: set[str] = set()
    if is_python:
        for match in _PY_IMPORT_RE.finditer(text):
            module = match.group(1).lstrip(".")
            if module:
                segments.add(module.split(".", 1)[0].lower())
    else:
        for match in _JS_IMPORT_RE.finditer(text):
            for part in re.split(r"[\\/]+", match.group(1)):
                part = part.strip("@. ").lower()
                if part:
                    segments.add(part)
    return segments


def _import_edges(
    root: Path,
    files: Sequence[tuple[str, int]],
    source_dirs: Sequence[str],
) -> list[tuple[str, str, bool]]:
    """Observable ``dir -> dir`` import edges among the top source directories.

    Each source head is read locally to decide the edge; only the boolean edge
    is returned, never a line from the file. ``present`` means at least one
    module under ``a/`` imports the package or path ``b``.
    """
    dirs = list(dict.fromkeys(source_dirs))[:MAX_IMPORT_DIRS]
    if len(dirs) < 2:
        return []
    dir_set = {name.lower() for name in dirs}
    imported: dict[str, set[str]] = {name: set() for name in dirs}
    scanned = 0
    for rel, _size in files:
        if scanned >= MAX_IMPORT_SCAN_FILES:
            break
        if "/" not in rel:
            continue
        top = rel.split("/", 1)[0]
        if top not in imported:
            continue
        if Path(rel).suffix.lower() not in _IMPORT_SUFFIXES:
            continue
        head = _read_head(root / rel, MAX_IMPORT_HEAD_BYTES)
        if not head:
            continue
        scanned += 1
        imported[top] |= _imported_segments(head, is_python=rel.endswith(".py")) & dir_set
    edges: list[tuple[str, str, bool]] = []
    for a in dirs:
        for b in dirs:
            if a != b:
                edges.append((a, b, b.lower() in imported[a]))
    return edges


@dataclass(frozen=True)
class SketchFacet:
    """One small, scoped slice of the sketch -- exactly one LLM call's worth."""

    name: str
    title: str
    evidence: tuple[str, ...]


@dataclass(frozen=True)
class RepoSketch:
    """Deterministic, capped description of one workspace."""

    workspace: str
    fingerprint: str
    file_count: int
    truncated: bool
    languages: tuple[tuple[str, int], ...]
    top_dirs: tuple[tuple[str, int], ...]
    tree: tuple[str, ...]
    config_files: tuple[tuple[str, str], ...]
    entrypoints: tuple[str, ...]
    doc_excerpt: str
    facets: tuple[SketchFacet, ...]

    def facet(self, name: str) -> SketchFacet | None:
        for f in self.facets:
            if f.name == name:
                return f
        return None

    def is_empty(self) -> bool:
        return self.file_count < 3

    def to_json(self) -> str:
        payload: dict[str, Any] = {
            "workspace": self.workspace,
            "fingerprint": self.fingerprint,
            "file_count": self.file_count,
            "truncated": self.truncated,
            "languages": [list(x) for x in self.languages],
            "top_dirs": [list(x) for x in self.top_dirs],
            "tree": list(self.tree),
            "config_files": [list(x) for x in self.config_files],
            "entrypoints": list(self.entrypoints),
            "doc_excerpt": self.doc_excerpt,
            "facets": [
                {"name": f.name, "title": f.title, "evidence": list(f.evidence)}
                for f in self.facets
            ],
        }
        return json.dumps(payload, sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_json(cls, raw: str) -> "RepoSketch":
        data = json.loads(raw)
        return cls(
            workspace=str(data["workspace"]),
            fingerprint=str(data["fingerprint"]),
            file_count=int(data["file_count"]),
            truncated=bool(data["truncated"]),
            languages=tuple((str(a), int(b)) for a, b in data["languages"]),
            top_dirs=tuple((str(a), int(b)) for a, b in data["top_dirs"]),
            tree=tuple(str(x) for x in data["tree"]),
            config_files=tuple((str(a), str(b)) for a, b in data["config_files"]),
            entrypoints=tuple(str(x) for x in data["entrypoints"]),
            doc_excerpt=str(data["doc_excerpt"]),
            facets=tuple(
                SketchFacet(
                    name=str(f["name"]),
                    title=str(f["title"]),
                    evidence=tuple(str(x) for x in f["evidence"]),
                )
                for f in data["facets"]
            ),
        )


def sketch_tokens(sketch: RepoSketch) -> frozenset[str]:
    """Lowercased identifiers harvested from the sketch.

    A generated question must contain at least one of these, which is what
    makes "same app in two repos -> different questions" enforceable rather
    than aspirational.
    """
    tokens: set[str] = set()

    def add(raw: str) -> None:
        for part in re.split(r"[^A-Za-z0-9_.-]+", str(raw)):
            part = part.strip("._-").lower()
            if len(part) >= 3 and part not in _TOKEN_STOPLIST:
                tokens.add(part)
            stem = part.split(".", 1)[0]
            if len(stem) >= 3 and stem not in _TOKEN_STOPLIST:
                tokens.add(stem)

    add(sketch.workspace)
    for rel in sketch.tree:
        for segment in rel.split("/"):
            add(segment)
    for name, _ in sketch.top_dirs:
        add(name)
    for rel, _ in sketch.config_files:
        add(rel)
    for rel in sketch.entrypoints:
        add(rel)
    for ext, _ in sketch.languages:
        add(ext)
    return frozenset(tokens)


def _collect_files(
    root: Path, *, deadline_s: float
) -> tuple[list[tuple[str, int]], bool]:
    """Walk ``root`` returning sorted ``(relpath, size)`` and a truncated flag."""
    gitignore = root / ".gitignore"
    matcher: Callable[[str, bool], bool]
    if gitignore.is_file():
        try:
            matcher = _gitignore_matcher(
                gitignore.read_text(encoding="utf-8", errors="replace").splitlines()
            )
        except OSError:
            matcher = lambda _p, _d: False  # noqa: E731
    else:
        matcher = lambda _p, _d: False  # noqa: E731

    accepted: list[tuple[str, int]] = []
    seen = 0
    truncated = False
    started = time.monotonic()

    def _on_error(exc: OSError) -> None:
        logger.debug("repo_sketch walk error: %s", exc)

    for dirpath, dirnames, filenames in os.walk(
        root, onerror=_on_error, followlinks=False
    ):
        here = Path(dirpath)
        try:
            rel_dir = here.relative_to(root).as_posix()
        except ValueError:
            continue
        depth = 0 if rel_dir in ("", ".") else rel_dir.count("/") + 1

        keep: list[str] = []
        for name in sorted(dirnames):
            if name in DEFAULT_IGNORE_DIRS:
                continue
            if name.startswith(".") and name not in KEEP_HIDDEN_DIRS:
                continue
            if name.endswith(".egg-info"):
                continue
            child_rel = name if depth == 0 else f"{rel_dir}/{name}"
            if matcher(child_rel, True):
                continue
            if depth >= MAX_DIR_DEPTH:
                continue
            keep.append(name)
        dirnames[:] = keep

        for name in sorted(filenames):
            seen += 1
            if seen > MAX_WALK_ENTRIES:
                truncated = True
                break
            suffix = Path(name).suffix.lower()
            if suffix in DEFAULT_IGNORE_SUFFIXES:
                continue
            if name.startswith(".") and name not in CONFIG_FILENAMES:
                continue
            rel = name if depth == 0 else f"{rel_dir}/{name}"
            if matcher(rel, False):
                continue
            try:
                size = (here / name).stat().st_size
            except OSError:
                continue
            accepted.append((rel, size))

        if seen > MAX_WALK_ENTRIES:
            truncated = True
            break
        if time.monotonic() - started > deadline_s:
            truncated = True
            logger.info("repo_sketch walk hit %.1fs deadline", deadline_s)
            break

    accepted.sort()
    return accepted, truncated


def _build_facets(
    *,
    root: Path,
    tree: Sequence[str],
    files: Sequence[tuple[str, int]],
    languages: Sequence[tuple[str, int]],
    top_dirs: Sequence[tuple[str, int]],
    config_files: Sequence[tuple[str, str]],
    entrypoints: Sequence[str],
    doc_excerpt: str,
) -> tuple[SketchFacet, ...]:
    by_size = sorted(
        ((rel, size) for rel, size in files if Path(rel).suffix.lower() in SOURCE_SUFFIXES),
        key=lambda item: (-item[1], item[0]),
    )

    # -- entrypoints: how it starts, how it is tested -------------------------
    ep_lines: list[str] = []
    for rel in entrypoints:
        ep_lines.append(f"entrypoint: {rel}")
    test_dirs = sorted({rel.split("/", 1)[0] for rel, _ in files if rel.startswith(("test", "tests"))})
    for name in test_dirs[:3]:
        ep_lines.append(f"test directory: {name}/")
    # Config heads are scanned here but never quoted: the emitted text is the
    # marker's own label from RUN_CONFIG_MARKERS, so nothing read from the
    # file can ride out with the facet.
    for rel, head in config_files:
        seen_markers: set[str] = set()
        for line in head.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            for pattern, label in RUN_CONFIG_MARKERS:
                if label not in seen_markers and pattern.match(stripped):
                    seen_markers.add(label)
                    ep_lines.append(f"{rel} declares {label}")
                    break
    if not ep_lines:
        ep_lines = [f"no entrypoint or test config detected among {len(files)} files"]

    # -- architecture: layout, weight, and observable layering ----------------
    arch_lines = [f"directory {name}/ holds {count} files" for name, count in top_dirs[:6]]
    edge_dirs = [name for name, count in top_dirs if name != "." and count > 0]
    for a, b, present in _import_edges(root, files, edge_dirs):
        arch_lines.append(
            f"import edge: {a}/ -> {b}/ ({'present' if present else 'absent'})"
        )
    for rel, size in by_size[:6]:
        arch_lines.append(f"largest module: {rel} ({size // 1024} KB)")
    packages = sorted(
        {rel.rsplit("/", 1)[0] for rel, _ in files if rel.endswith("__init__.py") and "/" in rel}
    )
    for pkg in packages[:3]:
        arch_lines.append(f"python package: {pkg}/")

    # -- conventions: which configuration exists, never what it says ----------
    # File contents are the credential-bearing surface and this facet is
    # rendered verbatim into an LLM call. Names are enough: they are already
    # sketch_tokens(), so grounding survives, and derive_fallback_questions
    # reads sketch.config_files (names) rather than this facet, so the offline
    # lane is unaffected. Cost: the model can no longer ask about a specific
    # declared key, only about which config file is authoritative.
    conv_lines: list[str] = []
    for rel, _head in config_files:
        conv_lines.append(f"config file: {rel}")
    marker_files = sorted(
        rel
        for rel, _ in files
        if rel
        in (
            ".pre-commit-config.yaml",
            ".editorconfig",
            "Makefile",
            "justfile",
            "Dockerfile",
        )
        or rel.startswith(".github/workflows/")
    )
    for rel in marker_files[:5]:
        conv_lines.append(f"present: {rel}")
    if not conv_lines:
        conv_lines = ["no configuration files detected"]

    # -- risk and domain ------------------------------------------------------
    risk_lines: list[str] = []
    headings = [
        ln.strip()
        for ln in doc_excerpt.splitlines()
        if re.match(r"^#{1,3}\s+\S", ln.strip())
    ]
    for heading in headings[:8]:
        risk_lines.append(f"doc heading: {heading.lstrip('# ').strip()}")
    risky = sorted({rel for rel, _ in files if RISK_PATH_RE.search(rel)})
    for rel in risky[:10]:
        risk_lines.append(f"sensitive path: {rel}")
    if not risk_lines:
        risk_lines = ["no documentation headings or sensitive paths detected"]

    raw = {
        "entrypoints": ep_lines,
        "architecture": arch_lines,
        "conventions": conv_lines,
        "risk_domain": risk_lines,
    }
    facets: list[SketchFacet] = []
    for name in FACET_ORDER:
        lines = [_clip_line(x) for x in raw[name]][:MAX_FACET_LINES]
        facets.append(
            SketchFacet(name=name, title=_FACET_TITLES[name], evidence=tuple(lines))
        )
    return tuple(facets)


def sketch_workspace(
    workspace: str | Path,
    *,
    deadline_s: float = WALK_DEADLINE_S,
) -> RepoSketch:
    """Build a deterministic :class:`RepoSketch` for ``workspace``.

    Two calls over an unchanged tree return byte-identical ``to_json()``:
    every collection is sorted before it is frozen, and the fingerprint is
    taken over ``(relpath, size)`` pairs so a bare ``touch`` does not
    invalidate the cache.
    """
    root = Path(workspace).resolve()
    if not root.is_dir():
        raise ValueError(f"workspace is not a directory: {root}")

    files, truncated = _collect_files(root, deadline_s=deadline_s)

    manifest = "\n".join(f"{rel}\t{size}" for rel, size in files)
    fingerprint = hashlib.sha256(manifest.encode("utf-8")).hexdigest()

    lang_counts: dict[str, int] = {}
    dir_counts: dict[str, int] = {}
    for rel, _ in files:
        suffix = Path(rel).suffix.lower()
        if suffix:
            lang_counts[suffix] = lang_counts.get(suffix, 0) + 1
        top = rel.split("/", 1)[0] if "/" in rel else "."
        dir_counts[top] = dir_counts.get(top, 0) + 1

    languages = tuple(
        sorted(lang_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    )[:12]
    top_dirs = tuple(
        sorted(dir_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    )[:12]
    tree = tuple(rel for rel, _ in files[:MAX_TREE_ENTRIES])

    config_files: list[tuple[str, str]] = []
    for rel, _ in files:
        name = rel.rsplit("/", 1)[-1]
        if name not in CONFIG_FILENAMES:
            continue
        path = root / rel
        if not _is_probably_text(path):
            continue
        head = _read_head(path, MAX_CONFIG_CHARS)
        if head:
            config_files.append((rel, head))
        if len(config_files) >= MAX_CONFIG_FILES:
            break

    entrypoints = tuple(
        rel for rel, _ in files if rel.rsplit("/", 1)[-1] in ENTRYPOINT_NAMES
    )[:10]

    doc_excerpt = ""
    for name in DOC_NAMES:
        candidate = root / name
        if candidate.is_file() and _is_probably_text(candidate):
            doc_excerpt = _read_head(candidate, MAX_DOC_CHARS)
            if doc_excerpt:
                break

    facets = _build_facets(
        root=root,
        tree=tree,
        files=files,
        languages=languages,
        top_dirs=top_dirs,
        config_files=tuple(config_files),
        entrypoints=entrypoints,
        doc_excerpt=doc_excerpt,
    )

    sketch = RepoSketch(
        workspace=root.name or "workspace",
        fingerprint=fingerprint,
        file_count=len(files),
        truncated=truncated,
        languages=languages,
        top_dirs=top_dirs,
        tree=tree,
        config_files=tuple(config_files),
        entrypoints=entrypoints,
        doc_excerpt=doc_excerpt,
        facets=facets,
    )
    logger.info(
        "Sketched workspace=%s files=%d truncated=%s fingerprint=%s…",
        sketch.workspace,
        sketch.file_count,
        sketch.truncated,
        fingerprint[:12],
    )
    return sketch


def store_sketch(
    conn: sqlite3.Connection, project_id: str, sketch: RepoSketch
) -> None:
    """Persist a sketch keyed by fingerprint (repeat sketches are no-ops)."""
    conn.execute(
        """
        INSERT OR IGNORE INTO repo_sketches (
            fingerprint, project_id, sketch_json, file_count, truncated
        ) VALUES (?, ?, ?, ?, ?)
        """,
        (
            sketch.fingerprint,
            project_id,
            _cap(sketch.to_json(), MAX_SKETCH_CHARS * 4),
            sketch.file_count,
            1 if sketch.truncated else 0,
        ),
    )


def load_cached_sketch(
    conn: sqlite3.Connection, fingerprint: str
) -> RepoSketch | None:
    row = conn.execute(
        "SELECT sketch_json FROM repo_sketches WHERE fingerprint = ?",
        (fingerprint,),
    ).fetchone()
    if row is None:
        return None
    try:
        return RepoSketch.from_json(str(row["sketch_json"]))
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        logger.warning("Discarding unreadable cached sketch %s", fingerprint[:12])
        return None


def latest_fingerprint(conn: sqlite3.Connection, project_id: str) -> str | None:
    """Fingerprint of the most recent sketch stored for ``project_id``."""
    row = conn.execute(
        """
        SELECT fingerprint FROM repo_sketches
        WHERE project_id = ?
        ORDER BY created_at DESC, rowid DESC
        LIMIT 1
        """,
        (project_id,),
    ).fetchone()
    return str(row["fingerprint"]) if row is not None else None
