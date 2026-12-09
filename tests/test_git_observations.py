import json
import subprocess
import time
from unittest import mock

from tests.test_vantage_usage import HookCase, box, hook

git = hook.git_observations


class ObservationsTest(HookCase):
    def setUp(self):
        super().setUp()
        # Keep gh offline on hosts with GitHub credentials in the system keychain.
        gh = self.home / "gh"
        gh.write_text("#!/bin/sh\nexit 1\n")
        gh.chmod(0o755)
        self.env["PATH"] = str(self.home) + ":" + self.env["PATH"]
        self.repo = self.home / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", " Alice@EXAMPLE.com ")
        self.git("config", "user.name", " Alice Dev ")
        self.git("commit", "-q", "--allow-empty", "-m", "base")
        self.git("remote", "add", "origin", "git@code.internal:org/nested/repo.git")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        self.git("checkout", "-qb", "feature")
        (self.repo / "file").write_text("change")
        self.git("add", "file")
        self.git("commit", "-qm", "PLA-15 change", "-m", "raw body PLA-16\n\nRefs: PLA-17")
        self.sha = self.git("rev-parse", "HEAD")

    def git(self, *args):
        return subprocess.run(
            ["git", *args],
            cwd=self.repo,
            env=self.env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def observe(self, hook_name):
        return self.command(hook_name, workspace_roots=[str(self.repo)])

    def commits(self):
        return [
            r[2] for r in self.sent() if r[0] == "vntg.event.git_commit" and r[2]["commit_sha"] == self.sha
        ]

    def test_reflog_identity_and_reobservation(self):
        self.observe("beforeSubmitPrompt")
        reflog = [r[2] for r in self.sent() if r[0] == "vntg.event.git_reflog"]
        commit = next(r for r in reflog if r["action"] == "commit")
        self.assertEqual(commit["new_sha"], self.sha)
        self.assertTrue(commit["entry_ordinal"] and commit["entry_time"] and commit["old_sha"])
        self.assertEqual(commit["repository"], "code.internal/org/nested/repo")
        self.assertEqual(commit["vntg.meta.git_user_email"], "alice@example.com")
        self.assertEqual(commit["vntg.meta.git_user_name"], "alice dev")
        self.assertEqual(commit["vntg.meta.git_identity_source"], "local_git_config")
        self.assertNotIn("vntg.meta.github_login", commit)
        self.assertEqual(commit["observer_session_id"], "session")
        self.assertTrue(any(r["checkout_to"] == "feature" for r in reflog))
        first = self.commits()[0]
        self.assertTrue(first["patch_id"] and first["authored_at"] and first["observed_at"])
        self.assertEqual([first[k] for k in ("message", "subject", "trailers")], ["", "", []])
        self.assertEqual(first["head_distance"], [])
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.git("checkout", "-qb", "another")
        with self.db() as db, db:
            key = "commits:" + commit["worktree_id"]
            pending = box.get(db, key)
            pending[self.sha][1] -= 3600
            box.put(db, key, pending)
        self.observe("stop")
        second = self.commits()[1]
        self.assertTrue(second["on_remote_ref"] and second["in_default"])
        self.assertNotEqual(first["vntg.event.id"], second["vntg.event.id"])
        self.assertEqual(
            len({r[2]["vntg.event.id"] for r in self.sent() if r[0].endswith("git_reflog")}),
            len(reflog) + 1,
        )

    def test_commit_message_policies(self):
        self.policy = "tickets_only"
        self.observe("sessionStart")
        first = self.commits()[-1]
        self.assertEqual(first["message_mode"], "tickets_only")
        self.assertIn("PLA-16", first["subject"])
        self.assertNotIn("raw body", str(first))
        self.policy = "full"
        self.observe("sessionStart")
        second = self.commits()[-1]
        self.assertEqual(second["subject"], "PLA-15 change")
        self.assertIn("raw body PLA-16", second["message"])
        self.assertEqual(second["trailers"], ["Refs: PLA-17"])

    def test_pull_lookup_retries_and_skips_default(self):
        self.git("remote", "set-url", "origin", "https://github.com/org/repo.git")
        work = git.Workspace(str(self.repo), self.env)
        gh_calls = []
        real = work.run

        def run(argv, data=None):
            if argv[0] != "gh":
                return real(argv, data)
            gh_calls.append(argv)
            if argv[1] == "api":
                return b"confirmed-handle"
            return (
                None
                if len(gh_calls) == 2
                else json.dumps(
                    {
                        "title": "OPS-1",
                        "url": "https://github.com/org/repo/pull/1",
                        "number": 1,
                        "headRefOid": self.sha,
                    }
                ).encode()
            )

        with self.db() as db, db, mock.patch.object(work, "run", side_effect=run):
            first = work.facts(db, hook.DEFAULT_TICKET)
            self.assertEqual(first["github_login"], "confirmed-handle")
            self.assertNotIn("pr", first)
            self.assertNotIn("pr", work.facts(db, hook.DEFAULT_TICKET))
            with mock.patch.object(time, "time", return_value=time.time() + 61):
                success = work.facts(db, hook.DEFAULT_TICKET)
            self.assertEqual(success["pr"], "github.com/org/repo#1")
            self.assertEqual(success["ticket"], "OPS-1")
            observed = []
            work.commits(
                db,
                success,
                "none",
                hook.DEFAULT_TICKET,
                lambda *args: observed.append(args),
            )
            row = next(o[-1] for o in observed if o[-1]["commit_sha"] == self.sha)
            self.assertEqual((row["head_pr"], row["head_distance"]), (["github.com/org/repo#1"], [0]))
            self.git("checkout", "-q", "main")
            self.assertNotIn("pr", work.facts(db, hook.DEFAULT_TICKET))
            self.assertEqual(len(gh_calls), 3)

    def test_linked_worktree_and_any_host_paths(self):
        linked = self.home / "linked"
        self.git("worktree", "add", "-qb", "linked", str(linked))
        self.command("sessionStart", workspace_roots=[str(linked)])
        reflog = [r[2] for r in self.sent() if r[0].endswith("git_reflog")]
        self.assertTrue(reflog)
        self.assertNotEqual(reflog[0]["worktree_id"], box.digest(str(self.repo / ".git")))
        self.assertEqual(
            git.repository("https://USER:pass@GitLab.example:8443/a/b/c.git"),
            "gitlab.example:8443/a/b/c",
        )
        self.assertEqual(
            git.repository("ssh://git@Host.EXAMPLE:22/dev/repo.git"),
            "host.example/dev/repo",
        )
        self.assertEqual(git.repository("/local/repo"), "")

    def test_missing_git_email_notice_and_prefix_filter(self):
        self.git("config", "--unset", "user.email")
        self.assertIn("user.email", self.observe("beforeSubmitPrompt")["user_message"])
        self.assertNotIn("user_message", self.observe("stop"))
        pattern = hook.ticket_pattern({"VANTAGE_TICKET_PREFIXES": "OPS"}, {})
        self.assertIsNone(pattern.search("ENG-1"))
        self.assertEqual(pattern.search("OPS-9")[1], "OPS-9")
