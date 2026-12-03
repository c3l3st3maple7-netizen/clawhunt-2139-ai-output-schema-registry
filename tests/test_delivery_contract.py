"""Delivery contract: no outbound SDK, environment-only secrets, documented seams."""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "app"
FORBIDDEN = {"requests", "httpx", "aiohttp", "urllib3", "openai", "anthropic", "boto3", "smtplib"}
TEXT_SUFFIXES = {".py", ".md", ".yml", ".yaml", ".json", ".txt", ".ini", ".mako", ".sh"}
SKIP_DIRS = {".git", ".venv", ".venv-clean", "__pycache__", ".pytest_cache", "node_modules"}
SECRET_PATTERNS = {
    "platform token": re.compile(r"cph_[0-9a-f]{32,}"),
    "github classic token": re.compile(r"ghp_[A-Za-z0-9]{20,}"),
    "github fine-grained token": re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    "aws key": re.compile(r"AKIA[0-9A-Z]{16}"),
    "private key": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    "real mailbox": re.compile(r"@(gmail|naver|hotmail|outlook)\.com"),
}


def _imports() -> dict[str, set[str]]:
    found = {}
    for path in PKG.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                names.add(node.module.split(".")[0])
        found[str(path.relative_to(ROOT))] = names
    return found


def _text_files():
    for path in ROOT.rglob("*"):
        if not path.is_file() or path.suffix not in TEXT_SUFFIXES:
            continue
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        yield path


def test_no_outbound_sdk():
    offenders = {p: n & FORBIDDEN for p, n in _imports().items() if n & FORBIDDEN}
    assert offenders == {}, offenders


def test_secrets_come_from_the_environment():
    text = (PKG / "config.py").read_text(encoding="utf-8")
    assert "os.environ.get" in text and "GATEWAY_SERVICE_CREDENTIALS" in text
    assert "DATABASE_URL" in text


def test_no_secret_or_real_mailbox_is_committed():
    hits = []
    for path in _text_files():
        text = path.read_text(encoding="utf-8", errors="ignore")
        for label, pattern in SECRET_PATTERNS.items():
            if pattern.search(text):
                hits.append((str(path.relative_to(ROOT)), label))
    assert hits == [], hits


def test_readme_maps_the_criteria_and_the_seams():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for token in ("draft 2020-12", "activate", "schema_version", "S2-IAM", "partial unique index", "Alembic"):
        assert token in readme, token


def test_a_chinese_readme_exists_for_the_reviewer():
    zh = (ROOT / "README.zh-CN.md").read_text(encoding="utf-8")
    for token in ("schema_version", "draft 2020-12", "active", "迁移"):
        assert token in zh, token


def test_pyproject_declares_the_package():
    import tomllib

    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["requires-python"] == ">=3.11"
    assert any(dep.startswith("fastapi") for dep in project["dependencies"])
    assert "app" in (ROOT / "pyproject.toml").read_text()


def test_the_lock_file_pins_the_runtime():
    lock = (ROOT / "requirements-lock.txt").read_text(encoding="utf-8")
    for package in ("fastapi==", "SQLAlchemy==", "alembic==", "jsonschema==", "psycopg=="):
        assert package in lock, package


def test_ci_covers_postgres_16():
    workflow = (ROOT / "docs" / "ci.yml").read_text(encoding="utf-8")
    assert "pgvector/pgvector:pg16" in workflow
    assert "TEST_DATABASE_URL" in workflow
    assert "alembic downgrade base" in workflow
