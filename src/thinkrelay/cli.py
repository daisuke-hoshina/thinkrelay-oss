"""権限の照合と、現 Hub による案件内の台帳操作。"""

import argparse
import json
import os
import stat
import sys
from pathlib import Path

from .core import check, result
from .claude_failure import ClaudeFailure
from . import Ledger
from .validation import Hold, Refusal


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate key")
    return obj


def _invalid_number(value):
    raise ValueError("unsupported number")


def _decode(data, ref):
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=_unique,
                          parse_constant=_invalid_number)
    except (ValueError, RecursionError):
        raise Hold("invalid_json", ref) from None


def _read_stdin(missing):
    limit = 4 * 1024 * 1024
    try:
        if sys.stdin is None or sys.stdin.isatty():
            raise Hold(missing, "stdin")
        data = sys.stdin.buffer.read(limit + 1)
    except (OSError, ValueError, AttributeError):
        raise Hold("unreadable_input", "stdin") from None
    if len(data) > limit:
        raise Hold("oversized_input", "stdin")
    return _decode(data, "stdin")


def _load(filename, ref):
    path = Path(filename)
    try:
        if ".." in path.parts or any(parent.is_symlink() for parent in reversed(path.parents)):
            raise Hold("unsafe_input_path", ref)
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise Hold("unsafe_input_file", ref)
        limit = 1024 * 1024
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(path, flags), "rb") as handle:
            data = handle.read(limit + 1)
        if len(data) > limit:
            raise Hold("oversized_input", ref)
        return _decode(data, ref)
    except (OSError, ValueError):
        raise Hold("unreadable_input", ref) from None


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Hold("invalid_arguments", "cli")


def _prompt_options(parser):
    parser.add_argument("--lang", action="append", choices=("ja", "en"),
                        help="今回の Hub 起動文の言語", default=argparse.SUPPRESS)
    parser.add_argument("--conversation-lang", action="append", default=argparse.SUPPRESS,
                        help="TP が伝える会話の言語コード。会話本文は渡さない")


def _arguments(argv):
    parser = _Parser(prog="thinkrelay", allow_abbrev=False)
    parser.add_argument("--version", action="version", version="ThinkRelay 1.0.0b7")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("install", help="ローカルの wheel を専用領域に導入", allow_abbrev=False)
    commands.add_parser("upgrade", help="管理版の更新を確認・計画・適用", allow_abbrev=False)
    commands.add_parser("rollback", help="管理版の直前の版に切り戻す", allow_abbrev=False)
    watch = commands.add_parser("watch", help="Observer でこの案件の進行を閲覧", allow_abbrev=False)
    watch.add_argument("--request-id", action="append", help="Hub の依頼を 1 件に固定")
    watch.add_argument("--once", action="count", default=0, help="一度だけ表示")
    watch.add_argument("--json", action="count", default=0, help="本文を含まない状態を一度だけ出力")
    watch.add_argument("--feed", action="count", default=0,
                       help="指定依頼の進捗を 1 行ずつ追跡。課題本文や担当の回答は含めない")
    watch.add_argument("--role", action="append", choices=("hub", "implementation", "test", "reviewer"),
                       help="--feed で表示する担当を 1 つに絞る")
    watch.add_argument("--details", action="count", default=0,
                       help="指定依頼の分担指示・審査指摘を端末に表示（非公開の内容に注意）")
    hub = commands.add_parser("hub", help="依頼の分割、委任、検証、独立レビュー", allow_abbrev=False)
    jobs = hub.add_subparsers(dest="action", required=True)
    prompt_parser = jobs.add_parser("prompt", help="初回の受信開始文だけを表示", allow_abbrev=False)
    _prompt_options(prompt_parser)
    prompt_parser.add_argument("--tp-approval", action="count", default=0,
                               help="TP で個別に承認する場合の初回文を表示。設定は変更しない")
    jobs.add_parser("check", help="4 担当の設定を起動・認証なしで検査", allow_abbrev=False)
    hub_plan = jobs.add_parser("plan", help="契約の通常枠に限った実行計画を照合。実行には本人の承認が必要", allow_abbrev=False)
    for op in ("run", "resume"):
        jobs.add_parser(op, allow_abbrev=False).add_argument("--approve", required=True, action="append")
    for op in ("status", "stop"):
        jobs.add_parser(op, allow_abbrev=False).add_argument("--request-id", required=True, action="append")
    hooks = commands.add_parser("hooks", help="案件ごとに圧縮時の Hook を登録・確認", allow_abbrev=False)
    actions = hooks.add_subparsers(dest="action", required=True)
    for op in ("plan", "apply", "status", "disable", "handle", "watch"):
        action = actions.add_parser(op, allow_abbrev=False)
        products = ("codex",) if op == "watch" else ("codex", "claude")
        action.add_argument("--product", required=True, choices=products, action="append")
        if op in ("plan", "apply"):
            action.add_argument("--config", required=True, action="append")
            action.add_argument("--auto-resume", action="append_const", const=True,
                                default=argparse.SUPPRESS, help="Codex の再起動後も復帰を照合")
        if op == "apply":
            action.add_argument("--approve", required=True, action="append")
        if op == "handle":
            action.add_argument("--stage", required=True,
                                choices=("pre", "post", "resume", "unattended"), action="append")
    adapter = commands.add_parser("adapter", help="隔離した公式 CLI の起動と照合", allow_abbrev=False)
    acts = adapter.add_subparsers(dest="action", required=True)
    adapter_plan = acts.add_parser("plan", allow_abbrev=False)
    for target in (hub_plan, adapter_plan):
        target.add_argument("--execution", choices=("isolated", "native"), action="append",
                            default=argparse.SUPPRESS, help="Native は条件付き計画のみ")
    native = commands.add_parser("native", help="固定版 CLI のオフライン起動確認", allow_abbrev=False)
    probe = native.add_subparsers(dest="action", required=True).add_parser("probe", allow_abbrev=False)
    probe.add_argument("--adapter", choices=("claude-code", "codex"), action="append", required=True)
    probe.add_argument("--check-separation", dest="mode", action="append_const", const="separation",
                       default=argparse.SUPPRESS, help="読み取り専用の合成ファイルを使って 2 回初期化")
    probe.add_argument("--check-rotation", dest="mode", action="append_const", const="rotation",
                       default=argparse.SUPPRESS, help="合成ファイルの更新を並行する 2 環境で検査")
    probe.add_argument("--check-owner", dest="mode", action="append_const", const="owner",
                       default=argparse.SUPPRESS, help="合成 2 案件の通知の分離・承認・更新時の停止を検査")
    connect = commands.add_parser("connect", help="選択した受信先へのローカル通知", allow_abbrev=False)
    actions = connect.add_subparsers(dest="action", required=True)
    for op in ("plan", "register", "status", "notify", "resume", "wait", "ack", "revoke"):
        actions.add_parser(op, allow_abbrev=False)
    mailbox = commands.add_parser("mailbox", help="TP と Hub のローカル受け渡し（実行なし）",
                                  allow_abbrev=False)
    mail = mailbox.add_subparsers(dest="action", required=True)
    for op in ("init", "plan", "join", "request", "status", "wait", "take", "ack", "reply", "stop"):
        mail.add_parser(op, allow_abbrev=False)
    session = commands.add_parser("session", help="手動で開いた Hub の接続と診断", allow_abbrev=False)
    sessions = session.add_subparsers(dest="action", required=True)
    preview = sessions.add_parser("check-reply", help="標準入力の返信形式だけを検査（保存・送信なし）",
                                  allow_abbrev=False)
    preview.add_argument("--format", action="append", choices=("current", "dev12"),
                         default=argparse.SUPPRESS)
    readiness = sessions.add_parser(
        "check", help="個別承認を受ける前に接続と未回収件数を確認（送信なし）", allow_abbrev=False)
    readiness.add_argument("--project-id", action="append", required=True)
    for op, help_text in (("stage-status", "工程の担当と回収状況を確認"),
                          ("stage-stop", "工程の承認を撤回して停止を要求"),
                          ("stage-collect", "固定候補を照合し工程報告を一度だけ回収"),
                          ("updates", "Hub への直接指示と停止の状態を確認"),
                          ("read-update", "指定した通知の要約と照合値を読む"),
                          ("ack-update", "標準入力の照合値と確認結果で通知を受領"),
                          ("receive-stop", "Hub からの停止連絡だけを受領"),
                          ("confirm-worker", "登録前に停止が届いた担当の終了を標準入力で照合"),
                          ("confirm-stop", "担当の停止を別途確認した TP が照合を完了")):
        step = sessions.add_parser(op, help=help_text, allow_abbrev=False)
        step.add_argument("--project-id", action="append", required=True)
        if op == "updates":
            step.add_argument("--wait", action="append", type=int, default=argparse.SUPPRESS)
        else:
            step.add_argument("--request-id", action="append", required=True)
        if op in ("read-update", "ack-update"):
            step.add_argument("--notice-id", action="append", required=True)
        if op == "confirm-stop":
            step.add_argument("--workers", action="append", choices=("none", "ended"), required=True)
    for op, help_text in (("prepare", "初回の招待を準備、または既存の接続を確認"),
                          ("status", "現在の接続と次の操作を確認"),
                          ("accept", "TP が Hub の参加を確認し、受信をセッションに連動"),
                          ("reconnect", "終了を確認した接続に新しい招待を発行")):
        step = sessions.add_parser(op, help=help_text, allow_abbrev=False)
        step.add_argument("--project-id", action="append", default=argparse.SUPPRESS)
        if op in ("prepare", "reconnect"):
            _prompt_options(step)
            step.add_argument("--stage", action="append_const", const=True, default=argparse.SUPPRESS,
                              help="新しい工程委任専用の招待を準備（工程承認なし）")
            step.add_argument("--tp-approval", action="append_const", const=True, default=argparse.SUPPRESS,
                              help="TP での個別承認を照合する初回プロンプトを表示（依頼の承認なし）")
    peer = actions.add_parser("probe", help="オフラインの検査用受信者を照合", allow_abbrev=False)
    peer.add_argument("--adapter", choices=("claude-code", "codex"), action="append", required=True)
    peer.add_argument("--check-delivery", dest="mode", action="append_const", const="delivery",
                      default=argparse.SUPPRESS, help="使い捨ての案件で受領・再接続・撤回を検査")
    peer.add_argument("--check-existing", dest="mode", action="append_const", const="existing",
                      default=argparse.SUPPRESS, help="隔離内で作成したセッションを別の経路で照合")
    acts.add_parser("run", allow_abbrev=False).add_argument("--approve", action="append", required=True)
    for op in ("status", "stop", "result"):
        acts.add_parser(op, allow_abbrev=False).add_argument("--run-id", required=True, action="append")
    commands.add_parser("benchmark", help="一時領域で合成の統合試験を実施", allow_abbrev=False)
    setup = commands.add_parser("setup", help="Git ルートに案件設定と非公開領域を作成",
                                allow_abbrev=False)
    _prompt_options(setup)
    setup.add_argument("--project-id", action="append", help="新規案件の識別子")
    setup.add_argument("--plan", action="count", default=0, help="書き込まず変更対象を確認")
    doctor = commands.add_parser("doctor", help="案件の実環境または標準入力の一覧を点検",
                                 allow_abbrev=False)
    doctor.add_argument("--project", action="count", default=0, help="現在の Git ルートを検査")
    doctor.add_argument("--peer", action="append", default=[], help="照合する他案件の絶対パス")
    doctor.add_argument("--include-home", action="count", default=0, help="標準の個人設定も検査")
    doctor.add_argument("--check-layout", action="count", default=0,
                        help="--project --include-home と併用。認証内容を読まず CLI・ログインの配置を点検")
    doctor.add_argument("--check-native", action="count", default=0,
                        help="--project --include-home と併用。Native の起動に影響する設定の有無を点検")
    doctor.add_argument("--details", action="count", default=0, help="設定本文を含めず検出箇所と種別を表示")
    doctor.add_argument("--probe-isolation", action="count", default=0,
                        help="空の隔離環境を試験。--check-layout と併用時は製品別に模擬ファイルでも検査")
    shadow = commands.add_parser("shadow", help="標準入力の匿名化された進捗と並行評価の判定を照合",
                                 allow_abbrev=False)
    shadow.add_argument("--strict", action="count", default=0, help="全担当のモデル観測を必須として比較")
    commands.add_parser("routing-demo", help="合成履歴を使い、固定設定とタスク別の選択を比較する",
                        allow_abbrev=False)
    route = commands.add_parser("route", help="登録済みの候補からタスクのモデルと推論強度を提案する",
                                allow_abbrev=False)
    route.add_argument("--config", action="append", required=True)
    commands.add_parser("governance-demo", help="合成の許可と実行記録で起動制御を試す",
                        allow_abbrev=False)
    stop = commands.add_parser("emergency-stop", help="所有者が指定案件の新しい実行を停止する",
                               allow_abbrev=False)
    stop.add_argument("--store", action="append", required=True)
    stop.add_argument("--project-id", action="append", required=True)
    continuity = commands.add_parser("continuity", help="圧縮前に保存し復帰時に原本を照合",
                                     allow_abbrev=False)
    continuity.add_argument("--config", action="append", required=True)
    continuity.add_argument("--stage", action="append", required=True,
                            choices=("pre", "post", "resume", "unattended"))
    continuity.add_argument("--product", choices=("codex", "claude"), action="append",
                            help="製品名のない入力を渡す場合の信頼済み経路")
    continuity.add_argument("--hook-output", action="count", default=0,
                            help="復帰通知だけを SessionStart 形式で出力")
    trial = commands.add_parser("continuity-demo", help="合成案件で記憶継承を試す",
                                allow_abbrev=False)
    trial.add_argument("--product", choices=("codex", "claude"), action="append")
    trial.add_argument("--compare", action="count", default=0)
    demo = commands.add_parser("demo", help="合成案件の委任、差し戻し、再検査を試す",
                               allow_abbrev=False)
    demo.add_argument("--details", action="count", default=0, help="検査証拠・各担当の記録・報告全文を含める")
    mode = demo.add_mutually_exclusive_group()
    mode.add_argument("--pending", action="count", default=0, help="応答が届かない場合の時間監視を試す")
    mode.add_argument("--exchange", action="append", metavar="demo-NAME",
                      help="専用の新規ディレクトリでローカルの担当に判断を委ねる")
    for name, description, extra in [
        ("check", "判定のみ。台帳は開かない", ("request",)),
        ("init", "新規の案件台帳を作成", ()),
        ("receive", "発信元を照合して便を受領", ("sender", "message")),
        ("status", "依頼と子作業の状態を取得", ("request-id",)),
        ("governance-status", "許可の残りと実行状態を確認", ("decision-id",)),
        ("progress", "受領状況と未回収、例外、判断先を照合", ("request-id",)),
        ("pending", "撤回されていない未完了の依頼を取得", ()),
        ("outbox", "送信を待つ便を取得", ()),
        ("recover", "旧処理の停止後、起動中・実行中の試行を照合待ちにする", ()),
    ]:
        command = commands.add_parser(name, help=description, allow_abbrev=False)
        if name == "init":
            _prompt_options(command)
        for key in ("registry", "source", *extra):
            command.add_argument(f"--{key}", required=True, action="append")
    args = vars(parser.parse_args(argv))
    command = args.pop("command")
    if command in ("setup", "init") or (command == "hub" and args["action"] == "prompt"):
        from .startup import prompt_details
        lang = args.pop("lang", [None])
        conversation = args.pop("conversation_lang", [None])
        consent = args.pop("tp_approval", 0)
        if len(lang) != 1 or len(conversation) != 1 or consent > 1:
            raise Hold("duplicate_argument", "cli")
        prompt = prompt_details(explicit=lang[0], conversation=conversation[0], tp_approval=bool(consent))
        if command == "hub":
            return command, dict(action="prompt", text=prompt["text"])
        if command == "init":
            args["hub_prompt"] = [prompt]
    if command == "watch":
        ids = args["request_id"] or []
        roles = args["role"] or []
        if len(ids) > 1 or len(roles) > 1 or any(args[k] > 1 for k in ("once", "json", "details", "feed")):
            raise Hold("duplicate_argument", "cli")
        return command, dict(request_id=ids[0] if ids else None, once=bool(args["once"]),
                             role=roles[0] if roles else None,
                             as_json=bool(args["json"]), details=bool(args["details"]), feed=bool(args["feed"]))
    if command in ("adapter", "hooks", "hub", "native", "connect", "mailbox", "session"):
        action = args.pop("action")
        if any(len(values) != 1 for values in args.values()):
            raise Hold("duplicate_argument", "cli")
        return command, dict(action=action, **{k: v[0] for k, v in args.items()})
    if command == "setup":
        ids = args["project_id"] or []
        if len(ids) > 1 or args["plan"] > 1:
            raise Hold("duplicate_argument", "cli")
        return command, dict(project_id=ids[0] if ids else None, plan=bool(args["plan"]),
                             hub_prompt=prompt)
    if command == "doctor":
        if any(args[k] > 1 for k in ("project", "include_home", "probe_isolation", "details",
                                     "check_layout", "check_native")):
            raise Hold("duplicate_argument", "cli")
        if args["check_native"] and not (args["project"] and args["include_home"]):
            raise Hold("native_requires_project_and_home", "cli")
        if args["check_layout"] and not (args["project"] and args["include_home"]):
            raise Hold("layout_requires_project_and_home", "cli")
        if not args["project"] and any(args[key] for key in ("peer", "include_home", "probe_isolation",
                                                            "details")):
            raise Hold("project_required", "cli")
        return command, dict(project=bool(args["project"]), peers=args["peer"],
                             check_layout=bool(args["check_layout"]), check_native=bool(args["check_native"]),
                             include_home=bool(args["include_home"]), details=bool(args["details"]),
                             probe_isolation=bool(args["probe_isolation"]))
    if command == "shadow":
        if args["strict"] > 1:
            raise Hold("duplicate_argument", "cli")
        return command, dict(strict=bool(args["strict"]))
    if command == "continuity-demo":
        products = args["product"] or ["codex"]
        if len(products) != 1 or args["compare"] > 1:
            raise Hold("duplicate_argument", "cli")
        return command, dict(product=products[0], compare=bool(args["compare"]))
    if command == "continuity":
        route = args["product"] or [None]
        if (len(args["config"]) != 1 or len(args["stage"]) != 1
                or len(route) != 1 or args["hook_output"] > 1):
            raise Hold("duplicate_argument", "cli")
        return command, dict(config=args["config"][0], stage=args["stage"][0],
                             product=route[0], hook_output=bool(args["hook_output"]))
    if command == "demo":
        names = args.pop("exchange")
        if args["details"] > 1 or args["pending"] > 1 or (names and len(names) != 1):
            raise Hold("duplicate_argument", "cli")
        return command, dict(pending=bool(args["pending"]), details=bool(args["details"]),
                             mailbox=names[0] if names else None)
    if any(len(values) != 1 for values in args.values()):
        raise Hold("duplicate_argument", "cli")
    return command, {key: values[0] for key, values in args.items()}


def _operation(command, args, registry, source):
    ledger = Ledger(registry, source, create=command == "init")
    if command == "init":
        return {"initialized": True, "hub_prompt": args["hub_prompt"]}
    if command == "receive":
        sender = _load(args["sender"], "sender")
        message = _load(args["message"], "message")
        return ledger.receive(message, sender)
    if command == "governance-status":
        from .governance import Governance
        return Governance(ledger).status(args["decision_id"])
    if command == "status":
        return ledger.status(args["request_id"])
    if command == "progress":
        return ledger.progress(args["request_id"])
    if command == "pending":
        return {"requests": ledger.pending()}
    if command == "outbox":
        return {"messages": ledger.outbox()}
    if command == "recover":
        return {"unknown": ledger.recover()}
    raise Hold("invalid_arguments", "cli")


def _demo(pending, mailbox, details):
    from subprocess import SubprocessError
    from tempfile import TemporaryDirectory

    from .demo import run
    from .demo_exchange import session_exchange

    try:
        with session_exchange(mailbox, _decode) as exchange, TemporaryDirectory() as temp:
            data = run(Path(temp).resolve() / "demo", pending=pending, exchange=exchange)
            mode = "sessions" if exchange else "synthetic"
            if details:
                return dict(data, mode=mode)
            keys = ("request_id", "state", "complete", "failed_job_ids", "checked_cases",
                    "verdicts", "overlap", "launches", "matched", "uncollected", "reports",
                    "exceptions", "decisions_needed", "protected", "merge_authorized",
                    "push_authorized")
            summary = {key: data[key] for key in keys}
            if pending:
                summary["timeline"] = [
                    {key: row[key] for key in ("seconds", "hub", "investigating", "escalated")}
                    for row in data["timeline"]
                ]
            else:
                summary["failed_case"] = data["failed_case"]
                payload = data["report"]["payload"]
                summary["target_sha"] = payload["snapshot"]["target_sha"]
                summary["changes"] = {key: payload["changes"][key]
                                      for key in ("defect", "correction")}
            return dict(mode=mode, **summary)
    except (OSError, SubprocessError, RuntimeError, ValueError):
        raise Hold("demo_incomplete", "demo") from None


def main(argv=None) -> int:
    source = request = None
    try:
        argv = sys.argv[1:] if argv is None else list(argv)
        if argv[:1] == ["install"]:
            from .installer import install
            return install(argv[1:])
        if argv[:1] in (["upgrade"], ["rollback"]):
            raise Hold("managed_installation_required", "cli")
        command, args = _arguments(argv)
        if command == "session" and args["action"] == "check-reply":
            from .manual import check_reply
            report = check_reply(sys.stdin, legacy=args.get("format") == "dev12")
            print(json.dumps(report))
            return 0 if report["status"] == "clear" else 2
        if command in ("session", "connect", "mailbox") and "_manager.installer" in sys.modules:
            # Older fixed zipapps select the active wheel even for a checkout
            # pinned to another release. Reject before reading any input.
            from .session_release import require_routing
            require_routing()
        if command == "watch":
            from .observer_tui import watch
            return watch(Path.cwd(), **args)
        if command == "hooks":
            from . import project_hooks
            action = args.pop("action")
            if action == "watch":
                from .codex_recovery import watch
                if sys.stdin is None or sys.stdin.isatty():
                    raise Hold("missing_notifications", "stdin")
                print(json.dumps(watch(Path.cwd(), sys.stdin.buffer)))
                return 0
            if action == "handle":
                from .resume_cli import main as resume
                return resume(config=None, hook_output=args["stage"] != "unattended",
                              registered=True, **args)
            if action == "apply":
                args["approval"] = args.pop("approve")
            operation = {"plan": project_hooks.plan, "status": project_hooks.status,
                         "disable": project_hooks.disable, "apply": project_hooks.apply}[action]
            print(json.dumps(operation(Path.cwd(), **args)))
            return 0
        if command == "native" or (command == "connect" and args["action"] == "probe"):
            from . import native_runtime
            mode = args.get("mode", "peer" if command == "connect" else "empty")
            print(json.dumps(native_runtime.probe(Path.cwd(), args["adapter"], mode=mode)))
            return 0
        if command == "connect":
            from . import connect
            notice = connect.execute(Path.cwd(), args["action"], _read_stdin("missing_connect_request"))
            print(json.dumps(notice))
            return 0
        if command == "session":
            from .direct_commands import TP_ACTIONS, tp_update
            if args["action"].startswith("stage-"):
                from .session_setup import partner
                from .stage import partner_command
                root = Path.cwd()
                actor = partner(root, args["project_id"])
                stage_report = partner_command(root, actor, args["action"], args["request_id"])
                print(json.dumps(stage_report))
                return 2 if stage_report.get("hold") else 0
            if args["action"] in TP_ACTIONS:
                from .session_setup import partner
                root = Path.cwd()
                actor = partner(root, args.pop("project_id"))
                if args["action"] in ("ack-update", "confirm-worker"):
                    args["acknowledgement"] = _read_stdin("missing_acknowledgement")
                print(json.dumps(tp_update(root, actor, **args), ensure_ascii=False))
                return 0
            if args["action"] == "check":
                from .session_check import check_session
                report = check_session(Path.cwd(), args["project_id"])
            else:
                from .session_setup import manage
                report = manage(Path.cwd(), **args)
            print(json.dumps(report, ensure_ascii=False))
            return 0 if report["decision"] == "clear" else 2
        if command == "mailbox":
            from . import mailbox
            result_mail = mailbox.execute(Path.cwd(), args["action"], _read_stdin("missing_mailbox_request"))
            print(json.dumps(result_mail))
            return 0
        if command == "hub":
            action = args["action"]
            if action == "prompt":
                print(args["text"])
                return 0
            from . import hub
            if action == "check":
                report = hub.check(Path.cwd())
            elif action in ("status", "stop"):
                report = hub.status(Path.cwd(), args["request_id"], stop=action == "stop")
            else:
                job = _read_stdin("missing_job")
                report = (hub.plan(Path.cwd(), job, execution=args.get("execution", "isolated")) if action == "plan"
                          else hub.run(Path.cwd(), job, args["approve"], resume=action == "resume"))
            print(json.dumps(report, ensure_ascii=False))
            return 2 if report.get("decision") == "hold" else 0
        if command == "adapter":
            from . import adapter
            action = args["action"]
            if action in ("plan", "run"):
                job = _read_stdin("missing_job")
                report = (adapter.plan(Path.cwd(), job, execution=args.get("execution", "isolated")) if action == "plan"
                          else adapter.run(Path.cwd(), job, args["approve"]))
            else:
                report = adapter.status(Path.cwd(), args["run_id"], stop=action == "stop",
                                        result=action == "result")
            print(json.dumps(report, ensure_ascii=False))
            return 2 if report.get("decision") == "hold" else 0
        if command == "emergency-stop":
            from .emergency import emergency_stop
            print(json.dumps(emergency_stop(Path(args["store"]), args["project_id"])))
            return 0
        if command == "setup":
            from .project import setup
            prompt = args.pop("hub_prompt")
            report = setup(Path.cwd(), **args)
            if not args["plan"]:
                report["hub_prompt"] = prompt
            print(json.dumps(report, ensure_ascii=False))
            return 0
        if command == "doctor":
            if args.pop("project") or (sys.stdin is not None and sys.stdin.isatty()):
                from .project_doctor import diagnose_project
                report = diagnose_project(Path.cwd(), **args)
            else:
                from .doctor import diagnose
                report = diagnose(_read_stdin("missing_inventory"))
            print(json.dumps(report, ensure_ascii=False))
            return 0 if report["status"] == "clear" else 2
        if command == "shadow":
            from .shadow import evaluate
            report = evaluate(_read_stdin("missing_trace"), **args)
            print(json.dumps(report))
            return 0
        if command == "benchmark":
            from subprocess import SubprocessError
            from .integrated import run
            try:
                print(json.dumps(run()))
            except (OSError, SubprocessError, RuntimeError, ValueError):
                raise Hold("benchmark_incomplete", "benchmark") from None
            return 0
        if command == "route":
            from .route_cli import propose
            print(json.dumps(propose(_load(args["config"], "config")), ensure_ascii=False))
            return 0
        if command in ("governance-demo", "routing-demo"):
            if command == "routing-demo":
                from .route_demo import run
            else:
                from .control_demo import run
            try:
                print(json.dumps(run()))
            except (OSError, RuntimeError, ValueError):
                raise Hold("demo_incomplete", command) from None
            return 0
        if command == "continuity":
            from .resume_cli import main as resume
            return resume(**args)
        if command == "continuity-demo":
            from .resume_demo import run
            try:
                print(json.dumps(run(**args)))
            except (OSError, RuntimeError, ValueError):
                raise Hold("demo_incomplete", "continuity-demo") from None
            return 0
        if command == "demo":
            print(json.dumps(_demo(**args), ensure_ascii=False))
            return 0
        source = _load(args["source"], "source")
        if command == "check":
            request = _load(args["request"], "request")
        registry = _load(args["registry"], "registry")
        if command == "check":
            response = check(registry, source, request)
        else:
            data = _operation(command, args, registry, source)
            print(json.dumps(data, ensure_ascii=command != "init"))
            return 0
    except Refusal as exc:
        response = result(source, request, exc.decision, *exc.args)
        if isinstance(exc, ClaudeFailure):
            response["diagnostic"] = exc.diagnostic()
            if exc.hub_stage:
                response["hub_stage"] = exc.hub_stage
        if exc.args[0] == "login_changed" and argv[:1] in (["adapter"], ["hub"]):
            from .adapter import login_recovery
            response["recovery"] = login_recovery("check_" + argv[0] + "_status")
    print(json.dumps(response))
    return {"allow": 0, "deny": 1, "hold": 2}[response["decision"]]
