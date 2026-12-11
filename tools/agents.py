#!/usr/bin/env python3
"""Shows what each AI agent is doing in this repository, and announces new tasks.

    python tools/agents.py status
    python tools/agents.py start <claude|antigravity> <task-name> "What I'm going to do" [--files PATH ...]

Everything comes from git: a pushed branch called <agent>/<task> is the claim on a task.
The rules are in AGENTS.md.  Needs only Python 3.9+ and git.
"""

import argparse
import re
import subprocess
import sys

AGENTS = ("claude", "antigravity")
MAIN = "origin/main"


def git(*args: str, check: bool = True, cwd: "str | None" = None) -> str:
    r = subprocess.run(["git", "-c", "core.quotepath=off", *args], cwd=cwd, capture_output=True,
                       text=True, encoding="utf-8", errors="replace")
    if check and r.returncode:
        sys.exit(f"git {' '.join(args)} failed:\n{r.stderr.strip()}")
    return r.stdout.rstrip("\n") if r.returncode == 0 else ""


def fetch() -> bool:
    r = subprocess.run(["git", "fetch", "--prune", "--quiet", "origin"], capture_output=True, text=True)
    return r.returncode == 0


def worktrees() -> "list[dict]":
    out = []
    for block in git("worktree", "list", "--porcelain").split("\n\n"):
        info = dict(line.partition(" ")[::2] for line in block.splitlines())
        if "worktree" not in info or "prunable" in info:
            continue
        changed = []
        entries = git("status", "--porcelain", "-z", "--untracked-files=all", cwd=info["worktree"]).split("\0")
        i = 0
        while i < len(entries):
            e = entries[i]
            if e:
                changed.append(e[3:])
                if "R" in e[:2] or "C" in e[:2]:  # the next entry is the old name
                    i += 1
                    if i < len(entries) and "R" in e[:2]:
                        changed.append(entries[i])
            i += 1
        out.append({"path": info["worktree"], "branch": info.get("branch", "").replace("refs/heads/", ""),
                    "changed": changed})
    return out


def active_branches() -> "list[dict]":
    """Local and pushed branches with commits that aren't in main yet."""
    refs = {}
    fmt = "%(refname)%09%(upstream:track)"
    for line in git("for-each-ref", f"--format={fmt}", "refs/heads", "refs/remotes/origin").splitlines():
        ref, _, track = line.partition("\t")
        local = ref.startswith("refs/heads/")
        name = ref.split("/", 2 if local else 3)[-1]
        # "gone": it was pushed and later deleted on GitHub, which is what happens after a merge
        if name in ("main", "HEAD") or (local and "gone" in track):
            continue
        refs.setdefault(name, {})["local" if local else "remote"] = ref
    out = []
    for name, r in sorted(refs.items()):
        ref = r.get("local") or r["remote"]
        if "local" in r and "remote" in r and not git("rev-list", f"{r['remote']}..{r['local']}"):
            ref = r["remote"]  # the pushed branch has everything (or is newer)
        commits = git("log", "--reverse", "--format=%H", f"{MAIN}..{ref}").splitlines()
        if not commits:
            continue
        body = git("log", "-1", "--format=%B", commits[0])
        planned = re.search(r"^Files: (.+)$", body, re.M)
        out.append({
            "name": name,
            "agent": name.split("/")[0] if "/" in name else "?",
            "task": re.sub(r"^Start: ", "", body.splitlines()[0]) if body else "",
            "commits": len(commits),
            "last": git("log", "-1", "--format=%cr: %s", ref),
            "files": git("diff", "--name-only", f"{MAIN}...{ref}").splitlines(),
            "planned": [p.strip() for p in planned.group(1).split(",")] if planned else [],
            "unpushed": "remote" not in r or bool(git("rev-list", f"{r['remote']}..{ref}")),
        })
    return out


def overlaps(a: str, b: str) -> bool:
    a, b = a.replace("\\", "/").strip("/"), b.replace("\\", "/").strip("/")
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def shorten(items: "list[str]", limit: int = 8) -> str:
    return ", ".join(items[:limit]) + (f" and {len(items) - limit} more" if len(items) > limit else "")


def collisions(branches: "list[dict]", trees: "list[dict]") -> "list[str]":
    work = {b["name"]: set(b["files"]) | set(b["planned"]) for b in branches}
    for t in trees:
        if t["changed"]:
            work.setdefault(t["branch"] or t["path"], set()).update(t["changed"])
    names, out = sorted(work), []
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            both = sorted({max(x, y, key=len) for x in work[a] for y in work[b] if overlaps(x, y)})
            if both:
                out.append(f"{a}  <->  {b}: {shorten(both)}")
    return out


def status() -> None:
    if not fetch():
        print("! GitHub is not reachable: this shows only what this computer knows.\n")
    branches, trees = active_branches(), worktrees()

    print("IN PROGRESS")
    if not branches:
        print("  nothing")
    for b in branches:
        print(f"  [{b['agent']}] {b['name']}" + ("   (not fully pushed)" if b["unpushed"] else ""))
        print(f"      task:  {b['task']}")
        print(f"      last:  {b['last']}  ({b['commits']} commit{'' if b['commits'] == 1 else 's'})")
        if b["files"]:
            print(f"      files: {shorten(b['files'])}")
        elif b["planned"]:
            print(f"      plans: {shorten(b['planned'])}")

    print("\nFOLDERS ON THIS COMPUTER")
    for t in trees:
        print(f"  {t['path']}  ({t['branch'] or 'no branch'})")
        if t["changed"]:
            print(f"      uncommitted: {shorten(t['changed'])}")

    print("\nPOSSIBLE COLLISIONS")
    print("\n".join(f"  {c}" for c in collisions(branches, trees)) or "  none")

    print("\nRECENTLY FINISHED (main)")
    fmt = "%h%x1f%cr%x1f%s%x1f%(trailers:key=Agent,valueonly,separator=%x2C)"
    for line in git("log", "--no-merges", "-10", f"--format={fmt}", MAIN).splitlines():
        sha, when, subject, agent = line.split("\x1f")
        if not subject.startswith("Start: "):
            print(f"  {sha}  [{agent or '?'}] {subject}  ({when})")


def start(agent: str, task: str, summary: str, files: "list[str]", trailers: "list[str]") -> None:
    task = re.sub(r"[^a-z0-9]+", "-", task.lower()).strip("-")
    if not task:
        sys.exit("The task name needs some letters or digits.")
    if git("status", "--porcelain"):
        sys.exit("This folder has uncommitted changes. Commit them, or ask the user whose they are.")
    if not fetch():
        sys.exit("GitHub is not reachable, so the other agent's work can't be checked.")
    branches = active_branches()
    for b in branches:
        if b["name"].split("/")[-1] == task:
            sys.exit(f"'{task}' is already taken by {b['name']}: {b['task']}")
    branch = f"{agent}/{task}"
    if git("branch", "--list", branch):
        sys.exit(f"An old local branch {branch} exists. Choose another task name.")
    mine = {"name": branch, "files": [], "planned": files}
    clash = [c for c in collisions([*branches, mine], worktrees()) if branch in c]

    body = f"Start: {summary}\n\n" + (f"Files: {', '.join(files)}\n" if files else "") + f"Agent: {agent}\n"
    body += "".join(f"{t}\n" for t in trailers)
    git("switch", "--quiet", "--no-track", "-c", branch, MAIN)
    git("commit", "--quiet", "--allow-empty", "-m", body)
    git("push", "--quiet", "-u", "origin", branch)
    print(f"Announced: {branch} is pushed and checked out here.")
    if clash:
        print("! Another agent is working on the same files. Tell the user before you edit:")
        print("\n".join(f"  {c}" for c in clash))


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(description="See what each AI agent is doing (rules: AGENTS.md)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status", help="who is working on what")
    s = sub.add_parser("start", help="announce a task: creates and pushes <agent>/<task>")
    s.add_argument("agent", choices=AGENTS)
    s.add_argument("task", help="short name, e.g. flatpak-build")
    s.add_argument("summary", help="one sentence")
    s.add_argument("--files", nargs="+", default=[], help="files or folders you expect to change")
    s.add_argument("--trailer", action="append", default=[], help="extra last line for the commit message")
    a = p.parse_args()
    if a.cmd == "status":
        status()
    else:
        start(a.agent, a.task, a.summary, a.files, a.trailer)


if __name__ == "__main__":
    main()
