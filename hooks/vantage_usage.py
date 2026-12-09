#!/usr/bin/env python3
"""Cursor telemetry hooks and local session tag command."""

import argparse
import json
import os
import platform
import re
import shlex
import sqlite3
import subprocess
import sys
import time
import urllib.parse
from contextlib import closing
from pathlib import Path

# The hook also loads from Cursor's setup script and by file path in tests.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import connection
import git_observations
import outbox

PLUGIN_VERSION = "1.2.0"
EVENT_NAME = "cursor.agent.turn"
HOOKS = ("sessionStart", "beforeSubmitPrompt", "afterAgentResponse", "stop")
TOKEN_FIELDS = (
    ("input_tokens", "cursor.agent.input_tokens"),
    ("output_tokens", "cursor.agent.output_tokens"),
    ("cache_read_tokens", "cursor.agent.cache_read_tokens"),
    ("cache_write_tokens", "cursor.agent.cache_write_tokens"),
)
DEFAULT_TICKET = re.compile(r"\b([A-Z][A-Z0-9]{1,9}-\d+)\b")


def ticket_pattern(env, config):
    prefixes = env.get("VANTAGE_TICKET_PREFIXES")
    if prefixes is not None:
        prefixes = [prefix.strip() for prefix in prefixes.split(",")]
    else:
        prefixes = config.get("ticket_prefixes")
    if not isinstance(prefixes, list):
        return DEFAULT_TICKET
    prefixes = [
        prefix for prefix in prefixes if isinstance(prefix, str) and re.match(r"^[A-Z][A-Z0-9]{0,9}$", prefix)
    ]
    if not prefixes:
        return DEFAULT_TICKET
    return re.compile(r"\b((?:{})-\d+)\b".format("|".join(prefixes)))


def bool_string(value):
    if value is None or str(value).strip() == "":
        return None
    if value is True or str(value).strip().lower() == "true":
        return "true"
    if value is False or str(value).strip().lower() == "false":
        return "false"
    return None


def payload_value(payload, *keys):
    for key in keys:
        if key not in payload:
            continue
        value = payload[key]
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        return value
    return None


def param_value(payload, ids):
    params = payload.get("model_params")
    if not isinstance(params, list):
        return None
    for param in params:
        if not isinstance(param, dict) or param.get("id") not in ids:
            continue
        value = param.get("value")
        if value is not None and str(value).strip():
            return value
    return None


def setting(payload, local, *ids):
    value = param_value(payload, ids)
    if value is not None:
        return value
    for key in ids:
        candidate = local.get(key)
        if candidate is not None and str(candidate).strip():
            return candidate
    return None


def is_auto(payload):
    return any(str(payload.get(key) or "").lower().startswith("auto") for key in ("model_id", "model"))


def is_cloud_agent(payload):
    return (
        payload.get("is_background_agent") is True
        or str(payload.get("conversation_id") or "").startswith("bc-")
        or payload_value(payload, "cloud_agent_id", "cloudAgentId") is not None
    )


def workspace_root(payload, env):
    roots = payload.get("workspace_roots")
    if isinstance(roots, list) and len(roots) == 1:
        return str(roots[0] or "")
    return env.get("CURSOR_PROJECT_DIR", "")


def cursor_state_database(env):
    home = env.get("HOME") or os.path.expanduser("~")
    if sys.platform == "darwin":
        base = os.path.join(home, "Library", "Application Support")
    elif os.name == "nt":
        base = env.get("APPDATA", "")
    else:
        base = env.get("XDG_CONFIG_HOME") or os.path.join(home, ".config")
    return os.path.join(base, "Cursor", "User", "globalStorage", "state.vscdb")


def local_model_context(conversation_id, env):
    """Read max mode and model parameters missing from the payload from Cursor's local state."""
    context = {}
    database = cursor_state_database(env)
    if not conversation_id or not os.path.exists(database):
        return context
    try:
        uri = f"file:{urllib.parse.quote(database)}?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=1)
        try:
            row = connection.execute(
                "SELECT json_extract(value, '$.modelConfig') FROM cursorDiskKV WHERE key = ?",
                (f"composerData:{conversation_id}",),
            ).fetchone()
        finally:
            connection.close()
        config = json.loads(row[0]) if row and row[0] else None
    except (sqlite3.Error, ValueError, TypeError):
        return context
    if not isinstance(config, dict):
        return context

    if isinstance(config.get("maxMode"), bool):
        context["max_mode"] = config["maxMode"]
    selected = config.get("selectedModels")
    selected = selected[0] if isinstance(selected, list) and selected else None
    if isinstance(selected, dict):
        for param in selected.get("parameters") or []:
            if isinstance(param, dict) and param.get("id") not in context and param.get("value") is not None:
                context[param["id"]] = param["value"]
    return context


def usage_attributes(payload, env):
    if payload.get("hook_event_name") != "afterAgentResponse":
        return None
    tokens = {
        key: payload[field]
        for field, key in TOKEN_FIELDS
        if type(payload.get(field)) is int and 0 <= payload[field] < 2**63
    }
    if not tokens:
        return None
    local = local_model_context(payload.get("conversation_id"), env)
    text = payload.get("text")
    return {
        **tokens,
        "cursor.conversation.id": payload.get("conversation_id"),
        "cursor.generation.id": payload.get("generation_id"),
        "cursor.model.name": payload.get("model"),
        "cursor.model.id": payload.get("model_id"),
        "cursor.agent.status": payload.get("status"),
        "cursor.agent.auto": "true" if is_auto(payload) else None,
        "cursor.agent.optimize_for": setting(payload, local, "optimize_for"),
        "cursor.agent.max_mode": bool_string(setting(payload, local, "max_mode", "max", "maxMode")),
        "cursor.agent.effort": setting(payload, local, "effort", "reasoning", "reasoning_effort"),
        "cursor.agent.fast": bool_string(setting(payload, local, "fast")),
        "cursor.agent.context_window": setting(payload, local, "context", "context_window"),
        "cursor.agent.automation_id": payload_value(payload, "automation_id", "automationId"),
        "cursor.agent.headless": payload_value(payload, "headless", "is_headless", "isHeadless"),
        "cursor.agent.response_characters": len(text) if isinstance(text, str) else None,
    }


def tag(argv, env, stdout, stderr):
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--session", required=True)
    parser.add_argument("--turn")
    parser.add_argument("--scope", required=True)
    parser.add_argument("--tag", action="append", required=True)
    try:
        args = parser.parse_args(argv)
        if not re.fullmatch("[0-9a-f]{64}", args.scope):
            raise ValueError("Invalid account scope")
        directory = outbox.state_root(env) / args.scope
        if not (directory / "outbox.sqlite3").is_file():
            raise ValueError("No active telemetry session")
        with closing(outbox.connect(directory)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            key = "tags:" + args.session
            tags = outbox.get(db, key, {}, max_age=7 * 86400)
            latest = outbox.get(db, "latest-turn:" + args.session)
            turn = args.turn or latest
            if turn:
                turn_key = "turn-tags:" + outbox.digest(args.session, turn)
                tags = outbox.get(db, turn_key, tags)
            for tag in args.tag:
                name, sep, value = tag.partition("=")
                if not sep or not re.fullmatch("[a-z][a-z0-9_.-]{0,63}", name):
                    raise ValueError("Expected a lowercase key of up to 64 characters")
                if (
                    not 1 <= len(value.encode()) <= 256
                    or "@" in value
                    or any(ord(c) < 32 or ord(c) == 127 for c in value)
                ):
                    raise ValueError("Expected 1–256 UTF-8 bytes without @ or control characters")
                tags[name] = value
            if len(tags) > 32:
                raise ValueError("At most 32 tags are allowed")
            if turn:
                outbox.put(db, turn_key, tags)
            if not args.turn or args.turn == latest:
                outbox.put(db, key, tags)
        stdout.write("Saved Vantage tags for this Cursor session.\n")
        return 0
    except (ValueError, OSError, sqlite3.Error) as error:
        stderr.write(str(error) + "\n")
        return 1


def attribution_context(session, scope, rules, turn=None):
    args = [
        sys.executable,
        str(Path(__file__).resolve()),
        "tag",
        "--scope",
        scope,
        "--session",
        session,
    ]
    if turn:
        args.extend(["--turn", turn])
    command = subprocess.list2cmdline(args) if os.name == "nt" else shlex.join(args)
    return (
        "Apply the Vantage classifier rules below using the vantage-session-attribution skill. "
        "Append --tag key=value to this command: " + command + "\n" + json.dumps(rules, ensure_ascii=False)
    )


def snapshot(db, session, turn, hook, now, attrs, emit):
    key = "turn:" + outbox.digest(session, turn)
    state = outbox.get(db, key, {})
    previous = state.get("boundaries", [])
    if hook in previous:
        return
    # Hook deliveries may arrive out of order. Keep the original end and revision order.
    started = state.get("started_ns", now)
    ended = state.get("ended_ns")
    if hook in ("afterAgentResponse", "stop") and ended is None:
        ended = now
    revision = state.get("revision", 0) + 1
    state.update(
        started_ns=started,
        ended_ns=ended,
        revision=revision,
        boundaries=previous + [hook],
    )
    outbox.put(db, key, state)
    emit(
        "turn_attribution",
        outbox.digest("cursor.turn", session, turn, revision),
        now,
        {
            **attrs,
            "revision": revision,
            "started_ns": started,
            "ended_ns": ended,
            "source": "hook",
            "hook_event": hook,
        },
    )


def health(db, missing_email):
    messages = []
    cutoff = int(time.time()) - 3600
    stalled = db.execute(
        "SELECT 1 FROM records WHERE status='pending' AND created<? LIMIT 1", (cutoff,)
    ).fetchone()
    for condition, key, text in (
        (
            outbox.get(db, "last_send") in (401, 403),
            "auth",
            "Vantage rejected the telemetry token. Run telemetry setup.",
        ),
        (
            stalled,
            "stalled",
            "Cursor telemetry has been queued for over an hour. Check Vantage telemetry status.",
        ),
        (
            missing_email,
            "email",
            "Git user.email is missing. Set it to attribute Cursor usage to your Git identity.",
        ),
    ):
        if condition and not outbox.get(db, "notice:" + key, max_age=3600):
            outbox.put(db, "notice:" + key, True)
            messages.append(text)
    return " ".join(messages)


def handle(payload, env, stderr):
    if (
        not isinstance(payload, dict)
        or is_cloud_agent(payload)
        or payload.get("hook_event_name") not in HOOKS
    ):
        return {}
    hook = payload["hook_event_name"]
    session = str(payload.get("conversation_id") or payload.get("session_id") or "")
    turn = str(payload.get("generation_id") or payload.get("response_id") or "")
    cred = connection.active(env)
    if not cred or not session:
        return {}
    directory = cred.directory(env)
    now = time.time_ns()
    response = {}
    with closing(outbox.connect(directory)) as db:
        url = connection.classifier_url(env, cred)
        bundle = (
            connection.classifier(db, cred, env)
            if hook == "sessionStart"
            else outbox.get(db, "classifier:" + url, {})
        )
        if hook in ("sessionStart", "beforeSubmitPrompt") and bundle.get("rules"):
            response["additional_context"] = attribution_context(
                session, directory.name, bundle["rules"], turn if hook == "beforeSubmitPrompt" else None
            )
        pattern = ticket_pattern(env, connection.read_config(env))
        work = git_observations.Workspace(workspace_root(payload, env), env)
        facts = work.facts(db, pattern)
        with db:
            db.execute("BEGIN IMMEDIATE")
            outbox.prune(db, int(time.time()))
            outbox.put(
                db,
                "active",
                {"account": cred.account, "kind": cred.kind, "endpoint": cred.endpoint, "observed_ns": now},
            )
            tags = outbox.get(db, "tags:" + session, {}, max_age=7 * 86400)
            if turn and hook != "sessionStart":
                tag_key = "turn-tags:" + outbox.digest(session, turn)
                existing_tags = outbox.get(db, tag_key)
                if existing_tags is None:
                    outbox.put(db, tag_key, tags)
                    if hook == "beforeSubmitPrompt":
                        outbox.put(db, "latest-turn:" + session, turn)
                else:
                    tags = existing_tags
            common = {
                "source_provider": "cursor",
                "source": "cursor_hook",
                "capture_source": "hook",
                "schema_version": "1",
                "plugin_version": PLUGIN_VERSION,
                "session_id": session,
                "turn_id": turn or None,
                "model": payload.get("model_id") or payload.get("model"),
                **{k: v for k, v in facts.items() if k not in ("os", "arch")},
            }
            meta = {"vntg.meta." + k: v for k, v in common.items()}
            meta.update({"vntg.tag." + k: v for k, v in tags.items()})
            resource = {
                "service.name": "cursor",
                "cursor.surface": "local",
                "vntg.meta.source": "cursor_hook",
                "cursor.version": payload.get("cursor_version") or env.get("CURSOR_VERSION"),
                "cursor.user.email": payload.get("user_email") or env.get("CURSOR_USER_EMAIL"),
                "vcs.repository.name": facts.get("repository"),
                "vntg.env.os.type": facts["os"],
                "vntg.env.host.arch": facts["arch"],
                "vntg.env.os.version": platform.release(),
            }

            def emit(event, identity, timestamp, attrs):
                columns = {
                    "repository": facts.get("repository"),
                    "worktree_id": facts.get("worktree_id"),
                    "observer_session_id": session,
                    **attrs,
                }
                outbox.enqueue(
                    db,
                    "vntg.event." + event,
                    identity,
                    timestamp,
                    {
                        **meta,
                        **columns,
                        **{"vntg.meta." + k: v for k, v in columns.items()},
                    },
                    resource,
                )

            if turn and hook != "sessionStart":
                snapshot(
                    db,
                    session,
                    turn,
                    hook,
                    now,
                    {
                        "branch": facts.get("branch"),
                        "branch_is_default": facts.get("branch_is_default"),
                        "worktree": facts.get("worktree_id"),
                        "head": facts.get("head_sha"),
                        "default_branch": facts.get("default_branch"),
                        "pr_url": facts.get("github"),
                        "pr_number": int(facts["pr"].rsplit("#", 1)[1]) if facts.get("pr") else None,
                        "issues": [facts["ticket"]] if facts.get("ticket") else [],
                    },
                    emit,
                )
                usage = usage_attributes(payload, env)
                if usage:
                    outbox.enqueue(
                        db,
                        EVENT_NAME,
                        outbox.digest(EVENT_NAME, session, turn),
                        now,
                        {**meta, **usage, "vntg.meta.response_id": payload.get("response_id") or turn},
                        resource,
                    )
        with db:
            if facts.get("worktree_id"):
                db.execute("BEGIN IMMEDIATE")
                work.reflog(db, facts, emit)
                policy = bundle.get("policy")
                work.commits(
                    db,
                    facts,
                    policy if policy in ("full", "tickets_only") else "none",
                    pattern,
                    emit,
                )
        outbox.flush(db, cred.token, cred.endpoint)
        with db:
            db.execute("BEGIN IMMEDIATE")
            notice = health(db, facts.get("worktree_id") and not facts.get("git_user_email"))
        if notice:
            stderr.write(notice + "\n")
            response["user_message"] = notice
        if hook == "beforeSubmitPrompt":
            response["continue"] = True
    return response


def main(argv=(), stdin=sys.stdin, stdout=sys.stdout, stderr=sys.stderr, env=os.environ):
    if argv and argv[0] == "tag":
        return tag(argv[1:], env, stdout, stderr)
    response = {}
    try:
        response = handle(json.load(stdin), env, stderr)
    except Exception as error:  # noqa: BLE001 - A telemetry failure must never block an agent turn.
        stderr.write(f"[vantage_usage] {error}\n")
    stdout.write(json.dumps(response) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
