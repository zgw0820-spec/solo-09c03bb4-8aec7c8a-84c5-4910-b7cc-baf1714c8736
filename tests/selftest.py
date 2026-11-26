#!/usr/bin/env python3
"""End-to-end self-tests for the local Git merge queue.

Creates disposable real git repositories under /tmp and drives the FastAPI
application through TestClient (plus a few engine-level checks). Run with a
Python that has fastapi + httpx installed:

    /tmp/mqvenv/bin/python tests/selftest.py

Exits non-zero on the first failed expectation.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402

from app.config import Settings  # noqa: E402
from app.gitrepo import GitRepo  # noqa: E402
from app.main import create_app  # noqa: E402
from app.queue import ConflictError, MergeQueue  # noqa: E402

PASS = 0


def check(cond: bool, label: str) -> None:
    if not cond:
        raise AssertionError(label)
    global PASS
    PASS += 1
    print(f"  ✓ {label}")


def section(name: str) -> None:
    print(f"\n=== {name} ===")


# --------------------------------------------------------------------------- #
# Real git repository fixture
# --------------------------------------------------------------------------- #


class Repo:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
        self.run("init", "-q", "-b", "main")
        self.run("config", "user.email", "test@example.com")
        self.run("config", "user.name", "Test")

    def run(self, *args: str, check: bool = True, env_extra=None, input_text=None):
        env = dict(self.env)
        if env_extra:
            env.update(env_extra)
        proc = subprocess.run(
            ["git", *args],
            cwd=self.root,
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

    def write(self, rel: str, content: str) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)

    def add_commit(self, msg: str = "commit") -> str:
        self.run("add", "-A")
        self.run("commit", "-q", "-m", msg)
        return self.sha("HEAD")

    def sha(self, ref: str = "main") -> str:
        return self.run("rev-parse", ref).stdout.strip()

    def branch_commit(
        self, name: str, files: dict[str, str], base: str = "main", msg: str | None = None
    ) -> str:
        self.run("checkout", "-q", "-B", name, base)
        for rel, content in files.items():
            self.write(rel, content)
        sha = self.add_commit(msg or name)
        self.run("checkout", "-q", "main")
        return sha

    def external_commit(
        self, rel: str, content: str, msg: str = "external advance"
    ) -> str:
        """Advance main with plumbing, completely outside the queue engine."""
        parent = self.sha("main")
        index_file = str(self.root / "external.index")
        idx_env = {"GIT_INDEX_FILE": index_file}
        try:
            self.run("read-tree", parent, env_extra=idx_env)
            blob = self.run(
                "hash-object", "-w", "--stdin", input_text=content
            ).stdout.strip()
            self.run(
                "update-index",
                "--add",
                "--cacheinfo",
                f"100644,{blob},{rel}",
                env_extra=idx_env,
            )
            tree = self.run("write-tree", env_extra=idx_env).stdout.strip()
            commit = self.run(
                "commit-tree", tree, "-p", parent, "-m", msg
            ).stdout.strip()
            self.run("update-ref", "refs/heads/main", commit)
        finally:
            try:
                os.remove(index_file)
            except OSError:
                pass
        return commit

    def file_at(self, rev: str, rel: str) -> str:
        return self.run("show", f"{rev}:{rel}").stdout

    def exists_at(self, rev: str, rel: str) -> bool:
        return self.run("cat-file", "-e", f"{rev}:{rel}", check=False).returncode == 0

    def parents(self, sha: str) -> list[str]:
        line = self.run("rev-list", "--parents", "-n", "1", sha).stdout.strip()
        parts = line.split()
        return parts[1:]


def base_repo(root: Path, shared: bool = True) -> Repo:
    repo = Repo(root)
    repo.write("README.md", "# sample\n")
    repo.write("src/app.js", "export const app = 1;\n")
    if shared:
        repo.write("src/shared.txt", "alpha\nbeta\ngamma\n")
    repo.add_commit("base commit")
    return repo


def make_stack(root: Path):
    d = Path(tempfile.mkdtemp(prefix=root))
    repo = base_repo(d / "repo")
    return d, repo


def make_client(d: Path):
    settings = Settings(
        repo_path=d / "repo",
        state_path=d / "state" / "queue-state.json",
        watch_interval=0.0,
        sync_worktree=False,
    )
    queue = MergeQueue(settings)
    app = create_app(settings, queue)
    client = TestClient(app)
    return client, queue, settings


def tasks_by_pos(client):
    data = client.get("/ci/tasks").json()
    return {t["position"]: t for t in data["tasks"]}


def report(client, task, result, sha=None, note=None):
    body = {
        "test_id": task["test_id"],
        "candidate_sha": sha or task["candidate_sha"],
        "result": result,
    }
    if note is not None:
        body["note"] = note
    return client.post("/ci/report", json=body)


# --------------------------------------------------------------------------- #
# Scenario 1: happy path + speculative early pass adopted without retest
# --------------------------------------------------------------------------- #


def test_happy_path_early_follower_pass() -> None:
    section("T1 happy path: follower passes early, both land, no retest")
    d, repo = make_stack("mq-t1-")
    sha_a = repo.branch_commit("feature-a", {"src/a.js": "A\n"})
    sha_b = repo.branch_commit("feature-b", {"src/b.js": "B\n"})
    base = repo.sha()

    client, _, _ = make_client(d)
    with client:
        h = client.get("/health").json()
        check(h["repo_ready"] is True, "health reports repo ready")

        r = client.post("/enqueue", json={"sha": sha_a})
        check(r.status_code == 201, "enqueue A -> 201")
        r = client.post("/enqueue", json={"sha": sha_b})
        check(r.status_code == 201, "enqueue B -> 201")

        tasks = tasks_by_pos(client)
        check(set(tasks) == {1, 2}, "two test tasks issued")
        t1, t2 = tasks[1], tasks[2]
        check(t1["base_sha"] == base, "head candidate is based on main")
        check(t2["base_sha"] == t1["candidate_sha"], "follower stacked on head candidate")

        p1 = repo.parents(t1["candidate_sha"])
        check(len(p1) == 2 and p1[0] == base and p1[1] == sha_a,
              "T1 is a real merge commit [main, A]")
        p2 = repo.parents(t2["candidate_sha"])
        check(len(p2) == 2 and p2[0] == t1["candidate_sha"] and p2[1] == sha_b,
              "T2 is a real merge commit [C1, B]")

        # Follower goes green first: recorded but not adopted.
        r = report(client, t2, "success")
        check(r.status_code == 200, "early success report accepted")
        check(r.json()["adopted"] is False, "follower result not adopted before head")
        check(repo.sha() == base, "main did not move while head unresolved")
        q = client.get("/queue").json()
        check(q["entries"][1]["status"] == "passed_waiting", "E2 passed_waiting")

        # Idempotent duplicate while waiting.
        r = report(client, t2, "success")
        check(r.status_code == 200 and r.json()["duplicate"] is True,
              "identical duplicate report is idempotent")

        # Head green -> both candidates land in order.
        r = report(client, t1, "success")
        body = r.json()
        check(r.status_code == 200, "head success accepted")
        check(any(a.startswith("merged:E0001") for a in body["actions"]),
              "head merged")
        check(any(a.startswith("merged:E0002") for a in body["actions"]),
              "already-green follower adopted in same transition")

        main_sha = repo.sha()
        check(main_sha == t2["candidate_sha"],
              "main advanced exactly to tested follower candidate (no retest)")
        check(repo.exists_at(main_sha, "src/a.js"), "A content present on main")
        check(repo.exists_at(main_sha, "src/b.js"), "B content present on main")

        hist = client.get("/queue").json()["history"]
        e2 = next(e for e in hist if e["entry_id"] == "E0002")
        check(len(e2["candidates"]) == 1, "E2 has exactly one candidate attempt")
        check(e2["landed_sha"] == t2["candidate_sha"], "E2 landed tested SHA")

        # Report after finish: accepted as idempotent duplicate, still no change.
        r = report(client, t1, "success")
        check(r.status_code == 200 and r.json()["duplicate"] is True,
              "duplicate after merge stays idempotent and ineffective")
        check(repo.sha() == main_sha, "main unchanged after duplicate report")


# --------------------------------------------------------------------------- #
# Scenario 2: head CI failure -> follower rebuilt from current main + retested
# --------------------------------------------------------------------------- #


def test_head_failure_rebuilds_follower() -> None:
    section("T2 head fails CI: head returned, follower rebuilt from main")
    d, repo = make_stack("mq-t2-")
    sha_a = repo.branch_commit("feature-a", {"src/a.js": "A\n"})
    sha_b = repo.branch_commit("feature-b", {"src/b.js": "B\n"})
    base = repo.sha()

    client, _, _ = make_client(d)
    with client:
        client.post("/enqueue", json={"sha": sha_a})
        client.post("/enqueue", json={"sha": sha_b})
        old = tasks_by_pos(client)
        t1, old_t2 = old[1], old[2]

        r = report(client, t1, "failure")
        check(r.status_code == 200, "head failure report accepted")
        actions = r.json()["actions"]
        check(any("ci_rejected:E0001" in a for a in actions), "E1 rejected_ci")
        check(any("remaining_rebuilt_from_main" in a for a in actions),
              "remaining item rebuilt")

        q = client.get("/queue").json()
        check(q["active_count"] == 1, "one active entry remains")
        e2 = q["entries"][0]
        check(e2["entry_id"] == "E0002" and e2["status"] == "testing",
              "E2 testing again")
        new_t = client.get("/ci/tasks").json()["tasks"][0]
        check(new_t["test_id"] != old_t2["test_id"], "new test id minted")
        check(new_t["base_sha"] == base, "rebuilt candidate based on current main")
        check(new_t["candidate_sha"] != old_t2["candidate_sha"],
              "rebuilt candidate SHA differs")

        # Old follower report is dead.
        r = report(client, old_t2, "success")
        check(r.status_code == 409, "report for invalidated candidate -> 409")
        check(r.json()["detail"]["code"] == "stale_candidate",
              "error code stale_candidate")

        r = report(client, new_t, "success")
        check(r.status_code == 200, "new candidate report accepted")
        check(repo.sha() == new_t["candidate_sha"], "rebuilt candidate landed")
        check(repo.exists_at("main", "src/b.js"), "B landed")
        check(not repo.exists_at("main", "src/a.js"),
              "rejected A is absent from main tree")


# --------------------------------------------------------------------------- #
# Scenario 3: external main move makes head conflict -> reject, follower rebased
# --------------------------------------------------------------------------- #


def test_external_move_head_conflict() -> None:
    section("T3 external main advance -> head conflicts, follower rebuilt on X")
    d, repo = make_stack("mq-t3-")
    sha_a = repo.branch_commit(
        "feature-a", {"src/shared.txt": "alpha\nA-LINE\ngamma\n"}
    )
    sha_b = repo.branch_commit("feature-b", {"src/b.js": "B\n"})

    client, _, _ = make_client(d)
    with client:
        client.post("/enqueue", json={"sha": sha_a})
        client.post("/enqueue", json={"sha": sha_b})
        old_t1 = tasks_by_pos(client)[1]

        # Somebody advances main with a conflicting rewrite.
        x = repo.external_commit(
            "src/shared.txt", "alpha\nX-LINE\ngamma\n",
            msg="external conflicting advance",
        )

        r = client.post("/sync")
        check(r.status_code == 200, "explicit sync ok")
        q = r.json()["queue"]
        check(any(a == "external_main_detected_rebuilt" for a in r.json()["actions"]),
              "external movement detected")

        statuses_h = {e["entry_id"]: e["status"] for e in q["history"]}
        check(statuses_h.get("E0001") == "rejected_conflict",
              "conflicting head rejected")
        check(q["active_count"] == 1 and q["entries"][0]["entry_id"] == "E0002",
              "only follower remains active")

        t = client.get("/ci/tasks").json()["tasks"][0]
        check(t["base_sha"] == x, "follower rebuilt on new main tip X")

        r = report(client, old_t1, "success")
        check(r.status_code == 409
              and r.json()["detail"]["code"] == "stale_candidate",
              "old head candidate report is stale")

        r = report(client, t, "success")
        check(r.status_code == 200, "rebased follower success accepted")
        check(repo.sha() == t["candidate_sha"], "rebased candidate landed")
        check(repo.exists_at("main", "src/b.js"), "B present")
        check("X-LINE" in repo.file_at("main", "src/shared.txt"),
              "external X content retained")
        check("A-LINE" not in repo.file_at("main", "src/shared.txt"),
              "conflicting A change not present")


# --------------------------------------------------------------------------- #
# Scenario 4: follower conflict waits; head fails -> follower clean on old main
# --------------------------------------------------------------------------- #


def test_follower_conflict_wait_then_head_fails() -> None:
    section("T4 follower conflict waits for head; head fails; follower retries clean")
    d, repo = make_stack("mq-t4-")
    sha_a = repo.branch_commit(
        "feature-a", {"src/shared.txt": "alpha\nA-LINE\ngamma\n"}
    )
    sha_b = repo.branch_commit(
        "feature-b", {"src/shared.txt": "alpha\nB-LINE\ngamma\n"}
    )
    base = repo.sha()

    client, _, _ = make_client(d)
    with client:
        client.post("/enqueue", json={"sha": sha_a})
        r = client.post("/enqueue", json={"sha": sha_b})
        check(r.status_code == 201, "follower accepted despite speculative conflict")

        q = client.get("/queue").json()
        e2 = q["entries"][1]
        check(e2["status"] == "waiting_head", "E2 waiting_head")
        check(len(e2["conflict_files"]) >= 1, "conflict files recorded")
        tasks = client.get("/ci/tasks").json()["tasks"]
        check(len(tasks) == 1 and tasks[0]["position"] == 1,
              "only head sent to test while follower conflicts")

        t1 = tasks[0]
        r = report(client, t1, "failure")
        check(r.status_code == 200, "head failure recorded")

        q = client.get("/queue").json()
        check(q["active_count"] == 1, "E1 removed")
        e = q["entries"][0]
        check(e["status"] == "testing" and e["current_test_id"],
              "E2 rebuilt and testing against old main")
        t = client.get("/ci/tasks").json()["tasks"][0]
        check(t["base_sha"] == base, "retry based on unchanged main")

        r = report(client, t, "success")
        check(r.status_code == 200, "E2 lands after clean retest")
        check(repo.sha() == t["candidate_sha"], "main == tested candidate")
        content = repo.file_at("main", "src/shared.txt")
        check("B-LINE" in content and "A-LINE" not in content,
              "main carries B resolution only")
        check(len(repo.parents(t["candidate_sha"])) == 2,
              "landed commit is still a real merge commit")


# --------------------------------------------------------------------------- #
# Scenario 5: follower conflict persists once head passes -> rejected
# --------------------------------------------------------------------------- #


def test_follower_conflict_head_passes_then_rejected() -> None:
    section("T5 follower conflict remains after head lands -> conflict rejection")
    d, repo = make_stack("mq-t5-")
    sha_a = repo.branch_commit(
        "feature-a", {"src/shared.txt": "alpha\nA-LINE\ngamma\n"}
    )
    sha_b = repo.branch_commit(
        "feature-b", {"src/shared.txt": "alpha\nB-LINE\ngamma\n"}
    )

    client, _, _ = make_client(d)
    with client:
        client.post("/enqueue", json={"sha": sha_a})
        client.post("/enqueue", json={"sha": sha_b})
        t1 = tasks_by_pos(client)[1]
        check(client.get("/queue").json()["entries"][1]["status"]
              == "waiting_head", "E2 waiting")

        r = report(client, t1, "success")
        check(r.status_code == 200, "head success")
        q = r.json()["queue"]
        check(q["active_count"] == 0, "queue drained after conflict rejection")
        statuses = {e["entry_id"]: e["status"] for e in q["history"]}
        check(statuses.get("E0001") == "merged", "E1 merged")
        check(statuses.get("E0002") == "rejected_conflict",
              "E2 rejected_conflict once head result landed")
        content = repo.file_at("main", "src/shared.txt")
        check("A-LINE" in content and "B-LINE" not in content,
              "main contains head change only")


# --------------------------------------------------------------------------- #
# Scenario 6: external move while both testing; pair validation
# --------------------------------------------------------------------------- #


def test_external_move_rebuilds_chain_and_pair_validation() -> None:
    section("T6 external move rebuilds both; test_id+SHA pair enforced")
    d, repo = make_stack("mq-t6-")
    sha_a = repo.branch_commit("feature-a", {"src/a.js": "A\n"})
    sha_b = repo.branch_commit("feature-b", {"src/b.js": "B\n"})

    client, _, _ = make_client(d)
    with client:
        client.post("/enqueue", json={"sha": sha_a})
        client.post("/enqueue", json={"sha": sha_b})
        old = tasks_by_pos(client)

        x = repo.external_commit("src/x.js", "X\n")
        q = client.get("/queue").json()  # lazy sync
        check(q["known_main_sha"] == x, "snapshot observes new main")

        new = tasks_by_pos(client)
        check(new[1]["test_id"] != old[1]["test_id"]
              and new[2]["test_id"] != old[2]["test_id"],
              "both attempts got fresh test ids")
        check(new[1]["base_sha"] == x, "new head based on X")
        check(new[2]["base_sha"] == new[1]["candidate_sha"],
              "new follower stacked on rebuilt head")

        r = report(client, old[1], "success")
        check(r.status_code == 409
              and r.json()["detail"]["code"] == "stale_candidate",
              "old test id is stale")

        r = client.post(
            "/ci/report",
            json={
                "test_id": new[1]["test_id"],
                "candidate_sha": "0" * 40,
                "result": "success",
            },
        )
        check(r.status_code == 409
              and r.json()["detail"]["code"] == "sha_mismatch",
              "wrong candidate SHA -> sha_mismatch")

        r = client.post(
            "/ci/report",
            json={"test_id": "T9999", "candidate_sha": "x", "result": "success"},
        )
        check(r.status_code == 404
              and r.json()["detail"]["code"] == "unknown_test_id",
              "unknown test id -> 404")

        report(client, new[2], "success")
        r = report(client, new[1], "success")
        check(r.status_code == 200, "new chain reports accepted")
        main_sha = repo.sha()
        check(main_sha == new[2]["candidate_sha"], "rebuilt follower landed")
        check(repo.exists_at(main_sha, "src/x.js"), "external X is in history/tree")
        check(repo.exists_at(main_sha, "src/a.js")
              and repo.exists_at(main_sha, "src/b.js"), "A and B landed too")


# --------------------------------------------------------------------------- #
# Scenario 7: capacity, unknown SHA, duplicate, already-merged
# --------------------------------------------------------------------------- #


def test_capacity_and_validation() -> None:
    section("T7 max 2 entries, SHA validation and duplicates")
    d, repo = make_stack("mq-t7-")
    sha_a = repo.branch_commit("feature-a", {"src/a.js": "A\n"})
    sha_b = repo.branch_commit("feature-b", {"src/b.js": "B\n"})
    sha_c = repo.branch_commit("feature-c", {"src/c.js": "C\n"})

    client, _, _ = make_client(d)
    with client:
        check(client.post("/enqueue", json={"sha": sha_a}).status_code == 201,
              "enqueue A")
        check(client.post("/enqueue", json={"sha": sha_b}).status_code == 201,
              "enqueue B")
        r = client.post("/enqueue", json={"sha": sha_c})
        check(r.status_code == 409
              and r.json()["detail"]["code"] == "queue_full",
              "third entry rejected queue_full")

        r = client.post("/enqueue", json={"sha": "deadbeefdeadbeef"})
        check(r.status_code == 422
              and r.json()["detail"]["code"] == "invalid_commit",
              "unknown SHA -> invalid_commit")

        r = client.post("/enqueue", json={"sha": sha_a})
        check(r.status_code == 409
              and r.json()["detail"]["code"] == "duplicate_entry",
              "same active SHA -> duplicate_entry")

        r = client.post("/enqueue", json={"sha": repo.sha("main")})
        check(r.status_code == 409
              and r.json()["detail"]["code"] == "already_merged",
              "main HEAD -> already_merged")


# --------------------------------------------------------------------------- #
# Scenario 8: persistence across restart + external move while stopped
# --------------------------------------------------------------------------- #


def test_persistence_and_restart() -> None:
    section("T8 state survives restart; external move while stopped rebuilds")
    d, repo = make_stack("mq-t8-")
    sha_a = repo.branch_commit("feature-a", {"src/a.js": "A\n"})
    sha_b = repo.branch_commit("feature-b", {"src/b.js": "B\n"})

    settings = Settings(
        repo_path=d / "repo",
        state_path=d / "state" / "queue-state.json",
        watch_interval=0.0,
    )
    q1 = MergeQueue(settings)
    q1.enqueue(sha_a)
    q1.enqueue(sha_b)
    t2 = [t for t in q1.ci_tasks() if t["position"] == 2][0]
    q1.submit_report(t2["test_id"], t2["candidate_sha"], "success")
    c2_sha = t2["candidate_sha"]

    # "Restart": new engine instance from the same JSON state + repo.
    q2 = MergeQueue(settings)
    snap = q2.snapshot()
    check(snap["active_count"] == 2, "both entries restored from disk")
    e2 = next(e for e in snap["entries"] if e["entry_id"] == "E0002")
    check(e2["status"] == "passed_waiting", "E2 still passed_waiting after restart")

    t1 = [t for t in q2.ci_tasks() if t["position"] == 1][0]
    out = q2.submit_report(t1["test_id"], t1["candidate_sha"], "success")
    check(any(a.startswith("merged:E0002") for a in out["actions"]),
          "persisted green follower adopted after restart")
    check(repo.sha() == c2_sha, "landed the exact pre-restart tested candidate")

    # Separate instance pair: external advancement while process is "down".
    d2, repo2 = make_stack("mq-t8b-")
    a2 = repo2.branch_commit("feature-a", {"src/a.js": "A\n"})
    b2 = repo2.branch_commit("feature-b", {"src/b.js": "B\n"})
    st2 = Settings(
        repo_path=d2 / "repo",
        state_path=d2 / "state.json",
        watch_interval=0.0,
    )
    qa = MergeQueue(st2)
    qa.enqueue(a2)
    qa.enqueue(b2)
    old_tasks = qa.ci_tasks()
    old_by_id = {t["test_id"]: t["candidate_sha"] for t in old_tasks}

    x = repo2.external_commit("src/x.js", "X\n")
    qb = MergeQueue(st2)  # constructor syncs and rebuilds
    new_tasks = qb.ci_tasks()
    check(all(t["test_id"] not in old_by_id for t in new_tasks),
          "restart detects moved main and mints new test ids")
    check(new_tasks[0]["base_sha"] == x, "rebuilt on externally moved main")
    old_id = next(iter(old_by_id))
    try:
        qb.submit_report(old_id, old_by_id[old_id], "success")
        raised = False
    except ConflictError as exc:
        raised = exc.code == "stale_candidate"
    check(raised, "old candidate report rejected after restart rebuild")


# --------------------------------------------------------------------------- #
# Scenario 9: compare-and-swap primitive enforces the baseline rule
# --------------------------------------------------------------------------- #


def test_cas_baseline_primitive() -> None:
    section("T9 update-ref CAS enforces 'main must equal candidate baseline'")
    d, repo = make_stack("mq-t9-")
    sha_a = repo.branch_commit("feature-a", {"src/a.js": "A\n"})
    base = repo.sha()
    gr = GitRepo(d / "repo")
    m = gr.merge_tree(base, sha_a)
    cand = gr.commit_merge(m.tree_oid, base, sha_a, "cas test")  # type: ignore[arg-type]

    x = repo.external_commit("src/x.js", "X\n")
    check(gr.compare_and_swap_main(cand, base) is False,
          "CAS with stale baseline fails")
    check(repo.sha() == x, "main untouched after failed CAS")
    check(gr.compare_and_swap_main(x, x) is True,
          "CAS with correct expected value succeeds")


# --------------------------------------------------------------------------- #
# Scenario 10: degraded health for a missing repo
# --------------------------------------------------------------------------- #


def test_missing_repo_health() -> None:
    section("T10 missing repository reports degraded instead of crashing")
    d = Path(tempfile.mkdtemp(prefix="mq-t10-"))
    settings = Settings(
        repo_path=d / "does-not-exist",
        state_path=d / "state.json",
        watch_interval=0.0,
    )
    q = MergeQueue(settings)
    app = create_app(settings, q)
    with TestClient(app) as client:
        h = client.get("/health").json()
        check(h["status"] == "degraded" and h["repo_ready"] is False,
              "health degraded")
        r = client.post("/enqueue", json={"sha": "abc"})
        check(r.status_code == 409
              and r.json()["detail"]["code"] == "repo_not_ready",
              "enqueue against missing repo -> repo_not_ready")


# --------------------------------------------------------------------------- #
# Scenario 11: early FOLLOWER failure is only adopted after head resolves
# --------------------------------------------------------------------------- #


def test_early_follower_failure_adoption() -> None:
    section("T11 early follower failure waits, then adopted/discarded by head result")

    # Branch A: head passes -> the recorded follower failure is adopted.
    d, repo = make_stack("mq-t11a-")
    sha_a = repo.branch_commit("feature-a", {"src/a.js": "A\n"})
    sha_b = repo.branch_commit("feature-b", {"src/b.js": "B\n"})
    client, _, _ = make_client(d)
    with client:
        client.post("/enqueue", json={"sha": sha_a})
        client.post("/enqueue", json={"sha": sha_b})
        t = tasks_by_pos(client)
        r = report(client, t[2], "failure", note="simulated early red")
        check(r.json()["adopted"] is False, "early follower failure stored, not adopted")
        check(client.get("/queue").json()["entries"][1]["status"]
              == "failed_waiting", "E2 failed_waiting")
        main_before = repo.sha()
        check(main_before == t[1]["base_sha"], "main unchanged while head running")

        r = report(client, t[1], "success")
        q = r.json()["queue"]
        statuses = {e["entry_id"]: e["status"] for e in q["history"]}
        check(statuses.get("E0001") == "merged", "head merged")
        check(statuses.get("E0002") == "rejected_ci",
              "stored follower failure adopted -> rejected_ci")
        check(q["active_count"] == 0, "queue empty")
        check(repo.sha() == t[1]["candidate_sha"],
              "main is exactly the landed head candidate")
        check(not repo.exists_at("main", "src/b.js"), "B absent after rejection")

    # Branch B: head fails -> follower's recorded red is discarded too and the
    # follower is rebuilt from main for a fresh test.
    d2, repo2 = make_stack("mq-t11b-")
    a2 = repo2.branch_commit("feature-a", {"src/a.js": "A\n"})
    b2 = repo2.branch_commit("feature-b", {"src/b.js": "B\n"})
    client2, _, _ = make_client(d2)
    with client2:
        client2.post("/enqueue", json={"sha": a2})
        client2.post("/enqueue", json={"sha": b2})
        old = tasks_by_pos(client2)
        report(client2, old[2], "failure")
        r = report(client2, old[1], "failure")
        check(any("remaining_rebuilt_from_main" in a for a in r.json()["actions"]),
              "follower rebuilt after head rejection")
        new_tasks = client2.get("/ci/tasks").json()["tasks"]
        check(len(new_tasks) == 1 and new_tasks[0]["test_id"] != old[2]["test_id"],
              "fresh follower attempt despite its earlier red report")
        r = report(client2, old[2], "failure")
        check(r.status_code == 409
              and r.json()["detail"]["code"] == "stale_candidate",
              "old red follower pair is stale")
        r = report(client2, new_tasks[0], "success")
        check(r.status_code == 200, "fresh attempt can go green and land")
        check(repo2.sha() == new_tasks[0]["candidate_sha"], "rebuilt follower landed")
        check(not repo2.exists_at("main", "src/a.js"), "failed A absent")
        check(repo2.exists_at("main", "src/b.js"), "B present")


# --------------------------------------------------------------------------- #
# Scenario 12: crash between the update-ref landing and JSON persistence
# --------------------------------------------------------------------------- #


def _settings_for(d: Path, **overrides):
    kwargs = dict(
        repo_path=d / "repo",
        state_path=d / "state" / "queue-state.json",
        watch_interval=0.0,
    )
    kwargs.update(overrides)
    return Settings(**kwargs)


def _crash_on_persist(queue: MergeQueue) -> None:
    """Make the next state persistence raise, as a crash after update-ref."""
    original = queue._persist_locked  # type: ignore[attr-defined]

    def boom() -> None:
        # Restore first so the *following* request (after the simulated
        # restart with a fresh instance) can persist normally.
        queue._persist_locked = original  # type: ignore[attr-defined]
        raise RuntimeError("simulated crash after main moved, before persist")

    queue._persist_locked = boom  # type: ignore[attr-defined]


def test_recover_interrupted_landing_both_entries() -> None:
    section("T12a restart: both landed before crash -> merged, no retest, re-report ok")
    d, repo = make_stack("mq-t12a-")
    sha_a = repo.branch_commit("feature-a", {"src/a.js": "A\n"})
    sha_b = repo.branch_commit("feature-b", {"src/b.js": "B\n"})
    settings = _settings_for(d)

    q1 = MergeQueue(settings)
    q1.enqueue(sha_a)
    q1.enqueue(sha_b)
    tasks = q1.ci_tasks()
    t1, t2 = tasks[0], tasks[1]
    # Follower green first, then head green -> both land in one transition.
    q1.submit_report(t2["test_id"], t2["candidate_sha"], "success")
    _crash_on_persist(q1)
    try:
        q1.submit_report(t1["test_id"], t1["candidate_sha"], "success")
        raise AssertionError("simulated crash should have propagated")
    except RuntimeError:
        pass

    # main durably moved to the follower candidate; JSON still says "testing".
    check(repo.sha() == t2["candidate_sha"], "main already at landed candidate")

    q2 = MergeQueue(settings)  # constructor sync runs recovery
    snap = q2.snapshot()
    check(snap["active_count"] == 0, "no active entries left after recovery")
    check(snap["known_main_sha"] == t2["candidate_sha"],
          "known_main catches up to actual main")
    by_id = {e["entry_id"]: e for e in snap["history"]}
    for tid, task in (("E0001", t1), ("E0002", t2)):
        entry = by_id[tid]
        check(entry["status"] == "merged", f"{tid} recorded as merged")
        check(entry["current_test_id"] == task["test_id"],
              f"{tid} keeps original test id")
        check(entry["landed_sha"] == task["candidate_sha"],
              f"{tid} keeps original candidate SHA in history")
        check(
            any(c["test_id"] == task["test_id"] for c in entry["candidates"])
            and len(entry["candidates"]) == 1,
            f"{tid} has exactly the original candidate attempt (no retest)",
        )
    check(q2.ci_tasks() == [], "no re-test tasks are issued")

    # CI retries the original reports: accepted idempotently, main not moved.
    for task in (t1, t2):
        out = q2.submit_report(task["test_id"], task["candidate_sha"], "success")
        check(out["duplicate"] is True and out["accepted"] is True,
              f"re-report {task['test_id']} succeeds as duplicate")
    check(repo.sha() == t2["candidate_sha"], "main unchanged by retried reports")

    # A contradictory red retry against the already-merged entry is refused.
    try:
        q2.submit_report(t1["test_id"], t1["candidate_sha"], "failure")
        raised = False
    except ConflictError as exc:
        raised = exc.code == "result_already_recorded"
    check(raised, "conflicting failure re-report -> result_already_recorded")


def test_recover_interrupted_landing_head_only() -> None:
    section("T12b restart: only head landed; follower keeps id/candidate/report")
    d, repo = make_stack("mq-t12b-")
    sha_a = repo.branch_commit("feature-a", {"src/a.js": "A\n"})
    sha_b = repo.branch_commit("feature-b", {"src/b.js": "B\n"})
    settings = _settings_for(d)

    # --- variant 1: follower had not reported yet (still testing) ----------
    q1 = MergeQueue(settings)
    q1.enqueue(sha_a)
    q1.enqueue(sha_b)
    t1, t2 = q1.ci_tasks()
    _crash_on_persist(q1)
    try:
        q1.submit_report(t1["test_id"], t1["candidate_sha"], "success")
        raise AssertionError("simulated crash should have propagated")
    except RuntimeError:
        pass
    check(repo.sha() == t1["candidate_sha"], "head landed before the crash")

    q2 = MergeQueue(settings)
    snap = q2.snapshot()
    check(snap["active_count"] == 1, "follower remains active")
    follower = snap["entries"][0]
    check(follower["entry_id"] == "E0002", "the original follower survives")
    check(follower["current_test_id"] == t2["test_id"],
          "follower keeps the original test id")
    check(follower["candidates"][0]["candidate_sha"] == t2["candidate_sha"],
          "follower keeps the original candidate SHA")
    head = next(e for e in snap["history"] if e["entry_id"] == "E0001")
    check(head["status"] == "merged"
          and head["landed_sha"] == t1["candidate_sha"],
          "head recorded merged with its original candidate")
    live = q2.ci_tasks()
    check(len(live) == 1 and live[0]["test_id"] == t2["test_id"]
          and live[0]["candidate_sha"] == t2["candidate_sha"],
          "same (test_id, candidate_sha) pair still offered to CI")

    out = q2.submit_report(t2["test_id"], t2["candidate_sha"], "success")
    check(any(a.startswith("merged:E0002") for a in out["actions"]),
          "follower can still go green and land")
    check(repo.sha() == t2["candidate_sha"], "main reaches the follower candidate")

    # --- variant 2: follower had already reported green (passed_waiting) ---
    d2, repo2 = make_stack("mq-t12b2-")
    a2 = repo2.branch_commit("feature-a", {"src/a.js": "A\n"})
    b2 = repo2.branch_commit("feature-b", {"src/b.js": "B\n"})
    st2 = _settings_for(d2)
    q3 = MergeQueue(st2)
    q3.enqueue(a2)
    q3.enqueue(b2)
    u1, u2 = q3.ci_tasks()
    q3.submit_report(u2["test_id"], u2["candidate_sha"], "success")
    # Crash window where only the head CAS ran: move main to the head
    # candidate with the same atomic old-value guard the engine uses, while
    # the persisted JSON still holds both entries as active.
    gr2 = GitRepo(d2 / "repo")
    check(gr2.compare_and_swap_main(u1["candidate_sha"], u1["base_sha"]) is True,
          "head landing CAS applied directly to simulate the crash point")
    check(repo2.sha() == u1["candidate_sha"], "only head landed; follower pending")

    q4 = MergeQueue(st2)
    snap = q4.snapshot()
    check(snap["active_count"] == 0, "green follower is adopted at restart")
    by_id = {e["entry_id"]: e for e in snap["history"]}
    head = by_id["E0001"]
    follower = by_id["E0002"]
    check(head["status"] == "merged"
          and head["landed_sha"] == u1["candidate_sha"]
          and head["current_test_id"] == u1["test_id"],
          "head recovered as merged with its original pair")
    check(follower["status"] == "merged"
          and follower["landed_sha"] == u2["candidate_sha"]
          and follower["current_test_id"] == u2["test_id"],
          "stored green continues landing the ORIGINAL candidate, no new test id")
    check(len(follower["candidates"]) == 1,
          "follower never rebuilt: exactly one candidate attempt")
    check(repo2.sha() == u2["candidate_sha"],
          "main advanced exactly to the previously tested candidate")
    out = q4.submit_report(u2["test_id"], u2["candidate_sha"], "success")
    check(out["duplicate"] is True,
          "re-report of the adopted original pair stays idempotent")
    check(repo2.sha() == u2["candidate_sha"], "main unchanged after re-report")


def test_restart_without_main_move_retries_original_report() -> None:
    section("T12c restart before any landing: same baseline reuses original pair")
    d, repo = make_stack("mq-t12c-")
    sha_a = repo.branch_commit("feature-a", {"src/a.js": "A\n"})
    sha_b = repo.branch_commit("feature-b", {"src/b.js": "B\n"})
    base = repo.sha()
    settings = _settings_for(d)

    q1 = MergeQueue(settings)
    q1.enqueue(sha_a)
    q1.enqueue(sha_b)
    t1, t2 = q1.ci_tasks()
    q1.submit_report(t2["test_id"], t2["candidate_sha"], "success")
    # Process exits here: main was never advanced and the baseline is intact.

    q2 = MergeQueue(settings)
    tasks = q2.ci_tasks()
    ids = {t["test_id"] for t in tasks}
    check(ids == {t1["test_id"], t2["test_id"]},
          "no new test ids minted when main never moved")
    check(repo.sha() == base, "main still at the original baseline")
    out = q2.submit_report(t1["test_id"], t1["candidate_sha"], "success")
    check(any(a.startswith("merged:E0001") for a in out["actions"])
          and any(a.startswith("merged:E0002") for a in out["actions"]),
          "entries become merged only once the real CAS landing succeeds")
    check(repo.sha() == t2["candidate_sha"],
          "main reaches the originally tested candidates")


def test_external_commit_still_rebuilds_after_crash() -> None:
    section("T12d unrelated external main move still rebuilds, external commit kept")
    d, repo = make_stack("mq-t12d-")
    sha_a = repo.branch_commit("feature-a", {"src/a.js": "A\n"})
    sha_b = repo.branch_commit("feature-b", {"src/b.js": "B\n"})
    settings = _settings_for(d)

    q1 = MergeQueue(settings)
    q1.enqueue(sha_a)
    q1.enqueue(sha_b)
    old = {t["test_id"]: t["candidate_sha"] for t in q1.ci_tasks()}

    # External actor lands a commit that is NOT one of the queued candidates.
    x = repo.external_commit("src/x.js", "X\n", msg="external unrelated advance")

    q2 = MergeQueue(settings)  # restart while main points at the external commit
    snap = q2.snapshot()
    check(snap["known_main_sha"] == x, "known main follows the external commit")
    check(repo.sha() == x, "the external commit is never overwritten")
    new_tasks = q2.ci_tasks()
    check(all(t["test_id"] not in old for t in new_tasks),
          "fresh test ids minted for the rebuilt chain")
    check(all(t["base_sha"] == x for t in new_tasks[:1]),
          "rebuilt candidates are based on the external tip X")
    old_id, old_sha = next(iter(old.items()))
    try:
        q2.submit_report(old_id, old_sha, "success")
        raised = False
    except ConflictError as exc:
        raised = exc.code == "stale_candidate"
    check(raised, "report for the pre-crash pair is stale after rebuild")
    check(repo.sha() == x, "rebuild alone never moves main")


def test_head_only_recovery_with_conflicting_or_red_follower() -> None:
    section("T12e head-only crash recovery: waiting_head / red follower resolved")
    from app.gitrepo import GitRepo as _GR

    # Follower was waiting_head (speculative conflict, no candidate of its own).
    d, repo = make_stack("mq-t12e1-")
    sha_a = repo.branch_commit(
        "feature-a", {"src/shared.txt": "alpha\nA-LINE\ngamma\n"}
    )
    sha_b = repo.branch_commit(
        "feature-b", {"src/shared.txt": "alpha\nB-LINE\ngamma\n"}
    )
    settings = _settings_for(d)
    q1 = MergeQueue(settings)
    q1.enqueue(sha_a)
    q1.enqueue(sha_b)
    t1 = q1.ci_tasks()[0]
    check(q1.snapshot()["entries"][1]["status"] == "waiting_head",
          "follower starts waiting_head")
    _GR(d / "repo").compare_and_swap_main(t1["candidate_sha"], t1["base_sha"])

    q2 = MergeQueue(settings)
    snap = q2.snapshot()
    by_id = {e["entry_id"]: e for e in snap["entries"] + snap["history"]}
    check(by_id["E0001"]["status"] == "merged"
          and by_id["E0001"]["current_test_id"] == t1["test_id"],
          "head recovered merged with its original pair")
    check(by_id["E0002"]["status"] == "rejected_conflict",
          "conflicting follower now rejected against the landed head")
    check(repo.sha() == t1["candidate_sha"], "main stays at the head candidate")

    # Follower had reported red before the head-only crash.
    d2, repo2 = make_stack("mq-t12e2-")
    a2 = repo2.branch_commit("feature-a", {"src/a.js": "A\n"})
    b2 = repo2.branch_commit("feature-b", {"src/b.js": "B\n"})
    st2 = _settings_for(d2)
    q3 = MergeQueue(st2)
    q3.enqueue(a2)
    q3.enqueue(b2)
    u1, u2 = q3.ci_tasks()
    q3.submit_report(u2["test_id"], u2["candidate_sha"], "failure")
    _GR(d2 / "repo").compare_and_swap_main(u1["candidate_sha"], u1["base_sha"])

    q4 = MergeQueue(st2)
    snap = q4.snapshot()
    by_id = {e["entry_id"]: e for e in snap["entries"] + snap["history"]}
    check(by_id["E0001"]["status"] == "merged"
          and by_id["E0001"]["current_test_id"] == u1["test_id"],
          "head recovered merged; original test id retained")
    check(by_id["E0002"]["status"] == "rejected_ci",
          "stored red report adopted after restart -> rejected_ci")
    check(repo2.sha() == u1["candidate_sha"], "red follower never lands")
    out = q4.submit_report(u1["test_id"], u1["candidate_sha"], "success")
    check(out["duplicate"] is True, "original head report remains idempotent")


def main() -> int:
    tests = [
        test_happy_path_early_follower_pass,
        test_head_failure_rebuilds_follower,
        test_external_move_head_conflict,
        test_follower_conflict_wait_then_head_fails,
        test_follower_conflict_head_passes_then_rejected,
        test_external_move_rebuilds_chain_and_pair_validation,
        test_capacity_and_validation,
        test_persistence_and_restart,
        test_cas_baseline_primitive,
        test_missing_repo_health,
        test_early_follower_failure_adoption,
        test_recover_interrupted_landing_both_entries,
        test_recover_interrupted_landing_head_only,
        test_restart_without_main_move_retries_original_report,
        test_external_commit_still_rebuilds_after_crash,
        test_head_only_recovery_with_conflicting_or_red_follower,
    ]
    for test in tests:
        try:
            test()
        except Exception:  # noqa: BLE001
            print(f"\n!! FAILED: {test.__name__}")
            traceback.print_exc()
            return 1
    print(f"\nALL SELF-TESTS PASSED ({PASS} assertions across {len(tests)} scenarios)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
