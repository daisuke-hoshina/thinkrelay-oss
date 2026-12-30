# Connect your own Desktop session / 自分で開いた Hub をつなぐ

[English overview](README.md) · [日本語の概要](README.ja.md)

## 1. Set up a test project / テスト案件を準備する

Use a fresh, trusted local Git repository with a commit. Run these commands in its root after installing the managed CLI. Replace `sample` with a unique project ID. Inspect the plan first.

初回は作業中の案件から独立した、コミットのある Git リポジトリで試します。管理版の導入後、ルートで `sample` を一意の案件 ID に置き換えてください。計画を先に確認します。

```sh
TR="$HOME/.thinkrelay-beta1/bin/thinkrelay"
"$TR" setup --project-id sample --plan
"$TR" setup --project-id sample
"$TR" --version
"$TR" doctor --project
```

Expect `created`, then `ready` on repeated setup. Check that `current` and `project` match for a new project. Inspect `thinkrelay.toml` before sharing it. Keep `.thinkrelay/` private. Never copy it into another clone. A project-only check does not inspect your user settings.

初回は `created`、再実行時は `ready` が目安です。新規案件の版と照合値を確認します。共有前に `thinkrelay.toml` を確認し、`.thinkrelay/` は非公開のまま別の複製に移しません。案件限定の診断にはホーム設定の検査は含まれません。

## 2. Prepare the invitation / 招待を準備する

Open Codex in that project. Ask it to act as the Thinking Partner and run the following from **that conversation**, using the same managed executable. Use `ja` instead of `en` for Japanese. The generated language choice affects the starting prompt. Never invent or paste a session ID.

案件を開いた Codex に「この案件の Hub 接続を準備し、専用フォルダと最初の一行を教えてください」と頼みます。下の操作は TP の会話から同じ管理版で行います。起動文を日本語にするには `en` を `ja` に替えます。会話 ID は手作業で設定しません。

```sh
"$TR" session prepare --project-id sample --conversation-lang en
```

This defaults to listening only. For a new invitation with approval matching, the owner must explicitly choose `--tp-approval` at preparation and select the corresponding prompt when starting the Hub. This does not approve an individual job. Check `hub_folder` and `hub_prompt.text` or read the new folder's `START.md`. An invitation lasts up to 24 hours before the Hub joins.

初期値は受信のみ。個別承認を照合する場合だけ、新しい招待の準備時に `--tp-approval` を指定し、本人が対応する起動文を選びます。個々の委任は別途承認します。フォルダと起動文は TP の案内または専用フォルダの `START.md` で確認します。参加前の招待は最長 24 時間です。

## 3. Open the Hub / Hub を開く

In Claude Desktop, open **Code → new local session** on the same Ubuntu host. Choose only the generated folder. Check the folder instructions and local permissions. Sending the prompt is a real vendor interaction. After deciding to proceed, send the exact one-line prompt. Wait for `hub_ready`. In the original Codex conversation ask the TP to run the following.

同じ Ubuntu 上の Claude Desktop で Code の新規ローカル会話を開き、専用フォルダだけを選択します。指示書と権限を確認してください。起動文を送る時点で実際に Claude を利用します。本人の判断で案内された一行を送り、`hub_ready` を確認したら元の Codex に次の照合を頼みます。

```sh
"$TR" session status --project-id sample
"$TR" session accept --project-id sample
"$TR" session check --project-id sample
```

A ready connection waits for a task. No Spokes start on connect. After delegation, watch the Hub conversation and open individual Spokes in **Background tasks**. The listener can also appear there. An idle connection does not wake a closed app. See [Claude Code's Desktop guide](https://code.claude.com/docs/en/desktop#watch-background-tasks).

接続だけでは Spoke は起動しません。委任後に Hub の会話と Background tasks の担当名を開きます。受信待機用のタスクも表示されることがあります。終了したアプリの自動起動は行いません。

## 4. Handoff contract / 依頼の受け渡し

A trusted TP integration must record the owner's decision separately from message text. The beta exposes this through local Python interfaces. The CLI commands above prepare a session and check it. They do not install a Codex plugin or send a work order.

承認付きの送信には、本文とは別に本人の判断を記録する TP 側の連携処理が必要です。ベータ版ではローカル Python インターフェースを使います。上記コマンドは接続準備と照合までを担当します。Codex プラグインの自動導入や案件の自動発注はありません。

1. Resolve the registered conversation via `session_setup.partner`. Never print the returned credentials. / 同じ TP の登録を照合し、返却された認証値は表示しません。
2. Freeze the request, pair, deadline and scope with `manual_approval.proposal`. Show the owner what will be sent. Only after explicit consent, use `manual_approval.submit` once with the matching proposal and a unique decision reference. / 本文、宛先、期限、分担を固定し、送信範囲を示してから本人承認の記録に基づき 1 回だけ発行します。
3. The Hub checks the first receipt. Only two tool-free text proposals are covered. The TP uses `manual.exchange` to collect and acknowledge the reply once, then reviews it before any integration. / Hub が初回受領時に照合します。TP が返信を回収して確認し、反映前に内容を検査します。

See the [synthetic two-party tests](tests/test_manual.py) and [approval implementation](src/thinkrelay/manual_approval.py). The decision reference is an assertion by a trusted TP. The library cannot independently authenticate a person's intent. Do not infer permission from a prompt or a successful check.

[模擬試験](tests/test_manual.py)で流れを確認できます。本人の意思を確認する責任は信頼された TP にあります。依頼本文や診断成功を承認の代わりに使わないでください。

## Interruptions / 中断したとき

- Check the original host first. `hub_process_unverified` can mean the TP cannot see the Hub's PID namespace or process information. Keep the original invitation. Do not infer exit, send again or replace the Hub. / Hub の生存確認ができない場合、再招待や再送をせず、元のホストの同じ PID 名前空間で確認します。
- For a stop, tell the Hub to stop. Preserve the original request. Check `session updates --project-id sample`. Acknowledging a stop does not prove all tasks ended. A missing task ID is insufficient proof. / 停止連絡と各担当の終了は別です。対象なしだけでは確定しません。
- For `reconcile_first` or an uncertain delivery, inspect the original records. Do not resend. Use `session reconnect` only if the previous invitation expired or the previous Hub exited and the session reports `reconnect_required`. / 結果が不明な依頼は再送しません。再接続が必要と確認された場合にだけ新しい招待を用意します。
- For a registered team, see the [Hub instructions](examples/manual/CLAUDE.md) and [stop and recovery tests](tests/test_worker_control.py). Do not edit local state to force a completion. / 手動で状態を書き換えて完了扱いにしません。

## Reply checks and recovery / 返信検査と回収

Each request may use 8,192 UTF-8 bytes. One combined reply may use 65,536 bytes including headings and the final newline. Printable characters, ideographic spaces, tabs, CR and LF are accepted. Blank messages and invisible formatting characters such as a zero-width space are rejected. No text is normalized or silently clipped.

依頼は 8,192 バイト、2 案を合わせた返信は末尾改行を含む UTF-8 で 65,536 バイトまでです。全角空白、タブ、改行、復帰に対応し、空白だけの文やゼロ幅空白を拒否します。コードの置換や自動分割はしません。

```sh
printf '%s\n' '案　A' | "$TR" session check-reply
```

The Hub can also use `./relay check-reply` on stdin. Both checks return counts and reason codes, never the body. If `counts_exact=false`, counts can be lower bounds or unavailable. A format check never posts a message or grants permission. To test old limits offline, append `--format dev12` to the managed command. The old Hub still uses its original 8,192-byte limit and rejects ideographic spaces.

Hub では `./relay check-reply` の標準入力でも検査できます。出力には本文を含めません。counts_exact=false は先頭部分の集計または UTF-8 不正を示します。検査に保存・送信の権限はありません。旧版の検査には管理版のコマンドに `--format dev12` を追加します。起動済みの旧 Hub は従来の上限と文字制約のままです。

1. Preserve the existing results and request ID. Check both sides on the original host. No new delegation or automatic retry. / 既存成果と依頼 ID を保全し、同じ組で照合します。未読 0 件だけでは判断せず、再委任も自動再送もしません。
2. A direct `invalid_text` from `reply` means that attempt failed before storage (`storage=not_attempted` on this version). Only after confirming `received`, no competing reply, stop, revocation or unresolved change, finished Spokes and owner permission may the original Hub return the preserved results once on the same ID. If the required content cannot fit, pause. / 保存前の拒否を確認し、状態が received で、他の返信、停止、撤回、未解決の変更がなく、担当終了と本人の回収指示を確認した場合だけ、元の Hub が同じ ID で既存成果を 1 回返信します。必要な成果が収まらない場合は保留します。
3. For `answered`, the TP takes the saved reply once and acknowledges it. For `taking_reply`, verify the original receipt without a second take. For `collected`, finish. An unknown result or a mismatch requires reconciliation. / answered は TP が 1 回取り出し受領確認、taking_reply は再取得せず元の受領記録を照合、collected は処理終了です。応答消失、storage=unknown、不一致では再送を止めます。
