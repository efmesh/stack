"""scripts/init.py organiser_site(): efmesh-pages site/organiser/ at HEAD without data/ (synthetic fixtures)."""
from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

import pytest

STACK = Path(__file__).resolve().parents[1]


def load_init():
    spec = importlib.util.spec_from_file_location("efmesh_stack_init", STACK / "scripts" / "init.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def git(d: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(d), "-c", "user.name=t", "-c", "user.email=t@localhost", *args],
                   check=True, capture_output=True)


@pytest.fixture
def pages(tmp_path: Path) -> Path:
    p = tmp_path / "pages"
    org = p / "site" / "organiser"
    (org / "assets").mkdir(parents=True)
    (org / "data").mkdir()
    (org / "heat.html").write_text('<meta name="efmesh-scope" content="organiser-only">')
    (org / "assets" / "heat.js").write_text("//")
    (org / "data" / "heat.json").write_text('{"kind":"efmesh-heat","synthetic":true}')
    (org / "data" / "busy.json").write_text("{}")
    (p / "site" / "index.html").write_text("public")
    git(p, "init", "-q")
    git(p, "add", ".")
    git(p, "commit", "-qm", "x")
    (org / "uncommitted.html").write_text("not at HEAD")
    return p


def test_extracts_organiser_without_data(tmp_path: Path, pages: Path) -> None:
    m = load_init()
    m.RUN, m.PAGES_DIR = tmp_path / "run", pages
    m.RUN.mkdir()
    (m.RUN / "organiser-site" / "data").mkdir(parents=True)          # a stale data/ from an older run goes too
    m.organiser_site()
    out = m.RUN / "organiser-site"
    files = sorted(str(f.relative_to(out)) for f in out.rglob("*") if f.is_file())
    assert files == ["assets/heat.js", "heat.html"]                    # no data/, no public site, HEAD only
    assert (out / "heat.html").stat().st_mode & 0o777 == 0o644


def test_skips_without_pages_repo(tmp_path: Path) -> None:
    m = load_init()
    m.RUN, m.PAGES_DIR = tmp_path / "run", tmp_path / "missing"
    m.RUN.mkdir()
    assert "skipped" in m.organiser_site()
    assert not (m.RUN / "organiser-site").exists()
