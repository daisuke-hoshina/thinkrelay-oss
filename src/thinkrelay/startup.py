"""Render the Hub invitation without inspecting conversations or login files."""

import os

from .hub_prompt import select_language, startup_prompt


def prompt_details(*, explicit=None, conversation=None, tp_approval=False, stage=False):
    locale = os.getenv("LC_ALL") or os.getenv("LC_MESSAGES") or os.getenv("LANG")
    language = select_language(explicit=explicit, saved=os.getenv("THINKRELAY_LANG"),
                               conversation=conversation, locale=locale)
    text = startup_prompt(language)
    if stage:
        text = ("このフォルダの CLAUDE.md に従い、工程専用の Hub として受信を開始してください。"
                if language == "ja" else "Follow CLAUDE.md and start listening as the stage Hub.")
    elif tp_approval:
        text += ("。この接続では、私がTPで個別に承認したツール不要のPython実装案と独立テスト案の"
                 "2担当に限り、承認記録を照合して進めてください。"
                 if language == "ja" else
                 " For this connection, accept my verified TP approval per request only for two "
                 "tool-free proposals, Python implementation and independent tests.")
    return dict(language=language, text=text,
                requires_prepared_folder=True, launch_authorized=False)


def guide(*, explicit=None, conversation=None, stage=False):
    if stage:
        return (prompt_details(explicit=explicit, conversation=conversation, stage=True)["text"] + "\n").encode()
    prompt = prompt_details(explicit=explicit, conversation=conversation)
    alternative = prompt_details(explicit=prompt["language"], tp_approval=True)["text"]
    if prompt["language"] == "ja":
        lines = ("# Hub の受信を始める", "Claude Desktop の Code でこのフォルダを開き、"
                 "最初にどちらか一行だけを送信してください。",
                 "## 受信のみ", prompt["text"],
                 "## TP での依頼ごとの承認を Hub でも使う", alternative,
                 "受信開始だけでは仕事は発注されません。新着がなくても自動で待ち続けます。"
                 "セッション連動時は Hub の終了で接続が無効になります。"
                 "同じ接続で待機だけが止まった場合は「受信再開」と伝えてください。")
    else:
        lines = ("# Start the Hub", "Open this folder in Claude Desktop’s Code tab. "
                 "Send just one of these lines in the new conversation.",
                 "## Listen only", prompt["text"],
                 "## Accept per-request approval from the TP", alternative,
                 "Listening does not delegate work. The listener stays active while idle. "
                 "A session-linked connection ends when the Hub exits. If only the listener "
                 "stops, send “Resume listening” in the same conversation.")
    return ("\n\n".join(lines) + "\n").encode()
