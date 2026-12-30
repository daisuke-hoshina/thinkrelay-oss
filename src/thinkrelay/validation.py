"""v1 の入力検査。判定不能な項目は値を転載せず、参照だけを返す。"""

import os
import re
import stat
from itertools import chain
from pathlib import Path


class Refusal(Exception):
    """引数は理由コードと、一つ以上の根拠の参照。"""


class Hold(Refusal):
    decision = "hold"


class Deny(Refusal):
    decision = "deny"


def fields(obj, ref, *names):
    if not isinstance(obj, dict):
        raise Hold("expected_object", ref)
    for name in names:
        if name not in obj:
            raise Hold("missing_field", f"{ref}.{name}")
    if len(obj) != len(names):
        raise Hold("unknown_field", ref)


def version(obj, ref):
    key = "schema_version"
    if not isinstance(obj, dict) or key not in obj:
        raise Hold("missing_field", f"{ref}.{key}")
    if type(obj[key]) is not int or obj[key] != 1:
        raise Hold("unsupported_version", f"{ref}.{key}")


def identifier(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}", value))


def identifiers(obj, ref, *keys):
    for key in keys:
        if not identifier(obj[key]):
            raise Hold("invalid_id", f"{ref}.{key}")


def generation(value, ref):
    if type(value) is not int or value < 1:
        raise Hold("invalid_generation", ref)


def revision_pair(obj, ref):
    for key in ("base_sha", "target_sha"):
        sha = obj.get(key)
        if not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{40}", sha):
            raise Hold("invalid_revision", f"{ref}.{key}")
    if obj["base_sha"] == obj["target_sha"]:
        raise Hold("empty_diff", ref)


def overlap(left, right):
    return left.is_relative_to(right) or right.is_relative_to(left)


def check_mounts(roots):
    """Linux で全案件の共通の親より下に、案件と重なるマウントを認めない。"""
    evidence = ("registry.projects", "proc.self.mountinfo")
    common_parents = set.intersection(*(set(root.parents) for root in roots))
    found_root = False
    try:
        with open("/proc/self/mountinfo", "rb") as entries:
            for row in entries:
                parts = row.split(b" ", 5)
                if len(parts) != 6 or b" - " not in parts[5] or not row.endswith(b"\n"):
                    raise Hold("unverified_mounts", *evidence)
                # マウント先の列だけを読み取る。空白などは 8 進数でエスケープされる。
                raw = parts[4]
                if not raw.startswith(b"/") or re.search(rb"\\(?!040|011|012|134)", raw):
                    raise Hold("unverified_mounts", *evidence)
                name = re.sub(rb"\\([0-7]{3})", lambda m: bytes([int(m[1], 8)]), raw)
                mount = Path(os.fsdecode(name))
                found_root |= mount == Path("/")
                # 依頼対象の祖先だけでは、他案件側にだけある別名を検出できない。
                if mount not in common_parents and any(overlap(mount, root) for root in roots):
                    raise Hold("mount_boundary", *evidence)
    except OSError:
        raise Hold("unverified_mounts", *evidence) from None
    if not found_root:
        raise Hold("unverified_mounts", *evidence)


def checked_path(value, ref, seen, *, root=None, target=False):
    """登録パスは絶対、許可範囲はルート相対、依頼対象はどちらも可。"""
    if not isinstance(value, str) or len(value) > 4095 or not value.strip() or not value.isprintable():
        raise Hold("invalid_path", ref)
    path = Path(value)
    failure = Deny if target else Hold
    if ".." in path.parts or path.anchor == "//":
        raise failure("unsafe_path", ref)
    if root is None:
        if not path.is_absolute() or path == Path("/"):
            raise Hold("invalid_path", ref)
    else:
        if path.is_absolute() and not target:
            raise Hold("invalid_scope", ref)
        path = root / path
        if not path.is_relative_to(root):
            raise failure("outside_project", ref)

    # resolve() で別案件のリンク先をたどらず、各成分を順番に検査する。
    try:
        for part in chain(reversed(path.parents), [path]):
            info = part.lstat()
            if stat.S_ISLNK(info.st_mode):
                raise failure("symlink", ref)
            # 別名で登録された同一実体を、対象までの途中の階層も含めて検出する。
            key = (info.st_dev, info.st_ino)
            previous, previous_ref = seen.setdefault(key, (part, ref))
            if part != previous:
                raise failure("aliased_path", ref, previous_ref)
        if not stat.S_ISDIR(info.st_mode):
            if not target or not stat.S_ISREG(info.st_mode):
                raise Hold("unsupported_path_type", ref)
            if info.st_nlink != 1:
                raise Deny("shared_file", ref)
    except OSError:
        raise Hold("unverified_path", ref) from None
    return path
