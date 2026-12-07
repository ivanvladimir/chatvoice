import asyncio
import subprocess

import pytest

from chatvoice.api.v1.project_files import _parse_changes


def test_parse_changes_joins_status_and_counts():
    status = " M main.yaml\n?? notas.md\nR  viejo.md -> nuevo.md\n D borrado.txt\n"
    numstat = "3\t1\tmain.yaml\n0\t0\tviejo.md => nuevo.md\n0\t5\tborrado.txt\n"
    assert _parse_changes(status, numstat) == [
        {"status": "M", "path": "main.yaml", "added": "3", "deleted": "1"},
        {"status": "??", "path": "notas.md", "added": "", "deleted": ""},
        {"status": "R", "path": "nuevo.md", "added": "0", "deleted": "0"},
        {"status": "D", "path": "borrado.txt", "added": "0", "deleted": "5"},
    ]


def _sh(cwd, *args):
    subprocess.run(args, cwd=cwd, check=True, capture_output=True)


def test_reload_takes_upstream_and_flags_new_plugins(tmp_path, monkeypatch):
    from chatvoice.utils import project as up

    monkeypatch.setattr(up, "validate_git_url", lambda url: url)
    upstream, local = tmp_path / "up", tmp_path / "local"
    upstream.mkdir()
    git = ("git", "-c", "user.name=t", "-c", "user.email=t@t")
    _sh(upstream, "git", "init", "-q")
    (upstream / "main.yaml").write_text("v1")
    _sh(upstream, "git", "add", ".")
    _sh(upstream, *git, "commit", "-qm", "v1")
    _sh(tmp_path, "git", "clone", "-q", "--depth", "1", f"file://{upstream}", "local")

    # Local edits and new files are discarded; upstream wins
    (local / "main.yaml").write_text("local edit")
    (local / "notes.md").write_text("new")
    (upstream / "main.yaml").write_text("v2")
    _sh(upstream, *git, "commit", "-qam", "v2")
    assert not asyncio.run(up.reload_project_directory(local, f"file://{upstream}"))
    assert (local / "main.yaml").read_text() == "v2"
    assert not (local / "notes.md").exists()

    # A new plugin upstream must go back to review
    (upstream / "plugins").mkdir()
    (upstream / "plugins" / "x.py").write_text("print(1)")
    _sh(upstream, "git", "add", ".")
    _sh(upstream, *git, "commit", "-qm", "plugin")
    assert asyncio.run(up.reload_project_directory(local, f"file://{upstream}"))

    # Upstream that is no longer a bot is refused and leaves files alone
    _sh(upstream, "git", "rm", "-q", "main.yaml")
    _sh(upstream, *git, "commit", "-qm", "rm")
    with pytest.raises(up.GitImportError):
        asyncio.run(up.reload_project_directory(local, f"file://{upstream}"))
    assert (local / "main.yaml").read_text() == "v2"
