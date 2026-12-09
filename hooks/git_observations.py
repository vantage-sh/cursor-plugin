"""Read the workspace and HEAD reflog used by this Cursor hook."""

import json
import os
import platform
import re
import subprocess
import time
import urllib.parse
import uuid
from datetime import datetime, timezone
from pathlib import Path

import outbox


def utc(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="microseconds")


def repository(remote):
    if not remote:
        return ""
    if "://" not in remote:
        match = re.fullmatch(r"(?:[^/@]+@)?([^/:]+):(.+)", remote)
        if not match:
            return ""
        remote = "ssh://" + match[1] + "/" + match[2]
    try:
        url = urllib.parse.urlsplit(remote)
        port = url.port
    except ValueError:
        return ""
    path = url.path.strip("/").removesuffix(".git")
    if not url.hostname or not path:
        return ""
    host = url.hostname
    if port and port != {"ssh": 22, "https": 443, "http": 80}.get(url.scheme):
        host += ":" + str(port)
    return host + "/" + path


class Workspace:
    def __init__(self, root, env):
        self.root = root
        self.env = {
            **env,
            "GIT_TERMINAL_PROMPT": "0",
            "GH_PROMPT_DISABLED": "1",
            "GIT_OPTIONAL_LOCKS": "0",
        }
        self.deadline = time.monotonic() + 3

    def run(self, args, data=None):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            return None
        try:
            proc = subprocess.run(
                args,
                cwd=self.root,
                env=self.env,
                input=data or b"",
                capture_output=True,
                check=False,
                timeout=min(1, remaining),
            )
            if proc.returncode == 0:
                return proc.stdout
        except (OSError, subprocess.TimeoutExpired):
            pass
        return None

    def git(self, *args):
        result = self.run(["git", *args])
        return result.decode("utf-8", "replace").strip() if result is not None else ""

    def facts(self, db, pattern):
        facts = {"os": platform.system().lower(), "arch": platform.machine().lower()}
        if not self.root or not os.path.isdir(self.root):
            return facts
        for name in ("email", "name"):
            value = self.git("config", "--get", "user." + name).strip().lower()
            if value:
                facts["git_user_" + name] = value
                facts["git_identity_source"] = "local_git_config"
        git_dir = self.git("rev-parse", "--absolute-git-dir")
        if not git_dir:
            return facts
        self.git_dir = Path(git_dir)
        repo = repository(self.git("remote", "get-url", "origin"))
        branch = self.git("symbolic-ref", "--quiet", "--short", "HEAD")
        default = self.git("symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD").removeprefix(
            "origin/"
        )
        if not default:
            default = self.git("config", "--get", "init.defaultBranch") or next(
                (
                    b
                    for b in ("main", "master")
                    if b == branch or self.git("rev-parse", "--verify", "refs/heads/" + b)
                ),
                "main",
            )
        head = self.git("rev-parse", "--verify", "HEAD")
        with db:
            db.execute(
                "INSERT INTO state VALUES ('device', ?, ?) ON CONFLICT(key) DO UPDATE SET updated=excluded.updated",
                (json.dumps(uuid.uuid4().hex), int(time.time())),
            )
            device = outbox.get(db, "device")
        facts.update(
            repository=repo,
            worktree_id=outbox.digest(device, str(self.git_dir.resolve())),
            branch=branch,
            default_branch=default,
            branch_is_default=branch == default,
            head_sha=head,
        )
        login = self.cached(
            db,
            "github_login",
            ["gh", "api", "--hostname", "github.com", "user", "--jq", ".login"],
        )
        if login:
            facts["github_login"] = login
        if repo.startswith("github.com/") and branch and branch != default:
            key = "pr:" + outbox.digest(repo, branch, head)
            raw = self.cached(
                db,
                key,
                [
                    "gh",
                    "pr",
                    "view",
                    branch,
                    "--repo",
                    repo,
                    "--json",
                    "url,title,number,headRefOid",
                ],
            )
            if raw:
                try:
                    pr = json.loads(raw)
                    facts.update(
                        pr=repo + "#" + str(int(pr["number"])),
                        github=pr["url"],
                        pr_head=pr["headRefOid"],
                    )
                    with db:
                        outbox.put(
                            db,
                            "pr-head:" + facts["worktree_id"] + ":" + facts["pr"],
                            facts["pr_head"],
                        )
                    title_ticket = pattern.search(pr["title"])
                    if title_ticket:
                        facts["ticket"] = title_ticket[1]
                except (KeyError, ValueError, TypeError):
                    pass
        branch_ticket = pattern.search(branch.upper())
        if branch_ticket:
            facts.setdefault("ticket", branch_ticket[1])
        return facts

    def cached(self, db, key, args):
        entry = outbox.get(db, key, {})
        if entry.get("expires", 0) > time.time():
            return entry["value"]
        output = self.run(args)
        value = output.decode("utf-8", "replace").strip() if output else ""
        with db:
            outbox.put(
                db,
                key,
                {"value": value, "expires": time.time() + (900 if value else 60)},
            )
        return value

    def reflog(self, db, facts, emit):
        marker = "first-head:" + facts["worktree_id"]
        if facts["branch"] and facts["head_sha"] and not outbox.get(db, marker):
            now = time.time_ns()
            emit(
                "git_reflog",
                outbox.digest(marker, facts["head_sha"], facts["branch"]),
                now,
                {
                    "entry_time": utc(now / 1e9),
                    "entry_ordinal": 0,
                    "action": "worktree_head",
                    "new_sha": facts["head_sha"],
                    "old_sha": "",
                    "checkout_to": facts["branch"],
                    "checkout_is_default": facts["branch_is_default"],
                },
            )
            outbox.put(db, marker, True)
        path = self.git_dir / "logs/HEAD"
        try:
            stream = path.open("rb")
        except OSError:
            return
        key = "reflog:" + facts["worktree_id"]
        cursor = outbox.get(db, key, {})
        with stream:
            stat = os.fstat(stream.fileno())
            offset, ordinal = cursor.get("offset", 0), cursor.get("ordinal", 0)
            if stat.st_ino != cursor.get("inode") or stat.st_size < offset:
                offset = ordinal = 0
            stream.seek(offset)
            candidates_key = "commits:" + facts["worktree_id"]
            candidates = outbox.get(db, candidates_key, {})
            for _ in range(512):
                raw = stream.readline()
                if not raw.endswith(b"\n"):
                    break
                ordinal += 1
                offset = stream.tell()
                header, _, detail = raw.decode("utf-8", "replace").rstrip("\n").partition("\t")
                columns = header.split()
                if len(columns) < 5 or not columns[-2].isdigit():
                    continue
                old, new = columns[:2]
                seconds = int(columns[-2])
                if seconds < time.time() - 14 * 86400:
                    continue
                action, _, message = detail.partition(": ")
                target = ""
                if action == "checkout":
                    target = message.rpartition(" to ")[2]
                elif action.lower() == "branch" and message.startswith("renamed "):
                    action = "branch: renamed"
                    target = message.rpartition(" to ")[2].removeprefix("refs/heads/")
                # Reflog action labels can include a commit subject after a colon.
                if not action:
                    continue
                if (
                    not facts["branch_is_default"]
                    and action.startswith(("commit", "cherry-pick", "rebase"))
                    and re.fullmatch("[a-f0-9]{40,64}", new)
                ):
                    candidates.setdefault(new, [seconds, 0, ""])
                attrs = {
                    "entry_time": utc(seconds),
                    "entry_ordinal": ordinal,
                    "action": action,
                    "new_sha": new,
                    "old_sha": old,
                    "checkout_to": target,
                    "checkout_is_default": target == facts["default_branch"],
                }
                emit(
                    "git_reflog",
                    outbox.digest(
                        "reflog",
                        facts["worktree_id"],
                        seconds,
                        action,
                        new,
                        old,
                        target,
                    ),
                    seconds * 10**9,
                    attrs,
                )
            outbox.put(db, candidates_key, candidates)
            outbox.put(db, key, {"inode": stat.st_ino, "offset": offset, "ordinal": ordinal})

    def commits(self, db, facts, policy, pattern, emit):
        if not facts.get("branch") or facts["branch_is_default"] or not facts["head_sha"]:
            return
        default = "refs/remotes/origin/" + facts["default_branch"]
        base = (
            default if self.git("rev-parse", "--verify", default) else "refs/heads/" + facts["default_branch"]
        )
        exclude = ["^" + base] if self.git("rev-parse", "--verify", base) else []
        recent = self.git("rev-list", "--since=14 days ago", "--max-count=256", "HEAD", *exclude).splitlines()
        key = "commits:" + facts["worktree_id"]
        now = int(time.time())
        pending = {sha: seen for sha, seen in outbox.get(db, key, {}).items() if seen[0] >= now - 14 * 86400}
        for sha in recent:
            pending.setdefault(sha, [now, 0, ""])
        prefix = "pr-head:" + facts["worktree_id"] + ":"
        heads = [
            (name[len(prefix) :], json.loads(value))
            for name, value in db.execute(
                "SELECT key,value FROM state WHERE key LIKE ? AND updated>=? ORDER BY key",
                (prefix + "%", now - 14 * 86400),
            )
        ]
        # Include previously seen commits after checkout, rebase or integration.
        for sha in sorted(pending, key=lambda item: pending[item][1])[:8]:
            if time.monotonic() >= self.deadline:
                break
            first, last, signature = pending[sha]
            context = outbox.digest(facts["head_sha"], heads, policy)
            if last > now - 3600 and signature == context:
                continue
            fmt = (
                "%at%x00%s%x00%(trailers:only,unfold)%x00%B" if policy in ("full", "tickets_only") else "%at"
            )
            raw = self.run(["git", "show", "-s", "--format=format:" + fmt, sha, "--"])
            details = (raw or b"").decode("utf-8", "replace").split("\0")
            if not details[0].isdigit():
                pending[sha][1] = now
                continue
            observed = time.time_ns()
            refs = self.git(
                "for-each-ref", "--contains", sha, "--format=%(refname)", "refs/remotes"
            ).splitlines()
            attrs = {
                "commit_sha": sha,
                "message_mode": policy,
                "authored_at": utc(int(details[0])),
                "observed_at": utc(observed / 1e9),
                "in_default": default in refs,
                "on_remote_ref": bool(refs),
                "head_pr": [],
                "head_distance": [],
                "subject": "",
                "trailers": [],
                "message": "",
                "patch_id": "",
            }
            if policy == "full" and len(details) == 4:
                attrs.update(
                    subject=details[1],
                    trailers=details[2].splitlines(),
                    message=details[3],
                )
            elif policy == "tickets_only" and len(details) == 4:
                attrs.update(
                    subject=" ".join(dict.fromkeys(pattern.findall(details[3]))),
                    trailers=pattern.findall(details[2]),
                    message="",
                )
            # git patch-id consumes the patch as a stream, including large binary changes.
            patch = self.patch_id(sha)
            if patch is None:
                break
            attrs["patch_id"] = patch
            for pr, head in heads:
                if not re.fullmatch("[0-9a-f]{40,64}", head):
                    continue
                if self.run(["git", "merge-base", "--is-ancestor", sha, head]) is not None:
                    distance = self.git("rev-list", "--count", sha + ".." + head)
                    if distance.isdigit():
                        attrs["head_pr"].append(pr)
                        attrs["head_distance"].append(int(distance))
            if time.monotonic() >= self.deadline:
                break
            event_id = outbox.digest(
                "commit",
                facts["worktree_id"],
                sha,
                observed // (3600 * 10**9),
                {k: v for k, v in attrs.items() if k != "observed_at"},
            )
            emit("git_commit", event_id, observed, attrs)
            pending[sha] = [first, now, context]
        outbox.put(db, key, pending)

    def patch_id(self, sha):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            return None
        with subprocess.Popen(
            ["git", "show", "--format=", "--no-ext-diff", "--no-textconv", sha],
            cwd=self.root,
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ) as show:
            try:
                proc = subprocess.run(
                    ["git", "patch-id", "--stable"],
                    stdin=show.stdout,
                    capture_output=True,
                    check=False,
                    cwd=self.root,
                    env=self.env,
                    timeout=remaining,
                )
                return (proc.stdout.decode().split() or [""])[0] if proc.returncode == 0 else None
            except subprocess.TimeoutExpired:
                return None
            finally:
                show.stdout.close()
                show.kill()
