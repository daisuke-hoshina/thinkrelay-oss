"""Bounded Claude failure records. Never accept free text or infer remote delivery."""

from .validation import Hold


# Phase names describe the local adapter. In particular, a completed stdin write
# is not a provider receipt. The parent remains authoritative for intent and proof.
_INPUT = {
    "auth": "not_started",
    "initialize": "not_started",
    "preflight": "not_started",
    "before_input": "not_started",
    "input_write": "write_attempted",
    "response": "written",
    "exit": "written",
    "observation": "written",
    "verify_reply": "written",
    "save_artifact": "written",
    "save_proof": "written",
}
_PARENT = {"verify_reply", "save_artifact", "save_proof"}
_PREFLIGHT = {"auth", "initialize", "preflight"}
_REASONS = {
    "claude_protocol", "claude_timeout", "claude_exchange_failed", "claude_invalid_prompt",
    "claude_unexpected_event", "claude_incomplete", "claude_missing_observation",
    "claude_cost_unverified", "claude_limit_reached", "claude_model_unverified",
    "claude_effort_unverified", "claude_organization_unverified", "claude_auth_unverified",
    "unconfirmed_observation", "unconfirmed_profile", "insufficient_observation_scope",
}
# Only fixed categories cross the child boundary. A subtype is untrusted and
# may contain arbitrary text. Never construct a diagnostic from it directly.
_SYSTEM = {
    "status": "invalid_status", "session_state_changed": "invalid_state", "thinking_tokens": "thinking",
    "api_retry": "api_retry", "control_request_progress": "control",
    "model_refusal_fallback": "fallback", "model_refusal_no_fallback": "refusal",
    "compact_boundary": "compact", "permission_denied": "permission",
    "informational": "banner", "notification": "notification",
    "hook_started": "hook", "hook_progress": "hook", "hook_response": "hook",
    "task_started": "task", "task_progress": "task", "task_updated": "task",
    "task_notification": "task", "background_tasks_changed": "task",
    "commands_changed": "commands", "plugin_install": "plugin",
    "local_command_output": "command", "files_persisted": "files",
}
# Claude Code stream-json, "Handle API retries". The error and HTTP response
# are independent observations. Neither is a delivery receipt or retry grant.
_RETRY_ERRORS = {
    "authentication_failed", "oauth_org_not_allowed", "account_on_hold",
    "billing_error", "rate_limit", "overloaded", "invalid_request",
    "model_not_found", "server_error", "max_output_tokens",
    "cloud_credential_error", "unknown",
}
_HTTP = {code: f"http_{code}" for code in (
    400, 401, 402, 403, 404, 408, 409, 413, 429, 500, 502, 503, 504, 529)}
_RETRY_STATUSES = set(_HTTP.values()) | {"no_http", "other_http", "unverified"}
_RETRY_CHECKS = {f"api_retry_{status}_{error}" for status in _RETRY_STATUSES
                 for error in _RETRY_ERRORS | {"unclassified"}}
_CATEGORIES = set(_SYSTEM.values()) | _RETRY_CHECKS | {
    "malformed", "unknown", "blocked", "warning", "action"}
_ORDERED = {order + category for order in ("before_init_", "after_init_")
            for category in _CATEGORIES}


def _retry_check(event):
    if "error" not in event and "error_status" not in event:
        return "api_retry"
    code = event.get("error_status")
    if "error_status" in event and code is None:
        status = "no_http"
    elif type(code) is int and 100 <= code <= 599:
        status = _HTTP.get(code, "other_http")
    else:
        status = "unverified"
    error = event.get("error")
    if type(error) is not str or error not in _RETRY_ERRORS:
        error = "unclassified"
    return f"api_retry_{status}_{error}"


def system_check(event, initialized):
    subtype = event.get("subtype")
    if not isinstance(subtype, str) or not subtype:
        category = "malformed"
    elif subtype == "api_retry":
        category = _retry_check(event)
    elif subtype == "status" and "permissionMode" in event:
        category = "permission"
    elif subtype == "status" and (event.get("status") == "compacting"
                                  or "compact_result" in event or "compact_error" in event):
        category = "compact"
    elif subtype == "session_state_changed" and event.get("state") == "requires_action":
        category = "action"
    elif subtype == "informational" and event.get("prevent_continuation") is True:
        category = "blocked"
    elif subtype == "informational" and event.get("level") == "warning":
        category = "warning"
    else:
        category = _SYSTEM.get(subtype, "unknown")
    return ("after_init_" if initialized else "before_init_") + category


_CHECKS = {
    "auth": {"account"},
    "initialize": {"handshake", "notice", "session"},
    "preflight": {"notice", "session"},
    "before_input": {"notice", "session", "prompt"},
    "input_write": {"pipe"},
    # "init" is retained to read existing dev8/dev9 diagnostics unchanged.
    "response": {"event", "session", "init", "duplicate_init", "missing_init",
                 "model", "tools", "mcp", "effort", "provider",
                 "assistant", "content", "result", "result_text", "usage"} | _ORDERED,
    "exit": {"trailing_event", "exit_status"},
    "observation": {"observation"},
}


class ClaudeFailure(Hold):
    """Keep the original public reason. Only enumerated metadata crosses the boundary."""

    def __init__(self, reason, stage, check, *, parent=False):
        valid = all(type(x) is str for x in (reason, stage, check))
        if valid and parent:
            valid = stage in _PARENT and check == "evidence" and reason in (
                "adapter_incomplete", "invalid_session", "invalid_artifact", "unconfirmed_observation",
                "unconfirmed_profile", "insufficient_observation_scope", "damaged_result",
                "expected_object", "missing_field", "unknown_field", "invalid_profile")
        elif valid:
            valid = (reason in _REASONS and stage in _CHECKS
                     and (check not in _ORDERED or reason == "claude_protocol")
                     and (check in _CHECKS[stage] or check in ("format", "io")))
        if not valid:
            raise Hold("invalid_diagnostic", "adapter")
        super().__init__(reason, "adapter")
        self.stage = stage
        self.check = check
        self.hub_stage = None

    def record(self):
        return dict(hold=self.args[0], stage=self.stage, check=self.check)

    def diagnostic(self):
        before = self.stage in _PREFLIGHT
        return dict(stage=self.stage, check=self.check, cli_input=_INPUT[self.stage],
                    remote_delivery="not_sent" if before else "unknown",
                    retry=False, resume_authorized=False, launch_authorized=False,
                    next_action="inspect_preflight" if before else "reconcile_original")

    def validate_intent(self, intent):
        if intent != (self.stage not in _PREFLIGHT):
            raise Hold("invalid_diagnostic", "adapter")


def decode(record, *, child=False):
    if type(record) is not dict or set(record) != {"hold", "stage", "check"}:
        raise Hold("invalid_diagnostic", "adapter")
    stage = record["stage"]
    return ClaudeFailure(record["hold"], stage, record["check"],
                         parent=not child and type(stage) is str and stage in _PARENT)
