"""案件の宣言だけを扱う。接続、設定の変更、実行の承認は行わない。"""

import tomllib

from .doctor import _RESERVED, _identifier
from .profiles import _valid_label
from .validation import Hold, fields, identifier, version


_DEFAULTS = {
    "thinking_partner": ("codex", "medium", "thread"),
    "hub": ("claude-code", "medium", "request"),
    "implementation": ("codex", "high", "thread"),
    "test": ("codex", "medium", "thread"),
    "reviewer": ("claude-code", "high", "request"),
}
_OPTIONS = ("model", "effort", "minimum_observation")


def valid_project_id(value) -> bool:
    return _identifier(value) and value not in _RESERVED


def default_config(project_id: str) -> bytes:
    """編集用の初期値。モデルの default は実行前に確認する仮の名前。"""
    if not valid_project_id(project_id):
        raise Hold("invalid_project_id", "project_id")
    lines = [
        "# ThinkRelay の案件設定。実行の許可は別途確認します。",
        "# default は仮のモデル名です。認証情報やコマンドは記載しないでください。",
        "schema_version = 1",
        f'project_id = "{project_id}"',
    ]
    for name, (adapter, effort, minimum) in _DEFAULTS.items():
        lines.extend(["", f"[roles.{name}]", f'adapter = "{adapter}"', 'model = "default"',
                      f'effort = "{effort}"', f'minimum_observation = "{minimum}"'])
    lines.extend(["", "[review]", "independent_session = true", 'separation = "vendor"',
                  "", "[budget]", "additional_cost_limit = 0", ""])
    return "\n".join(lines).encode("utf-8")


def _bound_nesting(text):
    """深い配列や長いドット区切りのキーを TOML の展開前に止める。"""
    i = depth = dots = 0
    while i < len(text):
        char = text[i]
        if char == "#":
            i = text.find("\n", i)
            if i < 0:
                return
            continue
        if char in ("'", '"'):
            delimiter = char * 3 if text.startswith(char * 3, i) else char
            i += len(delimiter)
            while i < len(text) and not text.startswith(delimiter, i):
                i += 2 if char == '"' and text[i] == "\\" else 1
            i += len(delimiter)
            if len(delimiter) == 3:
                for _ in range(2):
                    if text.startswith(char, i):
                        i += 1
            continue
        if char in "[{":
            depth += 1
        elif char in "]}":
            depth -= 1
        if char == ".":
            dots += 1
        elif char in "=,\n":
            dots = 0
        if depth > 3 or dots > 2:
            raise Hold("invalid_structure", "config")
        i += 1


def _options(values, scope):
    if "model" in values:
        model = values["model"]
        # 名前空間付きラベルは許すが、パスの移動や URL は設定しない。
        if (not _valid_label(model) or ":/" in model
                or any(part in ("", ".", "..") for part in model.split("/"))):
            raise Hold("invalid_model", scope + ".model")
    if "effort" in values and values["effort"] not in ("low", "medium", "high", "xhigh", "max"):
        raise Hold("invalid_effort", scope + ".effort")
    if "minimum_observation" in values and values["minimum_observation"] not in ("thread", "request"):
        raise Hold("invalid_observation", scope + ".minimum_observation")


def _roles(roles):
    fields(roles, "roles", *_DEFAULTS)
    for name, (_, _, minimum) in _DEFAULTS.items():
        role = roles[name]
        if isinstance(role, dict):
            role.setdefault("minimum_observation", minimum)
        fields(role, "role", "adapter", *_OPTIONS)
        if role["adapter"] not in ("codex", "claude-code"):
            raise Hold("invalid_adapter", "role.adapter")
        _options(role, "role." + name)


def _review(review, roles):
    if isinstance(review, dict):
        review.setdefault("separation", "vendor")
    fields(review, "review", "independent_session", "separation")
    if review["independent_session"] is not True:
        raise Hold("independent_session_required", "review.independent_session")
    separation = review["separation"]
    if separation not in ("session", "model", "vendor"):
        raise Hold("invalid_separation", "review.separation")
    if separation == "vendor" and any(
        roles["reviewer"]["adapter"] == roles[name]["adapter"] for name in ("implementation", "test")
    ):
        raise Hold("insufficient_separation", "review.separation")


def parse_config(raw: bytes) -> dict:
    """設定全体を検証し、役割の既定値と作業別の差分を分けて返す。"""
    if type(raw) is not bytes or len(raw) > 64 * 1024:
        raise Hold("invalid_config_input", "config")
    try:
        text = raw.decode("utf-8")
        _bound_nesting(text)
        data = tomllib.loads(text)
    except (ValueError, RecursionError, OverflowError):
        # パーサーの例外には入力値が含まれ得る。外側の例外に連結しない。
        data = None
    if data is None:
        raise Hold("invalid_toml", "config")
    data.setdefault("tasks", {})
    fields(data, "config", "schema_version", "project_id", "roles", "review", "budget", "tasks")
    version(data, "config")
    if not valid_project_id(data["project_id"]):
        raise Hold("invalid_project_id", "project_id")
    _roles(data["roles"])
    _review(data["review"], data["roles"])
    fields(data["budget"], "budget", "additional_cost_limit")
    limit = data["budget"]["additional_cost_limit"]
    if type(limit) is not int or limit != 0:
        raise Hold("cost_unverified", "budget.additional_cost_limit")
    if not isinstance(data["tasks"], dict):
        raise Hold("invalid_tasks", "tasks")
    for key, override in data["tasks"].items():
        if (not identifier(key) or not isinstance(override, dict) or not override
                or any(k not in _OPTIONS for k in override)):
            raise Hold("invalid_override", "tasks")
        # Only well-known role names may appear in diagnostic output.
        _options(override, "task." + key if key in _DEFAULTS else "config")
    return data
