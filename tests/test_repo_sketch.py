"""Deterministic workspace sketching: stability, ignore rules, caps."""

from __future__ import annotations

from pathlib import Path

import pytest

from backend.repo_sketch import (
    FACET_ORDER,
    RepoSketch,
    latest_fingerprint,
    load_cached_sketch,
    sketch_tokens,
    sketch_workspace,
    store_sketch,
)
from backend.session_store import ensure_project


def _write(root: Path, rel: str, text: str = "x\n") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "acme-billing"
    _write(root, "main.py", "print('hi')\n")
    _write(root, "pyproject.toml", '[project]\nname = "acme-billing"\n')
    _write(root, "README.md", "# Acme Billing\n\n## Invoices\n\n## Ledger\n")
    _write(root, "billing/__init__.py")
    _write(root, "billing/invoice.py", "def total():\n    return 0\n")
    _write(root, "billing/payment.py", "def charge():\n    return 0\n")
    _write(root, "web/app.js", "console.log(1)\n")
    _write(root, "tests/test_invoice.py", "def test_x():\n    pass\n")
    return root


def test_sketch_is_deterministic(workspace: Path) -> None:
    first = sketch_workspace(workspace)
    second = sketch_workspace(workspace)
    assert first.to_json() == second.to_json()
    assert first.fingerprint == second.fingerprint


def test_sketch_round_trips_through_json(workspace: Path) -> None:
    sketch = sketch_workspace(workspace)
    assert RepoSketch.from_json(sketch.to_json()).to_json() == sketch.to_json()


def test_different_workspaces_differ(workspace: Path, tmp_path: Path) -> None:
    """The acceptance criterion: same app, two repos, different analysis."""
    other = tmp_path / "widget-store"
    _write(other, "manage.py", "import django\n")
    _write(other, "shop/models.py", "class Order:\n    pass\n")

    a = sketch_workspace(workspace)
    b = sketch_workspace(other)
    assert a.fingerprint != b.fingerprint
    assert a.workspace != b.workspace
    assert set(a.tree) != set(b.tree)
    # And the harvested vocabulary is what makes generated questions diverge.
    assert "billing" in sketch_tokens(a)
    assert "billing" not in sketch_tokens(b)
    assert "shop" in sketch_tokens(b)


def test_ignored_directories_are_never_walked(workspace: Path) -> None:
    _write(workspace, "node_modules/left-pad/index.js", "module.exports=1\n")
    _write(workspace, ".venv/lib/site.py", "x = 1\n")
    _write(workspace, "__pycache__/main.cpython-314.pyc", "junk\n")
    _write(workspace, "dist/bundle.js", "x\n")
    sketch = sketch_workspace(workspace)
    joined = " ".join(sketch.tree)
    assert "node_modules" not in joined
    assert ".venv" not in joined
    assert "__pycache__" not in joined
    assert "dist/" not in joined


def test_binary_and_asset_files_are_not_read(workspace: Path) -> None:
    (workspace / "logo.png").write_bytes(b"\x89PNG\x00\x00binary")
    (workspace / "data.sqlite").write_bytes(b"SQLite format 3\x00")
    sketch = sketch_workspace(workspace)
    assert not any(rel.endswith(".png") for rel in sketch.tree)
    assert not any(rel.endswith(".sqlite") for rel in sketch.tree)


def test_gitignore_patterns_are_honoured(workspace: Path) -> None:
    _write(workspace, ".gitignore", "secrets/\n*.log\n")
    _write(workspace, "secrets/keys.txt", "sk-abc\n")
    _write(workspace, "debug.log", "noise\n")
    sketch = sketch_workspace(workspace)
    joined = " ".join(sketch.tree)
    assert "secrets/" not in joined
    assert "debug.log" not in joined


def test_gitignore_negation_is_skipped_not_misapplied(workspace: Path) -> None:
    """Unsupported syntax must under-ignore rather than ignore the wrong thing."""
    _write(workspace, ".gitignore", "!important\nbuild/**/tmp\n")
    sketch = sketch_workspace(workspace)
    assert "main.py" in sketch.tree


def test_facets_are_populated_and_capped(workspace: Path) -> None:
    sketch = sketch_workspace(workspace)
    assert tuple(f.name for f in sketch.facets) == FACET_ORDER
    for facet in sketch.facets:
        assert facet.evidence, facet.name
        assert len(facet.evidence) <= 24
        assert all(len(line) <= 120 for line in facet.evidence)


def test_sketch_collects_the_real_signals(workspace: Path) -> None:
    sketch = sketch_workspace(workspace)
    assert sketch.workspace == "acme-billing"
    assert "main.py" in sketch.entrypoints
    assert "pyproject.toml" in {rel for rel, _ in sketch.config_files}
    assert dict(sketch.languages)[".py"] >= 4
    assert "Acme Billing" in sketch.doc_excerpt


def test_fingerprint_tracks_content_not_mtime(workspace: Path) -> None:
    before = sketch_workspace(workspace).fingerprint
    (workspace / "main.py").touch()
    assert sketch_workspace(workspace).fingerprint == before
    _write(workspace, "billing/refund.py", "def refund():\n    return 1\n")
    assert sketch_workspace(workspace).fingerprint != before


def test_empty_workspace_is_flagged_not_fatal(tmp_path: Path) -> None:
    empty = tmp_path / "blank"
    empty.mkdir()
    sketch = sketch_workspace(empty)
    assert sketch.file_count == 0
    assert sketch.is_empty()


def test_missing_workspace_raises(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        sketch_workspace(tmp_path / "nope")


def test_sketch_cache_round_trip(db, workspace: Path) -> None:
    sketch = sketch_workspace(workspace)
    with db.connection() as conn:
        project_id = ensure_project(conn, str(workspace))
        store_sketch(conn, project_id, sketch)
        store_sketch(conn, project_id, sketch)  # idempotent
        loaded = load_cached_sketch(conn, sketch.fingerprint)
        newest = latest_fingerprint(conn, project_id)
        count = conn.execute(
            "SELECT COUNT(*) AS n FROM repo_sketches WHERE project_id = ?",
            (project_id,),
        ).fetchone()["n"]
    assert loaded is not None
    assert loaded.to_json() == sketch.to_json()
    assert newest == sketch.fingerprint
    assert int(count) == 1


# -- egress invariant --------------------------------------------------------
#
# SketchFacet.evidence is the only sketch field rendered into an LLM call, so
# these three tests are the enforcement point for the module's egress
# invariant. They plant credential-shaped strings that the privacy firewall
# does NOT recognise (an ordinary `KEY: value` line is not an API-key shape)
# and prove they never reach a facet.


def _planted_secrets_repo(tmp_path: Path) -> Path:
    root = tmp_path / "widgetco"
    (root / "svc").mkdir(parents=True)
    (root / "docker-compose.yml").write_text(
        "services:\n  db:\n    environment:\n      POSTGRES_PASSWORD: hunter2\n",
        encoding="utf-8",
    )
    (root / "Makefile").write_text(
        "export AWS_SECRET_ACCESS_KEY=abc123\ntest:\n\tpytest\n", encoding="utf-8"
    )
    (root / "requirements.txt").write_text(
        "--index-url https://ci:tok3n@pypi.internal/simple\nflask>=3\n",
        encoding="utf-8",
    )
    (root / "pyproject.toml").write_text(
        '[project]\nname = "widgetco"\n\n[tool.pytest.ini_options]\n'
        'testpaths = ["tests"]\naddopts = "--strict-markers -p no:randomly"\n',
        encoding="utf-8",
    )
    (root / "svc" / "app.py").write_text("def main():\n    return 1\n", encoding="utf-8")
    (root / "main.py").write_text("print('hi')\n", encoding="utf-8")
    return root


def test_config_file_contents_never_reach_facet_evidence(tmp_path: Path) -> None:
    sketch = sketch_workspace(_planted_secrets_repo(tmp_path))
    blob = " ".join(line for f in sketch.facets for line in f.evidence)

    for secret in (
        "hunter2",
        "POSTGRES_PASSWORD",
        "AWS_SECRET_ACCESS_KEY",
        "abc123",
        "pypi.internal",
        "tok3n",
        "--index-url",
        "--strict-markers",
    ):
        assert secret not in blob, f"{secret!r} escaped into facet evidence"

    # Positive half: the test must not pass merely by emptying the facet.
    assert "config file: docker-compose.yml" in blob
    assert "config file: Makefile" in blob


def test_config_names_still_ground_the_sketch(tmp_path: Path) -> None:
    """Grounding lives on names, so dropping contents costs the validator nothing."""
    tokens = sketch_tokens(sketch_workspace(_planted_secrets_repo(tmp_path)))
    assert "docker-compose" in tokens
    assert "makefile" in tokens
    assert "requirements" in tokens


def test_entrypoint_markers_are_labels_not_lines(tmp_path: Path) -> None:
    """The run/test signal survives as our own vocabulary, not the user's text."""
    sketch = sketch_workspace(_planted_secrets_repo(tmp_path))
    facet = sketch.facet("entrypoints")
    assert facet is not None
    evidence = " ".join(facet.evidence)
    assert "pyproject.toml declares pytest configuration" in evidence
    assert "pyproject.toml declares pytest testpaths" in evidence
    assert "--strict-markers" not in evidence
    assert "no:randomly" not in evidence


# -- observable import edges (feed the FACT layering question) ----------------


def test_architecture_facet_reports_import_edges(tmp_path: Path) -> None:
    root = tmp_path / "edge-repo"
    _write(root, "pkg_a/__init__.py")
    _write(root, "pkg_a/core.py", "from pkg_b import thing\n\ndef run():\n    return thing\n")
    _write(root, "pkg_b/__init__.py")
    _write(root, "pkg_b/thing.py", "thing = 1\n")

    arch = sketch_workspace(root).facet("architecture")
    assert arch is not None
    evidence = " ".join(arch.evidence)
    assert "import edge: pkg_a/ -> pkg_b/ (present)" in evidence
    assert "import edge: pkg_b/ -> pkg_a/ (absent)" in evidence


def test_import_edges_do_not_leak_source_lines(tmp_path: Path) -> None:
    """Only the derived boolean edge leaves the module, never the import line."""
    root = tmp_path / "edge-secret"
    _write(root, "svc/__init__.py")
    _write(
        root, "svc/app.py",
        "import os\nSECRET = 'topsecret-xyz'\nfrom lib import util\n",
    )
    _write(root, "lib/__init__.py")
    _write(root, "lib/util.py", "util = 1\n")

    blob = " ".join(line for f in sketch_workspace(root).facets for line in f.evidence)
    assert "topsecret-xyz" not in blob
    assert "import edge: svc/ -> lib/ (present)" in blob
