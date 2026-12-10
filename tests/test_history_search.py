import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))

import history_search


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def test_search_reuses_embeddings_and_returns_reachable_shas(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    git(tmp_path, "init", str(repo))
    git(repo, "config", "user.name", "GitMind Test")
    git(repo, "config", "user.email", "test@example.invalid")

    calls = []

    def embed(texts):
        calls.append(texts)
        return [[1.0, 0.0] for _ in texts]

    monkeypatch.setattr(history_search, "_embed", embed)
    assert history_search.search_history(repo, [], "hook.sh", 5) == []
    assert not calls

    (repo / "hook.sh").write_text("echo hello\n")
    git(repo, "add", "hook.sh")
    git(repo, "commit", "-m", "Add hook", "-m", "Original body")
    initial = git(repo, "rev-parse", "HEAD")
    git(repo, "commit", "--amend", "-m", "Install hook", "-m", "Updated body")
    amended = git(repo, "rev-parse", "HEAD")
    git(repo, "branch", "base")
    (repo / "README.md").write_text("docs\n")
    git(repo, "add", "README.md")
    git(repo, "commit", "-m", "Add docs")
    docs = git(repo, "rev-parse", "HEAD")

    clone = tmp_path / "clone"
    git(tmp_path, "clone", "--no-local", str(repo), str(clone))
    history = [
        {"commit_hash": initial, "what_changed": "Stale summary"},
        {"commit_hash": docs[:12], "what_changed": "Docs summary"},
    ]
    results = history_search.search_history(clone, history, "hook.sh", 5)
    assert [result["sha"] for result in results] == [amended, docs]
    assert results[0]["body"] == "Updated body"
    assert results[0]["paths"] == ["hook.sh"]
    assert "what_changed" not in results[0]
    assert results[1]["what_changed"] == "Docs summary"
    assert git(clone, "rev-parse", results[0]["sha"]) == amended
    assert [len(batch) for batch in calls] == [1, 2]

    git(clone, "switch", "--detach", "origin/base")
    results = history_search.search_history(clone, history, "hook.sh", 5)
    assert [result["sha"] for result in results] == [amended]
    assert calls[2:] == [["hook.sh"]]
