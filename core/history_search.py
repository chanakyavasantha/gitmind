"""Local semantic search over commits reachable from HEAD."""

import hashlib
import json
import math
import re
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

import requests

MODEL = "embeddinggemma"
SUMMARY_FIELDS = ("feature_name", "what_changed", "why_it_likely_changed", "impact")
BATCH_SIZE = 32


def _git(root, *args):
    result = subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, check=True
    )
    return result.stdout.decode("utf-8", errors="replace")


def _commits(root, history):
    summaries = {}
    for entry in history:
        sha = entry.get("commit_hash", "")
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{4,64}", sha):
            continue
        if len(sha) not in (40, 64):
            # The reindex script writes abbreviated hashes. Resolve globally so
            # an ambiguous prefix cannot attach a summary to the wrong commit.
            matches = _git(root, "rev-parse", f"--disambiguate={sha}").splitlines()
            if len(matches) != 1:
                continue
            sha = matches[0]
        summaries[sha] = entry
    log = _git(root, "log", "-z", "--format=%H%x00%cI%x00%s%x00%b")
    fields = log.split("\0")
    for sha, date, subject, body in zip(
        fields[0::4], fields[1::4], fields[2::4], fields[3::4]
    ):
        paths = _git(
            root,
            "diff-tree",
            "--root",
            "-m",
            "-r",
            "--no-commit-id",
            "--name-only",
            "-z",
            sha,
        ).split("\0")
        summary = summaries.get(sha, {})
        yield {
            "sha": sha,
            "date": date,
            "subject": subject,
            "body": body.strip(),
            "paths": sorted(set(filter(None, paths))),
            **{field: summary[field] for field in SUMMARY_FIELDS if summary.get(field)},
        }


def _embed(texts):
    try:
        response = requests.post(
            "http://localhost:11434/api/embed",
            json={"model": MODEL, "input": texts},
            timeout=120,
        )
        response.raise_for_status()
        vectors = response.json()["embeddings"]
        if len(vectors) != len(texts):
            raise ValueError("incorrect embedding count")
        return [_unit_vector(vector) for vector in vectors]
    except (requests.RequestException, KeyError, TypeError, ValueError) as exc:
        raise RuntimeError(
            f"Local embedding failed. Start Ollama and run 'ollama pull {MODEL}'. "
            f"Details: {exc}"
        ) from exc


def _unit_vector(vector):
    length = math.sqrt(sum(value * value for value in vector))
    if not length or not math.isfinite(length):
        raise ValueError("invalid embedding norm")
    return [value / length for value in vector]


def _cached_vectors(db, texts):
    db.execute(
        "CREATE TABLE IF NOT EXISTS embeddings "
        "(model TEXT, digest TEXT, vector TEXT, PRIMARY KEY (model, digest))"
    )
    digests = [hashlib.sha256(text.encode()).hexdigest() for text in texts]
    cached = {}
    for start in range(0, len(texts), BATCH_SIZE):
        batch = dict(
            zip(digests[start : start + BATCH_SIZE], texts[start : start + BATCH_SIZE])
        )
        placeholders = ", ".join("?" for _ in batch)
        cached.update(
            db.execute(
                f"SELECT digest, vector FROM embeddings "
                f"WHERE model = ? AND digest IN ({placeholders})",
                (MODEL, *batch),
            )
        )
        missing = [digest for digest in batch if digest not in cached]
        if missing:
            vectors = _embed([batch[digest] for digest in missing])
            rows = [
                (MODEL, digest, json.dumps(vector))
                for digest, vector in zip(missing, vectors)
            ]
            with db:
                db.executemany(
                    "INSERT OR REPLACE INTO embeddings VALUES (?, ?, ?)", rows
                )
            cached.update((digest, vector) for _, digest, vector in rows)
    return [json.loads(cached[digest]) for digest in digests]


def search_history(root, history, query, limit):
    """Return ranked commit records for the current checkout."""
    root = Path(root)
    head = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--verify", "HEAD"],
        capture_output=True,
    )
    if head.returncode:
        _git(root, "rev-parse", "--git-dir")
        return []

    records = list(_commits(root, history))
    texts = [
        "\n".join(
            [record["subject"], *record["paths"], record["body"]]
            + [str(record.get(field, "")) for field in SUMMARY_FIELDS]
        )
        for record in records
    ]
    cache_path = root / ".gitmind" / "history-search.sqlite3"
    cache_path.parent.mkdir(exist_ok=True)
    query_vector = _embed([query])[0]
    with closing(sqlite3.connect(cache_path)) as db:
        vectors = _cached_vectors(db, texts)

    terms = set(re.findall(r"[\w./-]+", query.casefold()))
    for record, vector in zip(records, vectors):
        if len(vector) != len(query_vector):
            raise RuntimeError(
                f"Embedding dimensions changed. Delete {cache_path} and retry."
            )
        similarity = sum(a * b for a, b in zip(vector, query_vector))
        paths = record["paths"]
        exact_path = any(
            path.casefold() in terms or Path(path).name.casefold() in terms
            for path in paths
        )
        record["score"] = round(similarity + 0.15 * exact_path, 6)
    return sorted(records, key=lambda record: record["score"], reverse=True)[:limit]
