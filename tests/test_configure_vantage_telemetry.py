import base64
import hashlib
import io
import json
import stat
import urllib.parse
from pathlib import Path
from unittest import mock

from tests.helpers import load
from tests.test_vantage_usage import HookCase, box, conn

setup = load("configure", "skills/setup-vantage-telemetry/scripts/configure_vantage_telemetry.py")


class SetupTest(HookCase):
    def test_sign_in_pkce_validation_and_shared_personal_file(self):
        conn.config_path(self.env).unlink()
        self.env.update(
            VANTAGE_CURSOR_AUTHORIZATION_ENDPOINT=self.server.url + "/authorize",
            VANTAGE_CURSOR_CLAIM_ENDPOINT=self.server.url + "/claim",
        )
        opened = []

        def wait(url, verifier):
            challenge = (
                base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
            )
            self.assertEqual(
                urllib.parse.parse_qs(urllib.parse.urlsplit(opened[0]).query)["code_challenge"],
                [challenge],
            )
            self.assertEqual(url, self.server.url + "/claim")
            return {"ingest_token": "vntg_ti_p"}

        self.assertEqual(
            setup.setup(self.env, io.StringIO(), open_browser=opened.append, wait=wait),
            0,
        )
        path = self.home / ".vantage/credentials.json"
        personal = json.loads(path.read_text())["personal"]
        self.assertGreater(personal.pop("since_ns"), 0)
        self.assertEqual(personal, self.personal._asdict())
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(self.server.requests[-1][1], "/v1/token/validate")
        self.assertEqual(setup.setup(self.env, io.StringIO(), open_browser=self.fail), 0)
        self.assertFalse(any(r[1] == "/plugins/classifier" for r in self.server.requests))

    def test_pending_denial_and_expired_sign_in(self):
        for final, result in [(201, "ok"), (400, "no longer valid"), (403, "denied")]:
            sequence = [
                (202, {}),
                (429, {}),
                (503, {}),
                (final, {"plaintext_token": "tok"}),
            ]
            with mock.patch.object(setup, "post_json", side_effect=sequence):
                if final == 201:
                    self.assertEqual(
                        setup.wait_for_setup_credentials("url", "v", sleep=lambda _: None),
                        {"ingest_token": "tok"},
                    )
                else:
                    with self.assertRaisesRegex(setup.SetupError, result):
                        setup.wait_for_setup_credentials("url", "v", sleep=lambda _: None)
        with (
            mock.patch.object(setup, "post_json", return_value=(202, {})),
            self.assertRaisesRegex(setup.SetupError, "Timed out"),
        ):
            setup.wait_for_setup_credentials("url", "v", timeout=1)

    def test_precedence_across_accounts_and_normalized_endpoints(self):
        self.env["VANTAGE_CURSOR_TEAM_TOKEN"] = "vntg_ti_o"
        self.env["VANTAGE_CURSOR_INGEST_TOKEN"] = "vntg_ti_b"
        self.assertEqual(conn.active(self.env), self.personal)
        self.env["VANTAGE_CURSOR_TEAM_TOKEN"] = "${VANTAGE_TELEMETRY_TOKEN}"
        self.assertEqual(conn.active(self.env).account, "b")
        self.env["VANTAGE_CURSOR_INGEST_ENDPOINT"] = self.server.url + "/v1/logs/"
        self.assertEqual(conn.active(self.env).endpoint, self.server.url)
        self.assertEqual(conn.normalize("https://EXAMPLE.com:443/test/"), "https://example.com/test")
        with self.assertRaises(ValueError):
            conn.normalize("http://remote.example.com")
        with self.assertRaises(setup.SetupError):
            setup.endpoints({"VANTAGE_CURSOR_CLAIM_ENDPOINT": "http://remote.example.com"})

    def test_managed_slot_requires_validated_organization_kind(self):
        self.env["VANTAGE_CURSOR_TEAM_TOKEN"] = "vntg_ti_p"
        conn.active(dict(self.env, VANTAGE_CURSOR_TEAM_TOKEN=""))
        with self.assertRaisesRegex(ValueError, "organization"):
            conn.active(self.env)

    def test_remove_flush_delete_then_self_revoke_and_preserve_other_settings(self):
        data = conn.read_config(self.env)
        conn.write_config({**data, "other": "keep"}, self.env)
        self.log_status = 503
        self.command("afterAgentResponse")
        self.log_status = 200
        observed = []
        actual = conn.request

        def request(*args, **kwargs):
            if args[0].endswith("/self/revoke"):
                observed.append(self.personal.directory(self.env).exists())
            return actual(*args, **kwargs)

        with mock.patch.object(conn, "request", side_effect=request):
            self.assertEqual(setup.remove(self.env, io.StringIO()), 0)
        self.assertEqual(observed, [False])
        self.assertEqual(
            [r[1] for r in self.server.requests][-2:],
            ["/v1/logs", "/v2/ingest_tokens/self/revoke"],
        )
        self.assertEqual(conn.read_config(self.env), {"other": "keep"})
        self.assertFalse(list(box.state_root(self.env).glob("*/outbox.sqlite3")))

    def test_revocation_failure_can_be_retried(self):
        with (
            mock.patch.object(conn, "request", return_value=(503, {}, {})),
            self.assertRaisesRegex(setup.SetupError, "retried"),
        ):
            setup.remove(self.env, io.StringIO())
        self.assertEqual(conn.read_config(self.env)["personal"]["token"], self.personal.token)
        self.assertEqual(setup.remove(self.env, io.StringIO()), 0)
        self.assertFalse(conn.config_path(self.env).exists())

    def test_status_handles_missing_revoked_and_managed_token(self):
        out = io.StringIO()
        self.assertEqual(setup.status(self.env, out), 0)
        self.assertIn("0 pending", out.getvalue())
        del self.tokens["vntg_ti_p"]
        self.assertEqual(setup.status(self.env, io.StringIO()), 1)
        conn.config_path(self.env).unlink()
        self.assertEqual(setup.status(self.env, io.StringIO()), 1)
        self.env["VANTAGE_TELEMETRY_TOKEN"] = "vntg_ti_o"
        self.command("afterAgentResponse")
        del self.env["VANTAGE_TELEMETRY_TOKEN"]
        out = io.StringIO()
        self.assertEqual(setup.status(self.env, out), 0)
        self.assertIn("managed account: a", out.getvalue())
        setup.remove(self.env, io.StringIO())
        self.assertFalse(any(r[1].endswith("/self/revoke") for r in self.server.requests))

    def test_state_root_is_durable(self):
        self.assertEqual(box.state_root(self.env), self.home / ".local/state/vantage/cursor")
        self.assertEqual(
            box.state_root({"XDG_STATE_HOME": str(self.home)}),
            self.home / "vantage/cursor",
        )
        self.assertEqual(conn.config_path({"VANTAGE_CREDENTIALS_FILE": "/custom"}), Path("/custom"))
