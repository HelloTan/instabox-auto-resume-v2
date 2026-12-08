#!/usr/bin/env python3
"""Instabox Auto-Resume watchdog (V2) -- external scheduler worker.

Runs OUTSIDE the Instabox machine (e.g. GitHub Actions, ubuntu-latest).
Every 5 minutes it reads one machine via GET /v1/machines/{id} and, only
when there is real work pending (WORK_PENDING=true), wakes it back up
after a platform auto-pause.

Wake vs resume (verified against official docs, 2026-12-09):
- A machine that paused ITSELF (idle or max-run) is recognised by the
  `autoSuspendedAt` field being set. It wakes with
  POST /v1/machines/{id}/wake ("instabox wake"; the dashboard Computer /
  Files tab sends the same call). Any use wakes it; GET/ls/logs do not.
- A machine paused MANUALLY stays offline until resumed. It needs
  POST /v1/machines/{id}/resume, and this watchdog only does that when
  INSTABOX_ALLOW_RESUME_MANUAL=true (explicit opt-in, default off).
- A STOPPED machine only starts with POST /v1/machines/{id}/start when
  INSTABOX_ALLOW_START_STOPPED=true (explicit opt-in, default off).
- After a max-run pause the free plan has a cooldown (1st 5-20 min, 2nd
  60-75 min, 3rd+ 120-135 min). The machine's `cooldownUntil` field says
  exactly when it ends; this watchdog never wakes during cooldown and
  honours 409 machine_cooldown / Retry-After / retryAfterSeconds.
- Lifecycle calls answer 202 with an operation; this watchdog follows the
  operation and re-reads the machine state. It NEVER claims "running"
  from a 202 alone.

Safety rules (from the owner's instruction):
- No fake keep-alive, no 24/7 ping. Auto-resume only runs while
  WORK_PENDING=true; one variable (WORK_PENDING=false) stops ALL API
  calls (kill switch). INSTABOX_AUTO_RESUME=false does the same.
- Never creates a machine, never deletes one, never force-restarts,
  never touches maxRunMinutes or the system clock.
- Manual pause/stop is never undone by default.
- deleted / failed / unknown state -> report, exit 2, no action.
- Secrets are never logged. Only the API key header carries the key;
  it is never printed.

Exit codes:
  0  ok / no action needed / action verified running / cooldown or
     rate-limit respected (wait for the next scheduled run)
  1  transient error (network, 5xx, operation failed) -- retry next run
  2  needs human intervention (deleted/failed/unknown state,
     max_run_disabled, 401/403 auth or scope problem)
  3  config error (missing INSTABOX_API_KEY / INSTABOX_MACHINE_ID)

Stdlib only. No dependencies.
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone

API_BASE = "https://api.instabox.sh"
TRANSITIONAL_STATES = ("creating", "starting", "resuming", "pausing", "stopping", "deleting")
TERMINAL_BAD_STATES = ("deleted", "failed")

EXIT_OK = 0
EXIT_TRANSIENT = 1
EXIT_INTERVENTION = 2
EXIT_CONFIG = 3


# ---------------------------------------------------------------- logging
def log(level, event, **fields):
    """One JSON line to stdout. Never include secrets here."""
    rec = {"ts": datetime.now(timezone.utc).isoformat(), "level": level, "event": event}
    rec.update(fields)
    print(json.dumps(rec), flush=True)


# ---------------------------------------------------------------- errors
class ApiError(Exception):
    """An HTTP error from the Instabox API, parsed from its error body."""

    def __init__(self, status, code, message, retryable=False, retry_after=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.retryable = retryable
        self.retry_after = retry_after


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused, verify the endpoint")


# ---------------------------------------------------------------- HTTP layer
def default_transport(method, path, body, headers, timeout=30):
    """Real urllib transport. Returns (status, headers_dict, parsed_json).

    Raises ApiError for HTTP error responses, RuntimeError for network
    failures. Redirects are refused (authenticated requests must not
    follow them).
    """
    url = API_BASE + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with urllib.request.build_opener(NoRedirect()).open(req, timeout=timeout) as resp:
            raw = resp.read()
            parsed = json.loads(raw.decode()) if raw else {}
            return resp.status, dict(resp.headers), parsed
    except urllib.error.HTTPError as exc:
        try:
            err = json.loads(exc.read().decode())
        except Exception:
            err = {}
        info = err.get("error", {}) if isinstance(err, dict) else {}
        retry_after = exc.headers.get("Retry-After")
        raise ApiError(
            status=exc.code,
            code=info.get("code") or ("http_%d" % exc.code),
            message=info.get("message") or exc.reason,
            retryable=bool(info.get("retryable", False)),
            retry_after=int(retry_after) if retry_after and retry_after.isdigit() else None,
        )
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError("network error: %s" % exc)


class ApiClient:
    """Thin Instabox API client. `transport` is injectable for tests."""

    def __init__(self, api_key, transport=None):
        self.api_key = api_key
        self.transport = transport or default_transport

    def request(self, method, path, body=None, headers=None, timeout=30):
        all_headers = dict(headers or {})
        all_headers["X-API-Key"] = self.api_key
        return self.transport(method, path, body, all_headers, timeout)

    def get_machine(self, machine_id):
        _, _, data = self.request("GET", "/v1/machines/%s" % machine_id)
        return data

    def lifecycle(self, machine_id, action):
        """POST /v1/machines/{id}/{wake|resume|start} with Idempotency-Key.

        Lifecycle calls require an Idempotency-Key (any unique string).
        Returns the parsed response body (202 + operation, or the machine).
        """
        _, _, data = self.request(
            "POST",
            "/v1/machines/%s/%s" % (machine_id, action),
            body={},
            headers={"Idempotency-Key": str(uuid.uuid4())},
        )
        return data

    def get_operation(self, operation_id, wait_seconds=25):
        _, _, data = self.request(
            "GET", "/v1/operations/%s?wait=%ss" % (operation_id, wait_seconds), timeout=wait_seconds + 10
        )
        return data


# ---------------------------------------------------------------- config
def env_bool(env, name, default=False):
    raw = env.get(name)
    if raw is None:
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


class Config:
    def __init__(self, env=None, argv=None):
        env = os.environ if env is None else env
        argv = sys.argv[1:] if argv is None else argv
        self.api_key = env.get("INSTABOX_API_KEY", "")
        self.machine_id = env.get("INSTABOX_MACHINE_ID", "")
        self.auto_resume = env_bool(env, "INSTABOX_AUTO_RESUME", True)
        self.work_pending = env_bool(env, "INSTABOX_WORK_PENDING", False)
        self.allow_resume_manual = env_bool(env, "INSTABOX_ALLOW_RESUME_MANUAL", False)
        self.allow_start_stopped = env_bool(env, "INSTABOX_ALLOW_START_STOPPED", False)
        self.verify_timeout = int(env.get("INSTABOX_VERIFY_TIMEOUT_SECONDS", "120"))
        self.dry_run = "--dry-run" in argv
        self.check_only = "--check-only" in argv
        self.simulate_state = None
        for arg in argv:
            if arg.startswith("--simulate-state="):
                self.simulate_state = arg.split("=", 1)[1]
            elif arg.startswith("--simulate-file="):
                with open(arg.split("=", 1)[1], encoding="utf-8") as fh:
                    self.simulate_machine = json.load(fh)

    def validate(self, need_key=True):
        """Return an exit code, or None when the config is usable."""
        if self.dry_run:
            return None  # dry-run needs no key and makes no network calls
        if need_key and not self.api_key:
            log("error", "config_missing_api_key")
            return EXIT_CONFIG
        if not self.machine_id:
            log("error", "config_missing_machine_id")
            return EXIT_CONFIG
        return None


# ---------------------------------------------------------------- state machine
def parse_time(value):
    """Parse an ISO-8601 timestamp (with Z) or return None."""
    if not value or not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def is_auto_suspended(machine):
    """True when the platform paused the machine itself (idle/max-run)."""
    return bool(machine.get("autoSuspendedAt"))


def cooldown_remaining_seconds(machine, now=None):
    """Seconds left on the max-run cooldown, or 0 when none / expired."""
    now = now or datetime.now(timezone.utc)
    until = parse_time(machine.get("cooldownUntil"))
    if until is None:
        return 0
    return max(0, int((until - now).total_seconds()))


def decide(machine, cfg, now=None):
    """Pure decision function. Returns (action, reason).

    action: noop | wait_transitional | wait_cooldown | wake | resume |
            start | disabled | needs_intervention
    """
    now = now or datetime.now(timezone.utc)
    if not cfg.auto_resume:
        return "disabled", "INSTABOX_AUTO_RESUME is not true"
    if not cfg.work_pending:
        return "disabled", "WORK_PENDING is not true (kill switch)"
    state = (machine or {}).get("state")
    if state == "running":
        return "noop", "machine already running"
    if state in TRANSITIONAL_STATES:
        return "wait_transitional", "machine is %s, another operation is in progress" % state
    if state == "paused":
        remaining = cooldown_remaining_seconds(machine, now)
        if remaining > 0:
            return "wait_cooldown", "max-run cooldown has %d seconds left" % remaining
        if is_auto_suspended(machine):
            return "wake", "auto-suspended (idle/max-run), cooldown over"
        if cfg.allow_resume_manual:
            return "resume", "manually paused, explicit opt-in INSTABOX_ALLOW_RESUME_MANUAL=true"
        return "noop", "manually paused, default is to leave it paused"
    if state == "stopped":
        if cfg.allow_start_stopped:
            return "start", "stopped, explicit opt-in INSTABOX_ALLOW_START_STOPPED=true"
        return "noop", "stopped, default is to leave it stopped"
    if state in TERMINAL_BAD_STATES:
        return "needs_intervention", "machine is %s, never auto-create or force-restart" % state
    return "needs_intervention", "unknown state %r" % (state,)


def operation_id_from(response):
    """Extract an operation id from a lifecycle response, any shape."""
    if not isinstance(response, dict):
        return None
    if response.get("id"):
        return response["id"]
    op = response.get("operation")
    if isinstance(op, dict) and op.get("id"):
        return op["id"]
    return None


def wait_for_operation(client, operation_id, timeout):
    """Poll an operation until succeeded/failed or the timeout. Returns
    the final operation dict, or None on timeout."""
    deadline = time.time() + timeout
    while True:
        op = client.get_operation(operation_id)
        state = op.get("state")
        if state in ("succeeded", "failed"):
            return op
        if time.time() >= deadline:
            return None
        time.sleep(5)


def wait_for_running(client, machine_id, timeout):
    """Poll GET machine until state is running. Returns the last machine
    dict seen, or None on timeout."""
    deadline = time.time() + timeout
    last = None
    while True:
        last = client.get_machine(machine_id)
        if last.get("state") == "running":
            return last
        if time.time() >= deadline:
            return last
        time.sleep(10)


# ---------------------------------------------------------------- run
def simulate_machine_payload(spec):
    """Build a fake machine payload for --dry-run --simulate-state=X.

    X examples: running | paused:auto | paused:manual |
    paused:cooldown:900 | stopped | deleted | failed | resuming
    """
    now = datetime.now(timezone.utc)
    base = {
        "id": "m_simulated",
        "name": "tanysz (simulated)",
        "desiredState": "running",
        "state": "running",
        "cooldownUntil": None,
        "autoSuspendedAt": None,
        "maxRunMinutes": 120,
    }
    parts = (spec or "running").split(":")
    state = parts[0]
    base["state"] = state
    if len(parts) > 1:
        kind = parts[1]
        if kind == "auto":
            base["autoSuspendedAt"] = now.isoformat()
        elif kind == "cooldown":
            seconds = int(parts[2]) if len(parts) > 2 else 900
            base["autoSuspendedAt"] = now.isoformat()
            base["cooldownUntil"] = datetime.fromtimestamp(
                now.timestamp() + seconds, tz=timezone.utc
            ).isoformat()
    return base


class FakeTransport:
    """In-memory transport for --dry-run: answers GET from a fixed
    machine payload and records lifecycle POSTs without any network.
    After a lifecycle POST it simulates the real transition: the
    operation succeeds and the machine comes back running."""

    def __init__(self, machine):
        self.machine = machine
        self.calls = []
        self.woken = False

    def __call__(self, method, path, body, headers, timeout=30):
        self.calls.append({"method": method, "path": path, "body": body})
        if method == "GET" and path.startswith("/v1/machines/"):
            current = dict(self.machine)
            if self.woken:
                current["state"] = "running"
                current["autoSuspendedAt"] = None
                current["cooldownUntil"] = None
            return 200, {}, current
        if method == "GET" and path.startswith("/v1/operations/"):
            return 200, {}, {"id": "op_simulated", "state": "succeeded" if self.woken else "running"}
        if method == "POST":
            action = path.rsplit("/", 1)[-1]
            self.woken = True
            return 202, {}, {"id": "op_simulated", "state": "running", "action": action}
        return 404, {}, {"error": {"code": "not_found", "message": "simulated"}}


def run(cfg, client=None):
    """One watchdog pass. Returns an exit code. Never logs secrets."""
    bad = cfg.validate()
    if bad is not None:
        return bad

    if cfg.dry_run:
        machine = getattr(cfg, "simulate_machine", None) or simulate_machine_payload(cfg.simulate_state or "running")
        client = ApiClient("dry-run-key-not-used", transport=FakeTransport(machine))
        log("info", "dry_run_start", machine_id=cfg.machine_id or "m_simulated",
            simulate_state=cfg.simulate_state or "running")
    else:
        client = client or ApiClient(cfg.api_key)

    # --- kill switch first: with WORK_PENDING=false (or auto-resume off)
    #     no API call is made at all.
    if not cfg.auto_resume or not cfg.work_pending:
        reason = "INSTABOX_AUTO_RESUME is not true" if not cfg.auto_resume else "WORK_PENDING is not true (kill switch)"
        log("info", "disabled_no_api_call", machine_id=cfg.machine_id, reason=reason)
        return EXIT_OK

    # --- read-only state check (GET never wakes the machine)
    try:
        machine = client.get_machine(cfg.machine_id)
    except ApiError as exc:
        return handle_api_error(exc, "get_machine")
    except RuntimeError as exc:
        log("error", "network_error", step="get_machine", error=str(exc))
        return EXIT_TRANSIENT

    state = machine.get("state")
    log("info", "machine_state", machine_id=cfg.machine_id, state=state,
        auto_suspended=is_auto_suspended(machine),
        cooldown_seconds_left=cooldown_remaining_seconds(machine),
        cooldown_until=machine.get("cooldownUntil"))

    action, reason = decide(machine, cfg)
    log("info", "decision", machine_id=cfg.machine_id, action=action, reason=reason)

    if action in ("noop", "wait_transitional", "wait_cooldown", "disabled"):
        return EXIT_OK
    if action == "needs_intervention":
        log("error", "needs_intervention", machine_id=cfg.machine_id, state=state, reason=reason)
        return EXIT_INTERVENTION
    if cfg.check_only:
        log("info", "check_only_no_mutation", machine_id=cfg.machine_id, would_action=action)
        return EXIT_OK

    # --- lifecycle mutation (wake / resume / start), one attempt only.
    #     No aggressive retry loop in this run; the scheduler retries in
    #     5 minutes if the machine is still paused.
    try:
        response = client.lifecycle(cfg.machine_id, action)
    except ApiError as exc:
        return handle_api_error(exc, "lifecycle_%s" % action)
    except RuntimeError as exc:
        log("error", "network_error", step="lifecycle_%s" % action, error=str(exc))
        return EXIT_TRANSIENT

    log("info", "lifecycle_sent", machine_id=cfg.machine_id, action=action,
        response_keys=sorted(response.keys()) if isinstance(response, dict) else [])

    # --- verify: follow the operation, then re-read the machine state.
    #     Never claim "running" from a 202 alone.
    op_id = operation_id_from(response)
    if op_id:
        try:
            op = wait_for_operation(client, op_id, cfg.verify_timeout)
        except ApiError as exc:
            return handle_api_error(exc, "wait_operation")
        except RuntimeError as exc:
            log("error", "network_error", step="wait_operation", error=str(exc))
            return EXIT_TRANSIENT
        if op is None:
            log("warning", "operation_not_finished", machine_id=cfg.machine_id,
                operation_id=op_id, timeout_seconds=cfg.verify_timeout)
        elif op.get("state") == "failed":
            log("error", "operation_failed", machine_id=cfg.machine_id,
                operation_id=op_id, error=op.get("error"))
            return EXIT_TRANSIENT

    try:
        after = wait_for_running(client, cfg.machine_id, cfg.verify_timeout)
    except ApiError as exc:
        return handle_api_error(exc, "verify_state")
    except RuntimeError as exc:
        log("error", "network_error", step="verify_state", error=str(exc))
        return EXIT_TRANSIENT

    observed = (after or {}).get("state")
    if observed == "running":
        log("info", "verified_running", machine_id=cfg.machine_id, action=action)
        return EXIT_OK
    log("warning", "not_running_after_action", machine_id=cfg.machine_id,
        action=action, observed_state=observed)
    return EXIT_TRANSIENT


def handle_api_error(exc, step):
    """Map an ApiError to the right behaviour. Never retries in-run."""
    fields = {"step": step, "http_status": exc.status, "error_code": exc.code,
              "retryable": exc.retryable, "retry_after_seconds": exc.retry_after}
    if exc.status in (401, 403):
        # Bad/expired key or a key without the needed scope. Nothing to
        # retry here; the owner must fix the secret or its scopes.
        log("error", "auth_error_fix_secret", **fields)
        return EXIT_INTERVENTION
    if exc.status == 409 and exc.code == "machine_cooldown":
        # Expected while the max-run cooldown runs. Wait for the next
        # scheduled pass; cooldownUntil tells when it ends.
        log("info", "cooldown_refused_wait", **fields)
        return EXIT_OK
    if exc.status == 409 and exc.code == "max_run_disabled":
        log("error", "max_run_disabled_needs_intervention", **fields)
        return EXIT_INTERVENTION
    if exc.status == 409:
        # operation_conflict and friends: another operation is in flight.
        log("info", "conflict_no_retry_this_run", **fields)
        return EXIT_OK
    if exc.status == 429:
        # Rate limit. Respect Retry-After; the next scheduled run (5 min)
        # retries. No in-run retry loop.
        log("info", "rate_limited_wait", **fields)
        return EXIT_OK
    if exc.status and exc.status >= 500:
        log("error", "server_error_transient", **fields)
        return EXIT_TRANSIENT
    log("error", "api_error", **fields)
    return EXIT_TRANSIENT


def main(argv=None):
    cfg = Config(argv=argv)
    try:
        return run(cfg)
    except KeyboardInterrupt:
        log("warning", "interrupted")
        return EXIT_TRANSIENT


if __name__ == "__main__":
    sys.exit(main())
