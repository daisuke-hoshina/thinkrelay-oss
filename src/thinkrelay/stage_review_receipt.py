"""外部審査の証跡を、期待値と照合する純粋関数。

本人承認、ベンダーやセッションの分離、期限、観測の真正性、使用済み検査は
呼出側の責任であり、ここでは扱わない。
"""

import re

_EXPECTED_KEYS = (
    "request_id",
    "run_id",
    "base",
    "target",
    "payload_sha256",
    "model",
    "effort",
)
_EVIDENCE_KEYS = _EXPECTED_KEYS + (
    "vendor",
    "session_sha256",
    "observation",
    "tool_uses",
    "verdict",
)

_ID = re.compile(r"[a-z][a-z0-9_-]{0,47}")
_COMMIT = re.compile(r"[0-9a-f]{40}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_MODEL = re.compile(r"[a-z][a-z0-9_.-]{0,63}")
_EFFORT = re.compile(r"low|medium|high|xhigh")

_EXPECTED_PATTERNS = {
    "request_id": _ID,
    "run_id": _ID,
    "base": _COMMIT,
    "target": _COMMIT,
    "payload_sha256": _SHA256,
    "model": _MODEL,
    "effort": _EFFORT,
}


def _has_exact_keys(value: object, keys: tuple[str, ...]) -> bool:
    """組込み dict そのもので、キーが過不足なく一致するか。"""
    if type(value) is not dict or len(value) != len(keys):
        return False
    return all(type(key) is str and key in keys for key in value)


def _matches(value: object, pattern: re.Pattern[str]) -> bool:
    """組込み str そのもので、全体が pattern に一致するか。"""
    return type(value) is str and pattern.fullmatch(value) is not None


def _equals(value: object, wanted: str) -> bool:
    """組込み str そのもので、wanted と等しいか。"""
    return type(value) is str and value == wanted


def verify_review(expected: object, evidence: object) -> str | None:
    """証跡が期待値と完全に一致すれば verdict を、それ以外は None を返す。"""
    if not _has_exact_keys(expected, _EXPECTED_KEYS):
        return None
    if not _has_exact_keys(evidence, _EVIDENCE_KEYS):
        return None

    for key, pattern in _EXPECTED_PATTERNS.items():
        if not _matches(expected[key], pattern):
            return None
    if expected["base"] == expected["target"]:
        return None

    # expected は検証済みなので、一致すれば evidence 側の書式も正しい。
    for key in _EXPECTED_KEYS:
        if not _equals(evidence[key], expected[key]):
            return None

    if not _equals(evidence["vendor"], "OpenAI"):
        return None
    if not _matches(evidence["session_sha256"], _SHA256):
        return None
    if not _equals(evidence["observation"], "thread"):
        return None

    # bool は int の派生型なので、False を 0 と扱わないよう型を直接比べる。
    tool_uses = evidence["tool_uses"]
    if type(tool_uses) is not int or tool_uses != 0:
        return None

    verdict = evidence["verdict"]
    if _equals(verdict, "accept") or _equals(verdict, "reject"):
        return verdict
    return None
