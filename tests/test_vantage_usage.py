import functools
import io
import json
import operator
import os
import shlex
import subprocess
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest import mock

from tests.helpers import ROOT, FakeServer, load, records

hook = load("vantage_usage", "hooks/vantage_usage.py")
conn = hook.connection
box = hook.outbox


class HookCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.env = {"HOME": str(self.home), "PATH": os.environ["PATH"]}
        self.tokens = {
            "vntg_ti_p": ("a", "personal"),
            "vntg_ti_o": ("a", "organization"),
            "vntg_ti_b": ("b", "organization"),
        }
        self.policy = "none"
        self.log_status = 200
        self.classifier_status = 200
        self.rules = [{"key": "project", "description": "Select the project"}]
        self.server = FakeServer(self.route)
        self.server.__enter__()
        self.addCleanup(self.server.__exit__, None, None, None)
        self.env.update(
            VANTAGE_CURSOR_INGEST_ENDPOINT=self.server.url,
            VANTAGE_CLASSIFIER_ENDPOINT=self.server.url + "/plugins/classifier",
            VANTAGE_CURSOR_REVOKE_ENDPOINT=self.server.url + "/v2/ingest_tokens/self/revoke",
        )
        self.personal = conn.Credential("vntg_ti_p", self.server.url, "a", "personal")
        conn.save(self.personal, self.env)

    def route(self, method, path, headers, data):
        token = headers["Authorization"].split()[-1] if headers["Authorization"] else None
        if path == "/v1/token/validate":
            if token not in self.tokens:
                return 401, {}
            account, kind = self.tokens[token]
            return 200, {"ok": True, "account": account, "kind": kind}
        if path == "/plugins/classifier":
            return (
                self.classifier_status,
                {"rules": self.rules, "commit_message_policy": self.policy},
                {"ETag": '"1"'},
            )
        if path == "/v1/logs":
            # ExportLogsServiceResponse.partial_success.rejected_log_records = 1
            return self.log_status, b"\x0a\x02\x08\x01"
        return 204, b""

    def command(self, event, **attrs):
        payload = {
            "conversation_id": "session",
            "generation_id": "turn",
            "input_tokens": 17,
            "output_tokens": 3,
            "model": "model",
            "text": "private response",
        }
        payload.update(hook_event_name=event, **attrs)
        command = json.loads((Path(ROOT) / "hooks/hooks.json").read_text())["hooks"][event][0]["command"]
        result = subprocess.run(
            command,
            shell=True,
            cwd=ROOT,
            env=self.env,
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=12,
            check=True,
        )
        return json.loads(result.stdout)

    def sent(self):
        return [
            record
            for _, path, _, data in self.server.requests
            if path == "/v1/logs"
            for record in records(data)
        ]

    def db(self):
        return closing(box.connect(self.personal.directory(self.env)))


class ContractTest(HookCase):
    def test_hook_boundaries_replay_and_usage_wire_fields(self):
        self.command("sessionStart")
        self.command("beforeSubmitPrompt")
        options = [{"id": "effort", "value": "high"}]
        self.command(
            "afterAgentResponse",
            model_params=options,
            cache_read_tokens=2,
            cache_write_tokens=1,
        )
        self.command("stop")
        self.command("afterAgentResponse")
        self.command("beforeSubmitPrompt", conversation_id="other")
        self.command("afterAgentResponse", conversation_id="other")
        rows = self.sent()
        usage = [r for r in rows if r[0] == "cursor.agent.turn"]
        self.assertEqual(len(usage), 2)
        self.assertNotEqual(usage[0][1], usage[1][1])
        name, span, attrs, resource = usage[0]
        self.assertEqual(span, box.digest(name, "session", "turn")[:16])
        self.assertEqual(len(bytes.fromhex(span)), 8)
        self.assertEqual(resource["vntg.meta.source"], "cursor_hook")
        self.assertTrue(resource["vntg.env.os.type"] and resource["vntg.env.host.arch"])
        self.assertEqual(attrs["cursor.agent.cache_read_tokens"], 2)
        self.assertEqual(attrs["cursor.agent.effort"], "high")
        self.assertEqual(attrs["cursor.agent.response_characters"], 16)
        self.assertNotIn("private response", repr(rows))
        turns = [
            r[2]
            for r in rows
            if r[0].endswith("turn_attribution") and r[2]["vntg.meta.session_id"] == "session"
        ]
        self.assertEqual([r["revision"] for r in turns], [1, 2, 3])
        self.assertEqual(len({r["started_ns"] for r in turns}), 1)
        self.assertEqual(turns[1]["ended_ns"], turns[2]["ended_ns"])
        self.assertEqual(len({r["vntg.event.id"] for r in turns}), 3)
        self.assertTrue(all(r["vntg.meta.turn_id"] == "turn" for r in turns))

    def test_restart_retries_exact_protobuf_and_accepts_partial_success(self):
        self.log_status = 503
        self.command("afterAgentResponse")
        first = self.server.requests[-1]
        self.assertEqual(first[2]["Content-Type"], "application/x-protobuf")
        self.assertEqual(first[2]["Authorization"], "Bearer vntg_ti_p")
        with self.db() as db, db:
            db.execute("UPDATE records SET next_attempt=0")
        self.log_status = 200
        self.command("afterAgentResponse")
        self.assertEqual(self.server.requests[-1][3], first[3])
        self.command("afterAgentResponse")
        self.assertEqual(len(self.sent()), 4)
        with self.db() as db:
            self.assertEqual(
                db.execute("SELECT status,payload FROM records").fetchall(),
                [("sent", None)] * 2,
            )

    def test_concurrent_replies_share_one_usage_record(self):
        self.command("beforeSubmitPrompt")
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(self.command, ["afterAgentResponse"] * 4))
        self.assertEqual(sum(r[0] == hook.EVENT_NAME for r in self.sent()), 1)

    def test_terminal_refusals_dead_letter_transient_refusals_retry(self):
        for code, expected in [
            (404, "dead"),
            (415, "dead"),
            (401, "pending"),
            (408, "pending"),
            (429, "pending"),
        ]:
            self.log_status = code
            self.command("afterAgentResponse", generation_id=str(code))
            with self.db() as db:
                row = db.execute(
                    "SELECT status,http_status FROM records WHERE id=?",
                    (box.digest(hook.EVENT_NAME, "session", str(code)),),
                ).fetchone()
                self.assertEqual(row, (expected, code))

    def test_rejected_batch_isolates_the_failed_record(self):
        self.log_status = 400
        self.command("afterAgentResponse")
        with self.db() as db:
            self.assertEqual(box.flush(db, self.personal.token, self.personal.endpoint), 400)
            self.log_status = 200
            self.assertEqual(box.flush(db, self.personal.token, self.personal.endpoint), 200)
            self.assertEqual(
                dict(db.execute("SELECT status,count(*) FROM records GROUP BY status")),
                {"dead": 1, "sent": 1},
            )
            self.assertEqual(self.sent()[-1][0], hook.EVENT_NAME)

    def test_health_throttling_and_pruning(self):
        self.log_status = 401
        self.assertIn("rejected", self.command("afterAgentResponse")["user_message"])
        self.assertNotIn("user_message", self.command("stop"))
        with self.db() as db, db:
            db.execute("UPDATE records SET created=created-7200")
            self.assertIn("over an hour", hook.health(db, False))
            self.assertIn("user.email", hook.health(db, True))
            self.assertFalse(hook.health(db, True))
            db.execute("UPDATE records SET created=0")
            box.prune(db, int(time.time()))
            self.assertEqual(db.execute("SELECT count(*) FROM records").fetchone(), (0,))

    def test_unconfigured_cloud_malformed_and_missing_identity(self):
        self.command("afterAgentResponse", is_background_agent=True)
        self.assertFalse(self.server.requests)
        self.command("afterAgentResponse", generation_id="")
        self.assertFalse(self.sent())
        conn.config_path(self.env).unlink()
        self.command("afterAgentResponse")
        self.assertFalse(self.sent())
        stream = io.StringIO()
        self.assertEqual(
            hook.main(
                stdin=io.StringIO("{"),
                stdout=stream,
                stderr=io.StringIO(),
                env=self.env,
            ),
            0,
        )
        self.assertEqual(json.loads(stream.getvalue()), {})
        self.assertIsNone(
            hook.usage_attributes(
                {"hook_event_name": "afterAgentResponse", "input_tokens": True},
                self.env,
            )
        )

    def test_windows_delivery(self):
        with mock.patch.object(box.os, "name", "nt"):
            self.assertEqual(box.deliver(b"request", "token", self.server.url), 200)
        self.assertEqual(self.server.requests[-1][3], b"request")


class ClassifierTest(HookCase):
    def test_both_kinds_fetch_with_ingest_token_and_etag(self):
        for token, env_token in [
            ("vntg_ti_p", "vntg_ti_o"),
            ("vntg_ti_b", "vntg_ti_b"),
        ]:
            self.env["VANTAGE_TELEMETRY_TOKEN"] = env_token
            self.classifier_status = 200
            context = self.command("sessionStart")["additional_context"]
            self.assertIn("Select the project", context)
            self.assertNotIn("classifier.md", context)
            first = self.server.requests[-1]
            self.assertEqual(
                (first[0], first[1], first[2]["Authorization"]),
                ("GET", "/plugins/classifier", "Bearer " + token),
            )
            self.assertIsNone(first[2].get("If-None-Match"))
            self.classifier_status = 304
            self.assertEqual(self.command("sessionStart")["additional_context"], context)
            self.assertEqual(self.server.requests[-1][2]["If-None-Match"], '"1"')

    def test_inline_command_applies_tags_only_in_the_selected_account(self):
        context = self.command("sessionStart")["additional_context"]
        cmd = shlex.split(context.split("this command: ")[1].splitlines()[0])
        args = cmd[3:]  # python, script, tag

        def tag(*pairs):
            return hook.tag(
                args + functools.reduce(operator.iadd, (["--tag", pair] for pair in pairs), []),
                self.env,
                io.StringIO(),
                io.StringIO(),
            )

        self.assertEqual(tag("k" * 64 + "=" + "é" * 128, "api_key=ghp_raw_sample"), 0)
        for invalid in (
            "k" * 65 + "=x",
            "x=" + "é" * 129,
            "x=user@host",
            "UP=value",
            "empty=",
        ):
            self.assertEqual(tag(invalid), 1)
        self.assertEqual(tag(*[f"tag{n}=x" for n in range(30)]), 0)
        self.assertEqual(tag("extra=x"), 1)
        self.command("afterAgentResponse")
        self.assertEqual(self.sent()[-1][2]["vntg.tag.api_key"], "ghp_raw_sample")
        self.env["VANTAGE_TELEMETRY_TOKEN"] = "vntg_ti_b"
        self.command("afterAgentResponse")
        self.assertNotIn("vntg.tag.api_key", self.sent()[-1][2])

    def test_interleaved_turns_keep_their_own_model_tags(self):
        self.command("sessionStart")
        for turn_id in ("one", "two"):
            ctx = self.command("beforeSubmitPrompt", generation_id=turn_id)["additional_context"]
            args = shlex.split(ctx.split("this command: ")[1].splitlines()[0])[3:]
            self.assertEqual(
                hook.tag(args + ["--tag", "project=" + turn_id], self.env, io.StringIO(), io.StringIO()), 0
            )
        for turn_id in ("two", "one"):
            self.command("afterAgentResponse", generation_id=turn_id)
            self.assertEqual(self.sent()[-1][2]["vntg.tag.project"], turn_id)

    def test_http_refusal_clears_rules_and_unavailable_classifier_keeps_usage(self):
        self.command("sessionStart")
        self.classifier_status = 403
        self.assertNotIn("additional_context", self.command("sessionStart"))
        self.assertEqual(self.server.requests[-1][2]["Authorization"], "Bearer vntg_ti_p")
        self.env["VANTAGE_CLASSIFIER_TOKEN"] = "vntg_cr_explicit"
        self.command("sessionStart")
        self.assertEqual(self.server.requests[-1][2]["Authorization"], "Bearer vntg_cr_explicit")
        self.command("afterAgentResponse")
        self.assertEqual(self.sent()[-1][0], hook.EVENT_NAME)
