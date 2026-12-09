"""Shared personal credential and Cursor managed-token selection."""

import json
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing
from pathlib import Path
from typing import NamedTuple

import outbox

DEFAULT_ENDPOINT = "https://ingest.vantage.sh"


class Credential(NamedTuple):
    token: str
    endpoint: str
    account: str
    kind: str

    def directory(self, env):
        return outbox.state_root(env) / outbox.digest(self.endpoint, self.account)


def config_path(env):
    configured = env.get("VANTAGE_CREDENTIALS_FILE") or env.get("VANTAGE_CURSOR_TELEMETRY_CONFIG")
    if configured:
        return Path(configured).expanduser()
    return Path(env.get("HOME") or Path.home()) / ".vantage/credentials.json"


def read_config(env):
    try:
        data = json.loads(config_path(env).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save(cred, env):
    write_config(
        {
            **read_config(env),
            "personal": {**cred._asdict(), "since_ns": time.time_ns()},
        },
        env,
    )
    remember(cred, env)


def clear_personal(token, env):
    data = read_config(env)
    if (data.get("personal") or {}).get("token") == token:
        del data["personal"]
        if data:
            write_config(data, env)
        else:
            config_path(env).unlink(missing_ok=True)


def write_config(data, env):
    path = config_path(env)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        json.dump(data, stream)
    try:
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def secure_url(url):
    parts = urllib.parse.urlsplit(url)
    if parts.hostname and (
        parts.scheme == "https"
        or parts.scheme == "http"
        and parts.hostname in ("127.0.0.1", "::1", "localhost")
    ):
        return url
    raise ValueError("Vantage endpoints require HTTPS or loopback HTTP")


def normalize(endpoint):
    parts = urllib.parse.urlsplit(secure_url(endpoint.strip()))
    host = parts.hostname.lower()
    if ":" in host:
        host = "[" + host + "]"
    if parts.port and (parts.scheme, parts.port) not in (("https", 443), ("http", 80)):
        host += ":" + str(parts.port)
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("Invalid ingest endpoint")
    path = parts.path.rstrip("/")
    path = path.removesuffix("/v1/logs")
    return parts.scheme + "://" + host + path


def request(url, token, method="GET", headers=None):
    req = urllib.request.Request(
        secure_url(url),
        method=method,
        headers={
            "Authorization": "Bearer " + token,
            "User-Agent": outbox.USER_AGENT,
            "Accept": "application/json",
            **(headers or {}),
        },
    )
    try:
        with urllib.request.build_opener(outbox.NoRedirect).open(req, timeout=2) as response:
            data = response.read(1024 * 1024 + 1)
            if len(data) > 1024 * 1024:
                raise ValueError("Vantage response exceeds 1 MiB")
            return response.status, json.loads(data) if data else {}, response.headers
    except urllib.error.HTTPError as exc:
        exc.close()
        return exc.code, {}, {}
    except (OSError, ValueError):
        return 0, {}, {}


def token_variable(env, *names):
    for name in names:
        value = env.get(name, "").strip()
        if value and not value.startswith("${"):
            return value
    return ""


def validated(token, endpoint):
    endpoint = normalize(endpoint)
    code, info, _ = request(endpoint + "/v1/token/validate", token)
    if (
        code != 200
        or not isinstance(info, dict)
        or info.get("ok") is not True
        or not isinstance(info.get("account"), str)
        or not info["account"]
    ):
        raise ValueError(f"Token validation failed (HTTP {code})")
    if "enabled_tools" in info and "cursor" not in info["enabled_tools"]:
        raise ValueError("Cursor telemetry is disabled for this token")
    if info.get("kind") not in ("personal", "organization"):
        raise ValueError("Token validation returned an unknown kind")
    return Credential(token, endpoint, info["account"], info["kind"])


def resolve_token(env, token, endpoint, kind):
    if not token:
        return None
    endpoint = normalize(endpoint)
    key = "credential:" + outbox.digest(endpoint, token)
    # Only use an account association originally returned by the validator.
    for path in outbox.state_root(env).glob("*/outbox.sqlite3"):
        with closing(outbox.connect(path.parent)) as db:
            cached = outbox.get(db, key, max_age=outbox.RETENTION)
            if cached:
                if cached["kind"] != kind:
                    raise ValueError(f"Expected a {kind} token")
                return Credential(token, endpoint, cached["account"], kind)
    cred = validated(token, endpoint)
    if cred.kind != kind:
        raise ValueError(f"Expected a {kind} token")
    remember(cred, env)
    return cred


def remember(cred, env):
    key = "credential:" + outbox.digest(cred.endpoint, cred.token)
    with closing(outbox.connect(cred.directory(env))) as db, db:
        outbox.put(db, key, {"kind": cred.kind, "account": cred.account})


def active(env):
    config = read_config(env).get("personal") or {}
    token = token_variable(
        env,
        "VANTAGE_CURSOR_TEAM_TOKEN",
        "VANTAGE_TELEMETRY_TOKEN",
        "VANTAGE_CURSOR_INGEST_TOKEN",
    )
    managed = resolve_token(
        env,
        token,
        env.get("VANTAGE_CURSOR_INGEST_ENDPOINT") or DEFAULT_ENDPOINT,
        "organization",
    )
    try:
        personal = resolve_token(
            env,
            config.get("token"),
            config.get("endpoint") or DEFAULT_ENDPOINT,
            "personal",
        )
    except ValueError:
        if not managed:
            raise
        personal = None
    if managed and (
        not personal or (managed.endpoint, managed.account) != (personal.endpoint, personal.account)
    ):
        return managed
    return personal


def api_base(cred):
    if cred.endpoint == "https://ingest-staging.vantage.sh":
        return "https://api.staging.vantage.sh"
    return "https://api.vantage.sh"


def classifier_url(env, cred):
    return env.get("VANTAGE_CLASSIFIER_ENDPOINT") or api_base(cred) + "/plugins/classifier"


def classifier(db, cred, env):
    url = classifier_url(env, cred)
    key = "classifier:" + url
    cached = outbox.get(db, key, {})
    headers = {"If-None-Match": cached["etag"]} if cached.get("etag") else {}
    code, body, response_headers = request(url, cred.token, headers=headers)
    if code in (401, 403):
        fallback = token_variable(env, "VANTAGE_CURSOR_TEAM_CLASSIFIER_TOKEN", "VANTAGE_CLASSIFIER_TOKEN")
        if fallback:
            code, body, response_headers = request(url, fallback)
    if code == 304:
        return cached
    if code == 200 and isinstance(body, dict) and isinstance(body.get("rules"), (dict, list)):
        cached = {
            "rules": body["rules"],
            "policy": body.get("commit_message_policy", "none"),
            "etag": response_headers.get("ETag"),
        }
    elif code in (401, 403):
        cached = {}
    with db:
        outbox.put(db, key, cached)
    return cached
