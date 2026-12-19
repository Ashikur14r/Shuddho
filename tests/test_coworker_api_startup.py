"""Direct API launch must enforce the same schema contract as the deployment."""
from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

pytest.importorskip("alembic", reason="Install the coworker extra for API startup tests")
pytest.importorskip("temporalio", reason="Install the coworker extra for API startup tests")

from services.coworker.migrate import upgrade


def launch(tmp_path: Path, *, enabled: bool = True, code: str = ""):
    # Do not inherit hosted credentials or feature flags in this synthetic process.
    env = {key: value for key, value in os.environ.items()
           if key in {"PATH", "LANG", "TMPDIR", "SYSTEMROOT", "LD_LIBRARY_PATH"}
           or key.startswith("LC_")}
    env.update({
        "HOME": str(tmp_path),
        "SHUDDHO_COWORKER_ENABLED": str(enabled).lower(),
        "SHUDDHO_COWORKER_ENV": "development",
        "SHUDDHO_COWORKER_DATABASE_URL": f"sqlite:///{tmp_path / 'coworker.db'}",
        "SHUDDHO_AUTH_ISSUER": "https://synthetic.example/auth/v1",
        "SHUDDHO_COWORKER_STORAGE": "local",
        "SHUDDHO_COWORKER_LOCAL_STORAGE": str(tmp_path / "objects"),
        "SHUDDHO_DETECTOR_ENABLED": "false",
        "SHUDDHO_CORRECTOR_ENABLED": "false",
        "SHUDDHO_ENABLE_LLM": "false",
    })
    # The app also reads a checkout-local .env at import. Suppress only that
    # optional file so developer or CI credentials cannot change the fixture.
    isolate_dotenv = """
from pathlib import Path
original_is_file = Path.is_file
dotenv = Path.cwd() / '.env'
Path.is_file = lambda self: self != dotenv and original_is_file(self)
"""
    return subprocess.run(
        [sys.executable, "-c", isolate_dotenv + code + "\nfrom services.api.shuddho_api.app import app\n"
         "assert any(r.path == '/health' for r in app.routes)\n"
         f"assert any(r.path == '/api/v1/me' for r in app.routes) is {enabled!r}"],
        cwd=Path(__file__).resolve().parents[1], env=env,
        capture_output=True, text=True, timeout=60,
    )


def test_direct_api_rejects_stale_schema_before_mount_or_storage(tmp_path):
    database = tmp_path / "coworker.db"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE cw_alembic_version (version_num TEXT NOT NULL)")
        connection.execute("INSERT INTO cw_alembic_version VALUES ('0072_merge_0071_heads')")
    before = database.read_bytes()
    result = launch(tmp_path)
    assert result.returncode != 0
    assert "Coworker database is not at the required migration revision." in result.stderr
    assert database.read_bytes() == before
    assert not (tmp_path / "objects").exists()


def test_direct_api_accepts_current_schema(tmp_path):
    upgrade(f"sqlite:///{tmp_path / 'coworker.db'}")
    result = launch(tmp_path)
    assert result.returncode == 0, result.stderr


def test_disabled_coworker_preserves_free_writing_without_database(tmp_path):
    result = launch(tmp_path, enabled=False)
    assert result.returncode == 0, result.stderr
    assert not (tmp_path / "coworker.db").exists()
    assert not (tmp_path / "objects").exists()


def test_direct_api_redacts_unexpected_readiness_failure(tmp_path):
    result = launch(tmp_path, code="""
from services.coworker import migrate
def failed(_):
    raise RuntimeError('synthetic confidential database detail')
migrate.check = failed
""")
    assert result.returncode != 0
    assert "Coworker database readiness failed (RuntimeError)." in result.stderr
    assert "synthetic confidential database detail" not in result.stderr
    assert not (tmp_path / "objects").exists()
