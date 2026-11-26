#!/usr/bin/env python3
"""Reproduce the "landing interrupted before queue state was persisted" bug.

Standard library only. It talks HTTP to a *running* merge-queue service and
uses bare ``git update-ref`` plumbing (no checkout, no index changes) to
construct the exact on-disk state left by a crash.

Why this faithfully reproduces the crash
----------------------------------------
The service landing sequence is::

    1. git update-ref refs/heads/main <candidate> <base>   # durable CAS
    2. write queue-state.json                              # persistence

If the process is killed between 1 and 2 the disk state is exactly::

    refs/heads/main -> a candidate the queue built (C1 and/or C2)
    queue-state.json -> entries still "testing", known_main_sha still the base

There is no way to observe an in-flight HTTP request from outside, so this
script builds that same state with the same ``git update-ref`` CAS command.
It is byte-for-byte equivalent to the post-crash state and therefore exercises
the identical restart/lazy-sync recovery path.

Before the fix, the next ``/sync`` (or process restart, or the 2s watcher)
classified this as an *external* main move: every candidate was invalidated,
new test ids were minted and already-merged entries were re-sent to CI; the
CI retries of the original (test_id, candidate_sha) pairs came back
``409 stale_candidate``.

Scenarios
---------
A. Both candidates landed before the crash -> both recorded merged with their
   original test id and candidate SHA, no retest; CI re-reports are accepted
   as idempotent duplicates and main never moves again.
B. Only the head landed -> the follower keeps its original test id, candidate
   SHA and any report it already had; an earlier green report keeps landing
   the original candidate.
C. main really was moved to an unrelated external commit -> the chain is
   rebuilt on the new tip, the external commit is never overwritten and old
   pairs still answer ``409 stale_candidate``.

Usage
-----
Start a service whose repository is the (disposable) repo used here::

    rm -rf /tmp/mq-crash-repo /tmp/mq-crash-state.json
    MQ_REPO_PATH=/tmp/mq-crash-repo \
    MQ_STATE_PATH=/tmp/mq-crash-state.json \
    MQ_SYNC_WORKTREE=1 \
    uvicorn app.main:app --port 8000 --workers 1
    # (the entrypoint seeds the repo automatically when it does not exist)

Then::

    python3 scripts/reproduce_crash.py
    # or against the docker compose service:
    python3 scripts/reproduce_crash.py --repo ./sample-repo \
        --base-url http://127.0.0.1:8000
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path


# --------------------------------------------------------------------------- #
# HTTP helpers (stdlib only)
# --------------------------------------------------------------------------- #


def http_call(base_url: str, method: str, path: str, body=None):
    url = base_url.rstrip("/") + path
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)

    curl = f"curl -sS -X {method} {url}"
    if body is not None:
        curl += f" -H 'Content-Type: application/json' -d '{json.dumps(body)}'"
    print(f"  $ {curl}")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            status, payload = resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        status, payload = exc.code, json.loads(exc.read().decode())
    print(f"    <- HTTP {status} {json.dumps(payload, ensure_ascii=False)[:400]}")
    return status, payload


def wait_for_health(base_url: str, timeout_s: float = 20.0) -> None:
    deadline = time.time() + timeout_s
    last = "not started"
    while time.time() < deadline:
        try:
            status, payload = http_call(base_url, "GET", "/health")
            if status == 200 and payload.get("repo_ready"):
                return
            last = payload
        except Exception as exc:  # noqa: BLE001
            last = str(exc)
        time.sleep(0.5)
    raise SystemExit(f"service at {base_url} not ready: {last}")


# --------------------------------------------------------------------------- #
# Disposable git repository (plumbing only, never touches a shared worktree)
# --------------------------------------------------------------------------- #


class DemoRepo:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Crash Demo",
            "GIT_AUTHOR_EMAIL": "crash-demo@example.invalid",
            "GIT_COMMITTER_NAME": "Crash Demo",
            "GIT_COMMITTER_EMAIL": "crash-demo@example.invalid",
        }

    def git(self, *args: str, check: bool = True, input_text=None, env_extra=None):
        env = dict(self.env)
        if env_extra:
            env.update(env_extra)
        proc = subprocess.run(
            ["git", "-C", str(self.root), *args],
            text=True,
            capture_output=True,
            env=env,
            input=input_text,
        )
        if check and proc.returncode != 0:
            raise RuntimeError(
                f"git {' '.join(args)} -> {proc.returncode}\n"
                f"stdout:{proc.stdout}\nstderr:{proc.stderr}"
            )
        return proc

    def sha(self, ref: str) -> str:
        return self.git("rev-parse", ref).stdout.strip()

    def reset_fresh(self) -> None:
        if self.root.exists():
            shutil.rmtree(self.root)
        self.root.mkdir(parents=True)
        self.git("init", "-q", "-b", "main")
        (self.root / "src").mkdir()
        (self.root / "README.md").write_text("# crash recovery demo\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "base commit")

    def branch_commit(self, name: str, rel: str, content: str) -> str:
        self.git("checkout", "-q", "-B", name, "main")
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", f"feature on {name}")
        self.git("checkout", "-q", "main")
        return self.sha(name)

    def cas_main(self, new_sha: str, expected_old: str) -> None:
        """The exact primitive the service uses for landing."""
        self.git("update-ref", "refs/heads/main", new_sha, expected_old)

    def external_commit(self, rel: str, content: str, msg: str) -> str:
        """Advance main to an unrelated commit, completely outside the queue."""
        parent = self.sha("main")
        fd, index_file = tempfile.mkstemp(prefix=".external-", suffix=".index",
                                           dir=str(self.root))
        os.close(fd)
        try:
            self.git("read-tree", parent, env_extra=env_check(index_file))
            blob = self.git(
                "hash-object", "-w", "--stdin",
                input_text=content,
            ).stdout.strip()
            self.git(
                "update-index", "--add", "--cacheinfo",
                f"100644,{blob},{rel}",
                env_extra=env_check(index_file),
            )
            tree = self.git(
                "write-tree", env_extra=env_check(index_file)
            ).stdout.strip()
            commit = self.git(
                "commit-tree", tree, "-p", parent, "-m", msg
            ).stdout.strip()
            self.git("update-ref", "refs/heads/main", commit)
        finally:
            try:
                os.remove(index_file)
            except OSError:
                pass
        return commit


def env_check(index_file: str) -> dict[str, str]:
    return {"GIT_INDEX_FILE": index_file}


# --------------------------------------------------------------------------- #
# Scenarios
# --------------------------------------------------------------------------- #


def enqueue_pair(base_url: str, sha_a: str, sha_b: str) -> tuple[dict, dict]:
    http_call(base_url, "POST", "/enqueue", {"sha": sha_a})
    http_call(base_url, "POST", "/enqueue", {"sha": sha_b})
    _, payload = http_call(base_url, "GET", "/ci/tasks")
    by_pos = {t["position"]: t for t in payload["tasks"]}
    return by_pos[1], by_pos[2]


def report(base_url: str, task: dict, result: str, note: str | None = None):
    body = {
        "test_id": task["test_id"],
        "candidate_sha": task["candidate_sha"],
        "result": result,
    }
    if note:
        body["note"] = note
    return http_call(base_url, "POST", "/ci/report", body)


def expect(cond: bool, label: str) -> None:
    if not cond:
        raise SystemExit(f"ASSERTION FAILED: {label}")
    print(f"  ✓ {label}")


def scenario_both_landed(base_url: str, repo: DemoRepo) -> None:
    print("\n=== Scenario A: both candidates landed, state write interrupted ===")
    sha_a = repo.branch_commit("crash-a", "src/crash_a.js", "A\n")
    sha_b = repo.branch_commit("crash-b", "src/crash_b.js", "B\n")
    base = repo.sha("main")
    t1, t2 = enqueue_pair(base_url, sha_a, sha_b)
    print(f"  head     pair: {t1['test_id']} / {t1['candidate_sha'][:12]}")
    print(f"  follower pair: {t2['test_id']} / {t2['candidate_sha'][:12]}")

    # Construct the post-crash disk state: both CAS landings did happen, the
    # JSON state did not.
    repo.cas_main(t1["candidate_sha"], base)
    repo.cas_main(t2["candidate_sha"], t1["candidate_sha"])
    print(f"  ! crash state built: main {base[:12]} -> {t2['candidate_sha'][:12]}")
    expect(repo.sha("main") == t2["candidate_sha"], "main points at follower candidate")

    status, payload = http_call(base_url, "POST", "/sync")
    expect(status == 200, "sync accepted")
    expect(
        "interrupted_landing_recovered" in payload["actions"],
        "recovery classified this as an interrupted landing (not external move)",
    )
    queue = payload["queue"]
    expect(queue["active_count"] == 0, "no entry is re-queued for testing")
    hist = {e["entry_id"]: e for e in queue["history"]}
    for task in (t1, t2):
        entry = next(e for e in hist.values() if e["current_test_id"] == task["test_id"])
        expect(entry["status"] == "merged",
               f"{entry['entry_id']} recorded as merged")
        expect(entry["landed_sha"] == task["candidate_sha"],
               f"{entry['entry_id']} keeps its original candidate SHA")
        expect(len(entry["candidates"]) == 1,
               f"{entry['entry_id']} has no rebuilt/retested candidate")

    _, tasks = http_call(base_url, "GET", "/ci/tasks")
    expect(tasks["count"] == 0, "CI is not asked to retest anything")

    # CI retries the ORIGINAL pairs: idempotent success, main never moves.
    for task in (t1, t2):
        status, payload = report(base_url, task, "success", "CI retry after restart")
        expect(status == 200 and payload.get("duplicate") is True,
               f"re-report {task['test_id']} accepted as idempotent duplicate")
    expect(repo.sha("main") == t2["candidate_sha"],
           "main unchanged by the retried reports")


def scenario_head_only(base_url: str, repo: DemoRepo) -> None:
    print("\n=== Scenario B: only the head landed; follower must be preserved ===")
    sha_a = repo.branch_commit("crash-a2", "src/crash_a2.js", "A2\n")
    sha_b = repo.branch_commit("crash-b2", "src/crash_b2.js", "B2\n")
    base = repo.sha("main")  # == previous follower candidate
    t1, t2 = enqueue_pair(base_url, sha_a, sha_b)

    # The follower had already reported green before the crash; that report is
    # persisted, only the head's landing transition was interrupted.
    report(base_url, t2, "success", "follower green before head landing")
    repo.cas_main(t1["candidate_sha"], base)
    print(f"  ! crash state built: only head landed at {t1['candidate_sha'][:12]}")

    status, payload = http_call(base_url, "POST", "/sync")
    expect(status == 200, "sync accepted")
    queue = payload["queue"]
    hist = {e["entry_id"]: e for e in queue["history"]}
    head = next(e for e in hist.values() if e["current_test_id"] == t1["test_id"])
    expect(head["status"] == "merged"
           and head["landed_sha"] == t1["candidate_sha"],
           "head recovered as merged with original T1/C1")
    # The stored green is adopted during the same settle: original C2 lands
    # without a rebuild or a new test id.
    follower = next(e for e in hist.values()
                    if e["current_test_id"] == t2["test_id"])
    expect(follower["status"] == "merged",
           "pre-green follower continues landing after restart")
    expect(follower["landed_sha"] == t2["candidate_sha"],
           "follower lands the ORIGINAL tested candidate")
    expect(len(follower["candidates"]) == 1, "follower was never rebuilt")
    expect(repo.sha("main") == t2["candidate_sha"],
           "main advanced exactly to the previously tested candidate")

    # A second variant: follower had NOT reported yet.
    sha_c = repo.branch_commit("crash-c3", "src/crash_c3.js", "C3\n")
    sha_d = repo.branch_commit("crash-d3", "src/crash_d3.js", "D3\n")
    base3 = repo.sha("main")
    u1, u2 = enqueue_pair(base_url, sha_c, sha_d)
    repo.cas_main(u1["candidate_sha"], base3)
    print(f"  ! crash state built: head only at {u1['candidate_sha'][:12]}, "
          "follower still untested")
    status, payload = http_call(base_url, "POST", "/sync")
    queue = payload["queue"]
    expect(queue["active_count"] == 1, "untested follower remains active")
    entry = queue["entries"][0]
    expect(entry["current_test_id"] == u2["test_id"],
           "follower keeps its original test id")
    expect(entry["candidates"][0]["candidate_sha"] == u2["candidate_sha"],
           "follower keeps its original candidate SHA")
    _, tasks = http_call(base_url, "GET", "/ci/tasks")
    expect(tasks["count"] == 1
           and tasks["tasks"][0]["test_id"] == u2["test_id"],
           "same pair is offered again, no new test id")
    report(base_url, u2, "success", "follower green after restart")
    expect(repo.sha("main") == u2["candidate_sha"],
           "follower lands its original candidate when it finally reports")


def scenario_external_move(base_url: str, repo: DemoRepo) -> None:
    print("\n=== Scenario C: unrelated external main move still rebuilds ===")
    sha_a = repo.branch_commit("crash-a4", "src/crash_a4.js", "A4\n")
    sha_b = repo.branch_commit("crash-b4", "src/crash_b4.js", "B4\n")
    t1, t2 = enqueue_pair(base_url, sha_a, sha_b)
    old_pairs = {t1["test_id"]: t1["candidate_sha"],
                 t2["test_id"]: t2["candidate_sha"]}

    x = repo.external_commit("src/external_x.js", "X\n",
                             msg="external advance unrelated to queue candidates")
    print(f"  ! external main commit: {x[:12]}")

    status, payload = http_call(base_url, "POST", "/sync")
    expect("external_main_detected_rebuilt" in payload["actions"],
           "unrelated move is still classified as external")
    expect(repo.sha("main") == x, "external commit is never overwritten")
    _, tasks = http_call(base_url, "GET", "/ci/tasks")
    expect(all(t["test_id"] not in old_pairs for t in tasks["tasks"]),
           "rebuilt chain gets brand new test ids")
    expect(tasks["tasks"][0]["base_sha"] == x,
           "rebuilt head is based on the external tip")
    for old_id, old_sha in old_pairs.items():
        status, payload = http_call(
            base_url, "POST", "/ci/report",
            {"test_id": old_id, "candidate_sha": old_sha, "result": "success"},
        )
        expect(status == 409
               and payload["detail"]["code"] == "stale_candidate",
               f"old pair {old_id} is stale after the external rebuild")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--repo", type=Path, default=Path("/tmp/mq-crash-repo"))
    parser.add_argument(
        "--keep-repo",
        action="store_true",
        help="do not recreate the disposable repository before the run",
    )
    args = parser.parse_args()

    repo = DemoRepo(args.repo.resolve())
    if not args.keep_repo:
        print(f">> recreating disposable repository at {repo.root}")
        repo.reset_fresh()
    elif not repo.root.exists():
        raise SystemExit(
            f"{repo.root} does not exist; start the service against this path "
            "first (its entrypoint seeds an empty repository)"
        )

    print(f">> waiting for service at {args.base_url}")
    wait_for_health(args.base_url)
    print(">> service ready; note its state file must start empty for a clean run")

    scenario_both_landed(args.base_url, repo)
    scenario_head_only(args.base_url, repo)
    scenario_external_move(args.base_url, repo)
    print("\nALL CRASH-RECOVERY SCENARIOS BEHAVED AS DESIGNED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
