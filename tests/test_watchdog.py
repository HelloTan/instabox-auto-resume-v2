#!/usr/bin/env python3
"""Unit tests for watchdog.py (Instabox Auto-Resume V2).

Covers all 10 scenarios from §5 of the owner's instruction, plus the
error branches (409/429/401/403), the Idempotency-Key header, and the
"never claim running from a 202 alone" verification rule.

Stdlib only: `python3 -m unittest discover -s tests -v`
No API key, no network: every HTTP call goes through a scripted
in-memory transport.
"""

import io
import json
import os
import sys
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import watchdog
from watchdog import ApiClient, ApiError, Config

MACHINE_ID = "m_test123"
BASE_ENV = {
    "INSTABOX_API_KEY": "test-api-key-placeholder-not-real",
    "INSTABOX_MACHINE_ID": MACHINE_ID,
    "INSTABOX_AUTO_RESUME": "true",
    "INSTABOX_WORK_PENDING": "true",
    "INSTABOX_VERIFY_TIMEOUT_SECONDS": "0",
}


def machine(state="running", auto=False, cooldown_seconds=None, extra=None):
    now = datetime.now(timezone.utc)
    payload = {
        "id": MACHINE_ID,
        "name": "tanysz",
        "desiredState": "running",
        "state": state,
        "cooldownUntil": None,
        "autoSuspendedAt": None,
        "maxRunMinutes": 120,
    }
    if auto:
        payload["autoSuspendedAt"] = (now - timedelta(minutes=40)).isoformat()
    if cooldown_seconds is not None:
        payload["cooldownUntil"] = (now + timedelta(seconds=cooldown_seconds)).isoformat()
    if extra:
        payload.update(extra)
    return payload


class ScriptedTransport:
    """Scripted in-memory transport. `get_machine` answers GET machine
    from a queue; `lifecycle` is a dict or an ApiError to raise;
    `operation` answers GET operation from a queue. Records every call."""

    def __init__(self, get_machine=None, lifecycle=None, operation=None):
        self.get_machine = list(get_machine or [])
        self.lifecycle = lifecycle
        self.operation = list(operation or [])
        self.calls = []

    def __call__(self, method, path, body, headers, timeout=30):
        self.calls.append({"method": method, "path": path, "body": body, "headers": dict(headers)})
        if method == "GET" and path.startswith("/v1/machines/"):
            item = self.get_machine.pop(0)
            if isinstance(item, Exception):
                raise item
            return 200, {}, item
        if method == "GET" and path.startswith("/v1/operations/"):
            item = self.operation.pop(0) if self.operation else {"state": "succeeded"}
            if isinstance(item, Exception):
                raise item
            return 200, {}, item
        if method == "POST":
            if isinstance(self.lifecycle, Exception):
                raise self.lifecycle
            return 202, {}, self.lifecycle or {"id": "op_1", "state": "running"}
        raise AssertionError("unexpected call %s %s" % (method, path))

    def posts(self):
        return [c for c in self.calls if c["method"] == "POST"]

    def gets(self):
        return [c for c in self.calls if c["method"] == "GET"]


def run_with(env_overrides=None, transport=None, argv=None):
    env = dict(BASE_ENV)
    env.update(env_overrides or {})
    cfg = Config(env=env, argv=argv or [])
    client = ApiClient(env["INSTABOX_API_KEY"], transport=transport)
    out = io.StringIO()
    with redirect_stdout(out):
        code = watchdog.run(cfg, client=client)
    return code, transport.calls if transport else [], out.getvalue()


def err(status, code, retryable=False, retry_after=None):
    return ApiError(status, code, "simulated %s" % code, retryable=retryable, retry_after=retry_after)


class TestScenario1Running(unittest.TestCase):
    def test_running_noop(self):
        t = ScriptedTransport(get_machine=[machine("running")])
        code, calls, _ = run_with(transport=t)
        self.assertEqual(code, 0)
        self.assertEqual(t.posts(), [])
        self.assertEqual(len(t.gets()), 1)


class TestScenario2PausedIdleWake(unittest.TestCase):
    def test_paused_idle_wake_then_verified_running(self):
        t = ScriptedTransport(
            get_machine=[machine("paused", auto=True), machine("running")],
            lifecycle={"id": "op_1", "state": "running"},
            operation=[{"state": "succeeded"}],
        )
        code, calls, out = run_with(transport=t)
        self.assertEqual(code, 0)
        self.assertEqual(len(t.posts()), 1)
        self.assertEqual(t.posts()[0]["path"], "/v1/machines/%s/wake" % MACHINE_ID)
        self.assertIn("verified_running", out)

    def test_wake_sends_idempotency_key(self):
        t = ScriptedTransport(
            get_machine=[machine("paused", auto=True), machine("running")],
            operation=[{"state": "succeeded"}],
        )
        run_with(transport=t)
        headers = t.posts()[0]["headers"]
        self.assertIn("Idempotency-Key", headers)
        self.assertTrue(headers["Idempotency-Key"])


class TestScenario3CooldownNotOver(unittest.TestCase):
    def test_paused_cooldown_no_wake(self):
        t = ScriptedTransport(get_machine=[machine("paused", auto=True, cooldown_seconds=900)])
        code, _, _ = run_with(transport=t)
        self.assertEqual(code, 0)
        self.assertEqual(t.posts(), [])
        self.assertEqual(len(t.gets()), 1)


class TestScenario4CooldownOver(unittest.TestCase):
    def test_cooldown_finished_wake(self):
        t = ScriptedTransport(
            get_machine=[machine("paused", auto=True, cooldown_seconds=-60), machine("running")],
            operation=[{"state": "succeeded"}],
        )
        code, _, _ = run_with(transport=t)
        self.assertEqual(code, 0)
        self.assertEqual(len(t.posts()), 1)
        self.assertEqual(t.posts()[0]["path"], "/v1/machines/%s/wake" % MACHINE_ID)

    def test_wake_409_cooldown_no_retry(self):
        t = ScriptedTransport(
            get_machine=[machine("paused", auto=True, cooldown_seconds=-60)],
            lifecycle=err(409, "machine_cooldown", retryable=True, retry_after=600),
        )
        code, _, out = run_with(transport=t)
        self.assertEqual(code, 0)  # respected, wait for the next run
        self.assertEqual(len(t.posts()), 1)  # exactly one attempt, no retry loop
        self.assertIn("cooldown_refused_wait", out)


class TestScenario5ManualPause(unittest.TestCase):
    def test_paused_manual_stays_paused_by_default(self):
        t = ScriptedTransport(get_machine=[machine("paused", auto=False)])
        code, _, _ = run_with(transport=t)
        self.assertEqual(code, 0)
        self.assertEqual(t.posts(), [])

    def test_paused_manual_resume_with_explicit_opt_in(self):
        t = ScriptedTransport(
            get_machine=[machine("paused", auto=False), machine("running")],
            operation=[{"state": "succeeded"}],
        )
        code, _, _ = run_with(
            env_overrides={"INSTABOX_ALLOW_RESUME_MANUAL": "true"}, transport=t
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(t.posts()), 1)
        self.assertEqual(t.posts()[0]["path"], "/v1/machines/%s/resume" % MACHINE_ID)


class TestScenario6Stopped(unittest.TestCase):
    def test_stopped_stays_stopped_by_default(self):
        t = ScriptedTransport(get_machine=[machine("stopped")])
        code, _, _ = run_with(transport=t)
        self.assertEqual(code, 0)
        self.assertEqual(t.posts(), [])

    def test_stopped_start_with_explicit_opt_in(self):
        t = ScriptedTransport(
            get_machine=[machine("stopped"), machine("running")],
            operation=[{"state": "succeeded"}],
        )
        code, _, _ = run_with(
            env_overrides={"INSTABOX_ALLOW_START_STOPPED": "true"}, transport=t
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(t.posts()), 1)
        self.assertEqual(t.posts()[0]["path"], "/v1/machines/%s/start" % MACHINE_ID)


class TestScenario7HttpErrors(unittest.TestCase):
    def test_429_on_get_no_spam(self):
        t = ScriptedTransport(get_machine=[err(429, "rate_limited", retryable=True, retry_after=60)])
        code, _, out = run_with(transport=t)
        self.assertEqual(code, 0)
        self.assertEqual(len(t.gets()), 1)  # one GET, no retry loop
        self.assertIn("rate_limited_wait", out)

    def test_401_on_get_needs_intervention(self):
        t = ScriptedTransport(get_machine=[err(401, "invalid_key")])
        code, _, out = run_with(transport=t)
        self.assertEqual(code, 2)
        self.assertEqual(len(t.gets()), 1)
        self.assertIn("auth_error_fix_secret", out)

    def test_403_missing_scope_needs_intervention(self):
        t = ScriptedTransport(get_machine=[err(403, "missing_scope")])
        code, _, _ = run_with(transport=t)
        self.assertEqual(code, 2)

    def test_409_operation_conflict_no_retry(self):
        t = ScriptedTransport(
            get_machine=[machine("paused", auto=True)],
            lifecycle=err(409, "operation_conflict", retryable=True),
        )
        code, _, out = run_with(transport=t)
        self.assertEqual(code, 0)
        self.assertEqual(len(t.posts()), 1)
        self.assertIn("conflict_no_retry_this_run", out)

    def test_409_max_run_disabled_needs_intervention(self):
        t = ScriptedTransport(
            get_machine=[machine("paused", auto=True)],
            lifecycle=err(409, "max_run_disabled"),
        )
        code, _, _ = run_with(transport=t)
        self.assertEqual(code, 2)

    def test_500_transient(self):
        t = ScriptedTransport(get_machine=[err(500, "internal_error", retryable=True)])
        code, _, _ = run_with(transport=t)
        self.assertEqual(code, 1)


class TestScenario8NoDoubleExecution(unittest.TestCase):
    def test_transitional_state_no_parallel_operation(self):
        for state in ("starting", "resuming", "pausing", "stopping", "creating"):
            t = ScriptedTransport(get_machine=[machine(state)])
            code, _, _ = run_with(transport=t)
            self.assertEqual(code, 0, state)
            self.assertEqual(t.posts(), [], state)

    def test_only_one_wake_per_run(self):
        t = ScriptedTransport(
            get_machine=[machine("paused", auto=True), machine("running")],
            operation=[{"state": "succeeded"}],
        )
        code, _, _ = run_with(transport=t)
        self.assertEqual(code, 0)
        self.assertEqual(len(t.posts()), 1)

    def test_failed_operation_no_second_wake(self):
        t = ScriptedTransport(
            get_machine=[machine("paused", auto=True)],
            operation=[{"state": "failed", "error": {"code": "no_capacity"}}],
        )
        code, _, out = run_with(transport=t)
        self.assertEqual(code, 1)  # transient, retry next scheduled run
        self.assertEqual(len(t.posts()), 1)
        self.assertIn("operation_failed", out)


class TestScenario9BootFromCheckpoint(unittest.TestCase):
    def test_after_wake_watchdog_only_verifies_never_restarts_jobs(self):
        """The runner owns jobs/checkpoint resume. The watchdog only
        verifies the machine is running again and makes no exec, file,
        or job call of its own."""
        t = ScriptedTransport(
            get_machine=[machine("paused", auto=True), machine("running")],
            operation=[{"state": "succeeded"}],
        )
        code, _, out = run_with(transport=t)
        self.assertEqual(code, 0)
        paths = [c["path"] for c in t.calls]
        self.assertTrue(all(p.startswith("/v1/machines/") or p.startswith("/v1/operations/") for p in paths))
        self.assertFalse(any("/exec" in p or "/files" in p for p in paths))
        self.assertIn("verified_running", out)

    def test_not_claimed_running_when_verify_shows_paused(self):
        """A 202 + succeeded operation is not enough: if the fresh GET
        still shows paused, the watchdog reports failure, not success."""
        t = ScriptedTransport(
            get_machine=[machine("paused", auto=True), machine("paused", auto=True)],
            operation=[{"state": "succeeded"}],
        )
        code, _, out = run_with(transport=t)
        self.assertEqual(code, 1)
        self.assertIn("not_running_after_action", out)
        self.assertNotIn("verified_running", out)


class TestScenario10KillSwitch(unittest.TestCase):
    def test_work_pending_false_makes_zero_api_calls(self):
        t = ScriptedTransport(get_machine=[machine("paused", auto=True)])
        code, calls, out = run_with(
            env_overrides={"INSTABOX_WORK_PENDING": "false"}, transport=t
        )
        self.assertEqual(code, 0)
        self.assertEqual(calls, [])  # not even a GET
        self.assertIn("disabled_no_api_call", out)

    def test_auto_resume_false_makes_zero_api_calls(self):
        t = ScriptedTransport(get_machine=[machine("paused", auto=True)])
        code, calls, _ = run_with(
            env_overrides={"INSTABOX_AUTO_RESUME": "false"}, transport=t
        )
        self.assertEqual(code, 0)
        self.assertEqual(calls, [])

    def test_dry_run_makes_no_real_network_call(self):
        env = dict(BASE_ENV)
        env["INSTABOX_API_KEY"] = ""  # no key at all in dry-run
        env["INSTABOX_MACHINE_ID"] = ""
        cfg = Config(env=env, argv=["--dry-run", "--simulate-state=paused:auto"])
        out = io.StringIO()
        with redirect_stdout(out):
            code = watchdog.run(cfg)
        self.assertEqual(code, 0)
        self.assertIn("verified_running", out.getvalue())


class TestBadStates(unittest.TestCase):
    def test_deleted_and_failed_need_intervention_no_action(self):
        for state in ("deleted", "failed"):
            t = ScriptedTransport(get_machine=[machine(state)])
            code, _, out = run_with(transport=t)
            self.assertEqual(code, 2, state)
            self.assertEqual(t.posts(), [], state)
            self.assertIn("needs_intervention", out)

    def test_unknown_state_needs_intervention(self):
        t = ScriptedTransport(get_machine=[machine("weird-state")])
        code, _, _ = run_with(transport=t)
        self.assertEqual(code, 2)
        self.assertEqual(t.posts(), [])


class TestConfig(unittest.TestCase):
    def test_missing_api_key_is_config_error(self):
        env = dict(BASE_ENV)
        env["INSTABOX_API_KEY"] = ""
        cfg = Config(env=env, argv=[])
        self.assertEqual(cfg.validate(), 3)

    def test_missing_machine_id_is_config_error(self):
        env = dict(BASE_ENV)
        env["INSTABOX_MACHINE_ID"] = ""
        cfg = Config(env=env, argv=[])
        self.assertEqual(cfg.validate(), 3)


if __name__ == "__main__":
    unittest.main()
