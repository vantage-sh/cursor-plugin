#!/usr/bin/env python3
"""Connect this computer's Cursor agent usage to Vantage, check it, or remove it.

Sign-in opens Vantage in the browser. After approval, the script receives an
ingest token, checks that Vantage accepts it, and saves it where the usage
hook reads it. The token is never printed.
"""

import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "hooks"))
import connection
import outbox

DEFAULT_AUTHORIZATION_ENDPOINT = "https://console.vantage.sh/cursor/telemetry/authorize"
DEFAULT_CLAIM_ENDPOINT = "https://api.vantage.sh/plugins/cursor_telemetry_setup/claim"
DEFAULT_INGEST_ENDPOINT = connection.DEFAULT_ENDPOINT
LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")
# The ingest endpoint rejects urllib's default User-Agent.
USER_AGENT = outbox.USER_AGENT
SIGN_IN_TIMEOUT = 600
REQUEST_TIMEOUT = 15


class SetupError(Exception):
    pass


def secure_url(url, purpose):
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme == "https" or (parsed.scheme == "http" and parsed.hostname in LOOPBACK_HOSTS):
        return url
    raise SetupError(f"The {purpose} must use https: {url}")


def endpoints(env=os.environ):
    return {
        "authorization": secure_url(
            env.get("VANTAGE_CURSOR_AUTHORIZATION_ENDPOINT") or DEFAULT_AUTHORIZATION_ENDPOINT,
            "Vantage sign-in address",
        ),
        "claim": secure_url(
            env.get("VANTAGE_CURSOR_CLAIM_ENDPOINT") or DEFAULT_CLAIM_ENDPOINT,
            "Vantage API address",
        ),
        "ingest": secure_url(
            env.get("VANTAGE_CURSOR_INGEST_ENDPOINT") or DEFAULT_INGEST_ENDPOINT,
            "Vantage telemetry address",
        ),
    }


def pkce_pair():
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    return verifier, challenge


def authorization_url(base, challenge):
    query = urllib.parse.urlencode({"code_challenge": challenge, "code_challenge_method": "S256"})
    separator = "&" if "?" in base else "?"
    return base + separator + query


def post_json(url, body, headers=None, timeout=REQUEST_TIMEOUT):
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers=dict(
            {
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
            },
            **(headers or {}),
        ),
        method="POST",
    )
    try:
        with urllib.request.build_opener(outbox.NoRedirect).open(request, timeout=timeout) as response:
            raw = response.read()
            status = response.status
    except urllib.error.HTTPError as error:
        raw = error.read()
        status = error.code
    try:
        parsed = json.loads(raw.decode("utf-8")) if raw else {}
    except ValueError:
        parsed = {}
    return status, parsed if isinstance(parsed, dict) else {}


def wait_for_setup_credentials(
    claim_url, verifier, timeout=SIGN_IN_TIMEOUT, sleep=time.sleep, clock=time.monotonic
):
    deadline = clock() + timeout
    delay = 2.0
    while True:
        try:
            status, body = post_json(claim_url, {"code_verifier": verifier})
        except (OSError, ValueError):
            status, body = None, {}

        if status == 201:
            token = body.get("plaintext_token")
            if isinstance(token, str) and token.strip():
                return {
                    "ingest_token": token.strip(),
                }
            raise SetupError("Vantage approved the sign-in but returned no token. Run setup again.")
        if status == 403:
            raise SetupError(
                "The Vantage sign-in was denied. Ask a Vantage admin for integration settings access."
            )
        if status == 400:
            raise SetupError("This sign-in link is no longer valid. Run setup again to get a new one.")
        if status not in (None, 202, 429) and status < 500:
            raise SetupError(f"Vantage responded {status} while finishing sign-in.")

        if clock() + delay > deadline:
            raise SetupError("Timed out waiting for the Vantage sign-in. Run setup again when ready.")
        sleep(delay)
        delay = min(delay * 1.5, 10.0)


def recorded_scopes(env):
    for path in outbox.state_root(env).glob("*/outbox.sqlite3"):
        with closing(outbox.connect(path.parent)) as db:
            recorded = outbox.get(db, "active")
            if recorded:
                yield path.parent, recorded


def show_queue(directory, out):
    with closing(outbox.connect(directory)) as db:
        counts = dict(db.execute("SELECT status, count(*) FROM records GROUP BY status"))
        code = outbox.get(db, "last_send")
    out.write(f"Outbox: {counts.get('pending', 0)} pending, {counts.get('dead', 0)} dead-lettered.\n")
    if code is not None:
        out.write(f"Last delivery: {code or 'unreachable'}.\n")
    return code


def status(env=os.environ, out=sys.stdout):
    # Setup may run outside Cursor, where admin-injected plugin variables are absent.
    observed = max(recorded_scopes(env), key=lambda entry: entry[1].get("observed_ns", 0), default=None)
    managed = connection.token_variable(
        env, "VANTAGE_CURSOR_INGEST_TOKEN", "VANTAGE_CURSOR_TEAM_TOKEN", "VANTAGE_TELEMETRY_TOKEN"
    )
    if not managed and observed and observed[1]["kind"] == "organization":
        directory, record = observed
        out.write(f"Last observed managed account: {record['account']}.\n")
        code = show_queue(directory, out)
        return 0 if code is not None and 200 <= code < 300 else 1
    try:
        cred = connection.active(env)
        if cred:
            out.write(f"{cred.kind.title()} token for {cred.account} at {cred.endpoint}.\n")
            show_queue(cred.directory(env), out)
            connection.validated(cred.token, cred.endpoint)
            out.write("Vantage accepted the token.\n")
            return 0
    except ValueError as error:
        out.write(str(error) + "\n")
        return 1
    out.write("Cursor telemetry is not set up.\n")
    return 1


def forget(cred, env):
    url = (
        env.get("VANTAGE_CURSOR_REVOKE_ENDPOINT")
        or connection.api_base(cred) + "/v2/ingest_tokens/self/revoke"
    )
    code, _, _ = connection.request(url, cred.token, method="POST")
    if not (200 <= code < 300 or code == 401):
        raise SetupError(
            f"Self-revocation failed (HTTP {code}). The credential is saved so removal can be retried."
        )
    connection.clear_personal(cred.token, env)


def saved_personal(env):
    saved = connection.read_config(env).get("personal") or {}
    if not saved.get("token"):
        return None
    if saved.get("kind") == "personal" and saved.get("account"):
        return connection.Credential(
            saved["token"], connection.normalize(saved["endpoint"]), saved["account"], "personal"
        )
    personal = connection.validated(saved["token"], saved.get("endpoint") or DEFAULT_INGEST_ENDPOINT)
    if personal.kind != "personal":
        raise SetupError("The saved credential is not a personal token.")
    return personal


def clear_scope(directory, credential):
    if (directory / "outbox.sqlite3").is_file():
        if credential:
            with closing(outbox.connect(directory)) as db:
                outbox.flush(db, credential.token, credential.endpoint, force=True)
        shutil.rmtree(directory)


def remove(env=os.environ, out=sys.stdout):
    personal = saved_personal(env)
    try:
        active = connection.active(env)
    except ValueError:
        active = None
    available = {c.directory(env): c for c in (active, personal) if c}
    for path in outbox.state_root(env).glob("*/outbox.sqlite3"):
        if not re.fullmatch("[a-f0-9]{64}", path.parent.name):
            continue
        clear_scope(path.parent, available.get(path.parent))
    root = outbox.state_root(env)
    if root.exists() and not any(root.iterdir()):
        root.rmdir()
    if personal:
        forget(personal, env)
    out.write("Removed local Cursor telemetry state.\n")
    if connection.token_variable(
        env,
        "VANTAGE_CURSOR_INGEST_TOKEN",
        "VANTAGE_CURSOR_TEAM_TOKEN",
        "VANTAGE_TELEMETRY_TOKEN",
    ):
        out.write("Your administrator manages the organization token.\n")
    return 0


def setup(
    env=os.environ,
    out=sys.stdout,
    force=False,
    open_browser=webbrowser.open,
    wait=wait_for_setup_credentials,
):
    if not force and (
        connection.read_config(env).get("personal")
        or connection.token_variable(
            env,
            "VANTAGE_CURSOR_INGEST_TOKEN",
            "VANTAGE_CURSOR_TEAM_TOKEN",
            "VANTAGE_TELEMETRY_TOKEN",
        )
        or any(r["kind"] == "organization" for _, r in recorded_scopes(env))
    ):
        out.write("Cursor telemetry is already set up.\n")
        return status(env, out)
    urls = endpoints(env)
    verifier, challenge = pkce_pair()
    url = authorization_url(urls["authorization"], challenge)
    out.write(f"Approve the connection in Vantage: {url}\n")
    out.write(f"Waiting up to {SIGN_IN_TIMEOUT // 60} minutes for approval...\n")
    out.flush()
    try:
        open_browser(url)
    except Exception:  # noqa: BLE001 - the printed link still works without a browser
        out.write("Open the printed approval link to continue.\n")

    credentials = wait(urls["claim"], verifier)
    token = credentials["ingest_token"]
    cred = connection.validated(token, urls["ingest"])
    if cred.kind != "personal":
        raise SetupError("Personal sign-in returned an organization token.")
    old = saved_personal(env)
    if old and old.token != token:
        clear_scope(old.directory(env), old)
        forget(old, env)
    connection.save(cred, env)
    out.write(f"Saved the shared personal token for {cred.account} to {connection.config_path(env)}.\n")
    return 0


def main(argv=None, env=os.environ, out=sys.stdout, err=sys.stderr):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", nargs="?", choices=("status", "remove"))
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--status", "--check", action="store_true", help="check the saved token")
    group.add_argument("--remove", action="store_true", help="delete the saved token")
    parser.add_argument("--force", action="store_true", help="sign in again even if a token is saved")
    args = parser.parse_args(argv)
    try:
        if args.status or args.command == "status":
            return status(env, out)
        if args.remove or args.command == "remove":
            return remove(env, out)
        return setup(env, out, force=args.force)
    except (SetupError, ValueError, OSError) as error:
        err.write(str(error) + "\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
