"""停止した長時間 CPU ジョブを再開してよいかを判定する純粋関数。

この関数は判定だけを行い、再開そのものは行わない。次の事項は呼出側の責任:
- 新規の再開許可と停止証跡が本物であることの確認
- 計画と保存点の照合値(SHA-256)の再計算
- 資源監視の判定
- 許可を一度限りで消費すること
"""

import re

__all__ = ["can_resume"]

_MAX_SECONDS = 2**63 - 1
_MAX_ATTEMPT = 1_000_000

_JOB_ID = re.compile(r"[a-z][a-z0-9_-]{0,47}")
_SHA256 = re.compile(r"[0-9a-f]{64}")

_SHARED_KEYS = ("job_id", "attempt", "plan_sha256", "checkpoint_sha256")
_GRANT_KEYS = frozenset(
    _SHARED_KEYS + ("expires_at", "approved", "consumed", "revoked")
)
_RECEIPT_KEYS = frozenset(
    _SHARED_KEYS
    + ("state", "all_exited", "outcome_known", "checkpoint_complete")
)


def _has_exact_keys(value, keys):
    """組込み dict で、キーが全て組込み str かつ keys と過不足なく一致するか。"""
    if type(value) is not dict or len(value) != len(keys):
        return False
    # 型の確認を先に終え、派生型の比較処理を呼び出さない。
    if not all(type(key) is str for key in value):
        return False
    return all(key in keys for key in value)


def _is_int_in(value, low, high):
    """組込み int(bool と派生型を除く)で low 以上 high 以下か。"""
    return type(value) is int and low <= value <= high


def _matches(value, pattern):
    """組込み str で、全体が pattern に一致するか。"""
    return type(value) is str and pattern.fullmatch(value) is not None


def _has_valid_identity(record):
    """grant と receipt に共通する先頭4項目の型と形式が正しいか。"""
    return (
        _matches(record["job_id"], _JOB_ID)
        and _is_int_in(record["attempt"], 1, _MAX_ATTEMPT)
        and _matches(record["plan_sha256"], _SHA256)
        and _matches(record["checkpoint_sha256"], _SHA256)
    )


def can_resume(grant, receipt, *, now) -> bool:
    """全ての再開条件を満たす時だけ True、それ以外は False を返す。

    attempt は今回停止した試行の番号、now と expires_at は整数秒。
    入力は変更しない。不正な値やキーの過不足は False とする。
    """
    if not _has_exact_keys(grant, _GRANT_KEYS):
        return False
    if not _has_exact_keys(receipt, _RECEIPT_KEYS):
        return False

    if not _has_valid_identity(grant) or not _has_valid_identity(receipt):
        return False
    if any(grant[key] != receipt[key] for key in _SHARED_KEYS):
        return False

    expires_at = grant["expires_at"]
    if not _is_int_in(now, 0, _MAX_SECONDS):
        return False
    if not _is_int_in(expires_at, 0, _MAX_SECONDS):
        return False
    if now >= expires_at:
        return False

    if grant["approved"] is not True:
        return False
    if grant["consumed"] is not False or grant["revoked"] is not False:
        return False

    state = receipt["state"]
    if type(state) is not str or state != "paused":
        return False
    return (
        receipt["all_exited"] is True
        and receipt["outcome_known"] is True
        and receipt["checkpoint_complete"] is True
    )
