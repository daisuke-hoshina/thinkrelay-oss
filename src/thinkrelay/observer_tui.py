"""Local, read-only terminal view. No keystroke can operate the Hub."""

from contextlib import contextmanager
import json
import os
import select
import shutil
import signal
import sys
import termios
import time
import tty
import unicodedata

from .observer import STAGES, snapshot, _ERRORS
from .validation import Hold, identifier


_ROLES = {"briefs": "Hub / 分担", "implementation": "Spoke / 実装", "test": "Spoke / テスト",
          "review-0": "Reviewer / 審査", "fix": "Spoke / 修正", "review-1": "Reviewer / 再審査",
          "test-0": "隔離テスト", "test-1": "修正版テスト", "hub": "Hub"}
_STATES = {"pending": "開始記録なし", "started": "開始・送信未確認", "preflight": "起動前検査",
           "login_wait": "ログイン利用待ち", "intent": "送信意図あり・応答未確認",
           "not_sent": "未送信", "collected": "回収済み", "stopped": "停止要求",
           "pass": "合格", "fail": "不合格", "reject": "差し戻し", "hold": "保留",
           "revoked": "撤回済み", "unconfirmed": "未完了・稼働未確認",
           "running": "Hub 稼働中", "unverified": "記録を確認できません", "reported": "完了報告あり"}
_PHASE = {"discussion": "協議中", "waiting": "待機", "running": "進行中", "unknown": "結果不明",
          "reported": "報告受領", "verified": "検証済み"}
_COMPACT = {"pre": "圧縮前", "post": "圧縮後", "resume": "復帰照合", "unattended": "自動復帰照合",
            "saved": "保存", "verified": "一致", "refreshed": "再取得", "fresh_only": "原本のみ",
            "skipped": "見送り", "retry": "再照合待ち"}
_SCOPE = {None: "指定", "thread": "観測・スレッド", "request": "観測・リクエスト"}
_TASK = {"briefs": "実装とテストへの分担案", "implementation": "実装ファイル", "test": "独立テスト",
         "review-0": "初回の審査結果", "fix": "指摘を受けた修正版", "review-1": "修正版の審査結果"}


def _clock(stamp):
    return time.strftime("%H:%M:%S", time.localtime(stamp))


def _title(flow):
    if flow.get("review_limit_reached"):
        return "審査否決・修正上限に到達"
    return _STATES[flow["status"]]


def _next_steps(flow):
    """Only fixed instructions. Do not turn a local event into a remote receipt."""
    rows = flow["stages"]
    status = flow["status"]
    if flow.get("review_limit_reached"):
        yield "本人判断  再審査の指摘を確認。自動修正は終了"
    elif status == "reported":
        yield "独立審査に合格  ·  成果の採用は別途判断"
    elif status == "running":
        for row in rows:
            state = row["state"]
            if state not in ("collected", "pending"):
                activity = (_TASK[row["stage"]] + "を待機中（外部到達未確認）"
                            if state == "intent" else _STATES[state])
                yield _ROLES[row["stage"]] + "  " + activity
    elif status == "revoked":
        yield "撤回済み  再送せずに元の記録を照合"
    else:
        for row in rows:
            d = row.get("diagnostic", {})
            if d.get("check", "").endswith("_http_401_authentication_failed"):
                yield "認証拒否  本人が対象の専用ログインを確認。更新しても再送不可"
            elif d.get("stage") == "auth" and d.get("remote_delivery") == "not_sent":
                yield "認証確認で停止  課題は未送信。ログイン元と契約の照合が必要"
            if d.get("remote_delivery") == "unknown":
                yield "外部到達不明  認証を更新しても元の依頼は保留"
        yield "再送せずに元の記録を照合"


def _details(row, briefs):
    if row["stage"] in briefs:
        yield "分担文 › " + briefs[row["stage"]]
    if "lines" in row:
        yield f"提出 › {row['file']}  {row['lines']} 行"
    elif "file" in row:
        yield "提出予定 › " + row["file"]
    if "finding" in row:
        yield "指摘 › " + row["finding"]


def _history(events):
    yield "  履歴  /  新しい順"
    for e in reversed(events):
        yield f"    {_clock(e['time'])}  {_ROLES[e['stage']]}  {_STATES[e['event']]}"


def _flow_lines(flow, trace=False):
    status = flow["status"]
    yield "  " + flow["request_id"] + "   /   " + _title(flow)
    if status == "unverified":
        yield "  記録なし・更新中・不整合の可能性。元の依頼を照合"
        return
    events, rows = flow["events"], flow["stages"]
    latest = events[-1]["time"] if events else flow["created"]
    count = sum(row["state"] == "collected" for row in rows)
    # Don't count planned slots or preflight failures as unconfirmed submissions.
    bar = " ".join("◆" if r["state"] == "collected" else "◇" for r in rows)
    yield f"  {bar}   回収 {count}/{len(rows)}" + ("   未回収 0 件" if count == len(rows) else "")
    if flow["tests"]:
        yield "  隔離テスト   " + " → ".join("合格" if p else "不合格" for p in flow["tests"])
    for hint in _next_steps(flow):
        yield "  › " + hint
    if flow["config_changed"]:
        yield "  現在の設定と異なるため計画時の指定を表示"
    briefs = rows[0].get("briefs", {})
    if flow.get("review_limit_reached") and "finding" in rows[-1]:
        yield "  最終指摘 › " + rows[-1]["finding"]
    yield "  最終記録 " + time.strftime("%m/%d %H:%M:%S", time.localtime(latest)) + (
        f"   開始から {max(0, latest - flow['created'])} 秒" if latest >= flow["created"] else "")
    if trace is True:
        yield from _history(events)
        return
    if not briefs and "file" not in rows[1]:
        yield "  本人用端末で対象を固定し --details で分担文・指摘を表示"
    yield ""
    for row in rows:
        name = row["stage"]
        state = _STATES[row.get("verdict", row["state"])]
        if status != "running" and row["state"] in ("login_wait", "preflight"):
            state += "の記録"
        path = [e["time"] for e in events if e["stage"] == name]
        span = ""
        if path:
            span = "   " + _clock(path[0])
            if row["state"] == "collected" and len(path) > 1:
                span += f" → {_clock(path[-1])}  {max(0, path[-1] - path[0])}秒"
        yield f"  {_ROLES[name]}   ·   {state}{span}"
        for line in _details(row, briefs):
            if name != "review-1" or not flow.get("review_limit_reached"):
                yield "    " + line
        if "reason" in row:
            yield "    理由  " + row["reason"]
        if "diagnostic" in row:
            d = row["diagnostic"]
            yield f"    検査  {d['stage']} / {d['check']}"
            yield f"    CLI 入力  {d['cli_input']}   外部到達  {d['remote_delivery']}"
    yield ""
    yield "  モデル / effort"
    groups = {}
    for row in rows:
        group = (row["model"], row["effort"], row["observation"])
        groups.setdefault(group, []).append(_ROLES[row["stage"]].split(" / ")[1])
    for (model, effort, scope), roles in groups.items():
        yield f"    {'・'.join(roles)}  {_SCOPE[scope]}  {model} / {effort}"
    if trace is None and events:
        yield from _history(events)


def _replayable(view):
    return bool(view and not view["stopped"] and len(view["flows"]) == 1 and not view["omitted"]
                and (view["flows"][0]["status"] == "reported"
                     or view["flows"][0].get("review_limit_reached"))
                and view["flows"][0]["events"])


def _replay_lines(flow, n):
    # Only finished records. No claim to reproduce typing, prompts, or inference.
    events = flow["events"]
    yield f"  記録再生  {n}/{len(events)}  {flow['request_id']}"
    briefs = flow["stages"][0].get("briefs", {})
    rows = {r["stage"]: r for r in flow["stages"]}
    if n == len(events):
        yield "  再生終了  ·  " + _title(flow)
    for e in reversed(events[:n]):
        stage, event = e["stage"], e["event"]
        yield f"  {_clock(e['time'])}   {_ROLES[stage]}   {_STATES[event]}"
        if event in ("collected", "reject", "pass") and stage in rows:
            row = rows[stage]
            yield f"    {row['model']} / {row['effort']}"
            if stage == "briefs":
                for target, instruction in briefs.items():
                    yield f"    {_ROLES[target]} › {instruction}"
            else:
                for line in _details(row, {}):
                    yield "    " + line


def lines(view, trace=False, replay=0):
    yield "  案件  " + view["project_id"] + ("   ■ 案件停止" if view["stopped"] else "")
    if replay and _replayable(view):
        yield from _replay_lines(view["flows"][0], replay)
        return
    p = view["progress"]
    if p:
        pending = p["pending_reports"] if p["pending_reports"] is not None else "不明"
        yield f"  {p['request']}   {_PHASE[p['phase']]}   案件の未回収報告 {pending}"
    for hint in view["compact"]:
        yield ("  Compact  " + hint["product"] + "  " + _COMPACT[hint["stage"]] +
               "  " + _COMPACT[hint["status"]] + "  " + _clock(hint["time"]))
    if not view["flows"]:
        yield "  この作業場所には Hub の依頼記録なし"
        yield "  独立した複製で実行した依頼は、その複製で閲覧"
    if len(view["flows"]) > 1 or view["omitted"]:
        yield "  依頼一覧  /  詳細は --request-id で選択"
        for flow in view["flows"]:
            yield "    " + flow["request_id"] + "   " + _title(flow)
        if view["omitted"]:
            yield f"  ほか {view['omitted']} 件"
    elif view["flows"]:
        yield ""
        yield from _flow_lines(view["flows"][0], trace)


def _wrap(text, width):
    line, used = "", 0
    for c in text:
        size = 2 if unicodedata.east_asian_width(c) in ("W", "F") else 1
        if used + size > width:
            yield line
            used, line = 0, "    " if width > 12 else ""
            used = len(line)
        line += c
        used += size
    yield line


def frame(view, offset, columns, rows, *, color=True, details=False, trace=False, replay=0, paused=False):
    width, height = max(2, columns - 1), max(1, rows - 2)
    body = lines(view, trace, replay) if view else ["  保留  案件と記録を確認できません"]
    content = [part for line in body for part in _wrap(line, width)]
    offset = max(0, min(offset, len(content) - height))
    header = " ThinkRelay  /  " + ("記録再生" if replay else "閲覧専用")
    if details:
        header += "  本人用の詳細"
    controls = ""
    if replay:
        controls = "r 戻る  Space " + ("再開" if paused else "一時停止")
    elif view and len(view["flows"]) == 1 and not view["omitted"]:
        controls = "t 概要" if trace else "t 履歴"
        if _replayable(view):
            controls += "  r 再生"
    footer = f" q 終了  {controls}  j/k 移動  {offset+1}/{len(content)}   表示更新 {_clock(time.time())}"
    screen = []
    for line in content[offset:offset + height]:
        if color:
            if any(word in line for word in ("保留", "停止", "未確認", "差し戻し", "不合格", "撤回",
                                             "否決", "本人判断", "認証拒否", "到達不明")):
                line = "\033[33m" + line + "\033[0m"
            elif line.startswith("  › "):
                line = "\033[1;36m" + line + "\033[0m"
            elif any(word in line for word in ("回収済み", "完了報告あり", "合格")):
                line = "\033[32m" + line + "\033[0m"
        screen.append(line)
    first = next(_wrap(header, width))
    if color:
        first = "\033[1;36m" + first + "\033[0m"
    return "\r\n".join([first, *screen, next(_wrap(footer, width))][:max(1, rows)]), offset


@contextmanager
def _terminal(fd):
    saved = termios.tcgetattr(fd)
    previous = {}

    def leave(*_):
        raise KeyboardInterrupt

    try:
        for sig in (signal.SIGTERM, signal.SIGHUP):
            previous[sig] = signal.signal(sig, leave)
        tty.setcbreak(fd)
        print("\033[?1049h\033[?25l", end="", flush=True)
        yield
    finally:
        try:
            termios.tcsetattr(fd, termios.TCSANOW, saved)
            print("\033[0m\033[?25h\033[?1049l", end="", flush=True)
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)


def _live(root, request_id, details):
    fd = sys.stdin.fileno()
    offset, update, view = 0, 0, None
    trace, replay, paused = False, 0, False
    with _terminal(fd):
        while True:
            if time.monotonic() >= update:
                try:
                    fresh = snapshot(root, request_id, details=details)
                except _ERRORS:
                    fresh = None
                if replay:
                    if not _replayable(fresh) or fresh["flows"] != view["flows"]:
                        replay, offset, paused = 0, 0, False
                    elif not paused:
                        replay = min(replay + 1, len(fresh["flows"][0]["events"]))
                view = fresh  # Never leave the previous success on screen.
                update = time.monotonic() + 1
            screen, offset = frame(view, offset, *shutil.get_terminal_size(), details=details,
                                   color="NO_COLOR" not in os.environ, trace=trace,
                                   replay=replay, paused=paused)
            print("\033[H\033[2J" + screen, end="", flush=True)
            if select.select([fd], [], [], max(0, update - time.monotonic()))[0]:
                key = os.read(fd, 16)
                if not key or key in (b"q", b"Q", b"\x04", b"\x03"):
                    return 0
                if key in (b"j", b"\033[B"):
                    offset += 1
                elif key in (b"k", b"\033[A"):
                    offset -= 1
                elif key == b"g":
                    offset = 0
                elif key == b"t" and not replay:
                    trace, offset = not trace, 0
                elif key == b"r" and _replayable(view):
                    replay, offset, paused, trace = 0 if replay else 1, 0, False, False
                    update = time.monotonic() + 1
                elif key == b" " and replay:
                    paused = not paused


def _feed(root, request_id, role):
    """Append-only output for a shell job. Never stream a payload or a free-form field."""
    seen = set()
    key = None
    while True:
        view = snapshot(root, request_id)
        flow, = view["flows"]
        if view["stopped"] or flow["status"] == "unverified":
            print("案件停止" if view["stopped"] else "依頼記録を確認できません", flush=True)
            return 2
        identity = view["project_id"], flow["request_id"], flow["created"]
        if key is None:
            key = identity
            print(f"ThinkRelay  {key[0]} / {key[1]}  閲覧専用  {role or '全担当'}", flush=True)
        if key != identity:
            raise Hold("observer_unverified", "watch")
        rows = {row["stage"]: row for row in flow["stages"]}
        for event in flow["events"]:
            stage, action = event["stage"], event["event"]
            # Hub owns isolation checks and the final report. The implementation
            # and review roles each keep their initial and second rounds together.
            if role and STAGES.get(stage, "hub") != role:
                continue
            marker = (event["time"], stage, action)
            if marker not in seen:
                seen.add(marker)
                line = f"{_clock(event['time'])}  {_ROLES[stage]}  {_STATES[action]}"
                if stage in rows and action in ("started", "collected", "pass", "reject"):
                    row = rows[stage]
                    scope = None if action == "started" else row["observation"]
                    line += f"  {_SCOPE[scope]}  {row['model']} / {row['effort']}"
                print(line, flush=True)
        if flow["status"] != "running":
            relevant = [r for r in rows.values() if not role or r["role"] == role]
            count = sum(r["state"] == "collected" for r in relevant)
            if not role:
                for hint in _next_steps(flow):
                    print(hint, flush=True)
            print(f"{role or '全担当'}  回収 {count}/{len(relevant)}  依頼全体  {_title(flow)}", flush=True)
            return 0
        time.sleep(1)


def watch(root, *, request_id=None, once=False, as_json=False, details=False, feed=False, role=None):
    if request_id is not None and (not identifier(request_id) or len(request_id) > 60):
        raise Hold("invalid_request", "watch")
    interactive = (sys.stdin is not None and sys.stdin.isatty() and sys.stdout.isatty()
                   and os.environ.get("TERM") != "dumb")
    if details and (not request_id or once or as_json or not interactive):
        raise Hold("private_terminal_required", "watch")
    if feed and (not request_id or once or as_json or details):
        raise Hold("invalid_request", "watch")
    if role is not None and (not feed or role not in STAGES.values()):
        raise Hold("invalid_request", "watch")
    try:
        if feed:
            return _feed(root, request_id, role)
        if interactive and not once and not as_json:
            return _live(root, request_id, details)
        view = snapshot(root, request_id)
        print(json.dumps(view) if as_json else "\n".join(["ThinkRelay  /  閲覧専用", *lines(view, trace=None)]))
        return 2 if any(f["status"] == "unverified" for f in view["flows"]) else 0
    except KeyboardInterrupt:
        return 0
    except (BrokenPipeError, termios.error):
        return 2
    except _ERRORS:
        raise Hold("observer_unverified", "watch") from None
