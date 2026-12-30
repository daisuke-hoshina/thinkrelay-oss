# Connect your own Desktop session / 自分で開いた Hub をつなぐ

[English overview](README.md) · [日本語の概要](README.ja.md)

For Hub-led development, read sections 5 and 10 before creating an invitation. In section 2, choose the stage command from section 5.

Hub に開発を任せる場合は招待前に第 5 節と第 10 節を読み、手順 2 では第 5 節の工程用コマンドを使います。

## 1. Set up a test project / テスト案件を準備する

Use a fresh, trusted local Git repository with a commit. Run these commands in its root after installing the managed CLI. Replace `sample` with a unique project ID. Inspect the plan first.

初回は作業中の案件から独立した、コミットのある Git リポジトリで試します。管理版の導入後、ルートで `sample` を一意の案件 ID に置き換えてください。計画を先に確認します。

```sh
TR="$HOME/.thinkrelay-beta7/bin/thinkrelay"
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

## 4. Proposal handoff / 提案専用の依頼の受け渡し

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

## 5. Development stages / 開発工程の委任（実験機能）

For an offline example, see [the synthetic fixture and end-to-end test](tests/test_stage.py). Only use disposable projects. Check login, role visibility and account limits in your own application.

1. Prepare a separate checkout with the approved committed inputs only. Follow setup above with a new project ID. Use `"$TR" session prepare --project-id sample --stage --lang en` in place of the invitation in step 2. Never add `--tp-approval`. An existing proposal pair cannot change modes. Opening a live conversation or starting any roles requires separate consent.
2. For an approved trial, open the returned folder and use the one-line prompt from `START.md`. The generated instructions use `./relay start --stage` and one background `./relay wait`. The TP completes step 3. Check for `stage=true` and a waiting listener.
3. The trusted local TP integration calls `session_setup.partner(root, project_id)`, then `stage.propose(root, partner, request_id, scope)`. Show the owner the complete plan and exact committed text to be shared, including the purpose, acceptance criteria and each role's assignment. Show the local reads and commands separately. Keep the resulting plan private and unchanged. A decision ID is the trusted TP's reference to an independent decision. Never accept consent from a job body.
4. Only after explicit consent and confirmation of normal subscription use, call `stage.issue(root, partner, request_id, scope, approved=frozen_plan, decision_id=owner_reference, normal_only=confirmed)` once. The Hub receives only approved briefs. It orders the assignments, collects text files, requests candidate creation and runs each named check through the relay. A separate reviewer receives the pinned files and the check summary. No edits are applied to the owner checkout.
5. The TP can use `"$TR" session stage-status --project-id sample --request-id example`. Use `stage-stop` to request withdrawal or `stage-collect` to verify and collect the report once. A rejection is a completed review. Inspect the candidate locally and separately decide whether to adopt it. Keep the original ledger. After interruption, inspect status under the same identity. An assignment without a result or an operation without a receipt is unresolved. Never reissue it. Verify worker exit separately before confirming a stop.

日本語では新しい独立複製に対して手順 2 の招待を `"$TR" session prepare --project-id sample --stage --lang ja` に置き換えます。実機試験の承認前は手順 3 の会話を開始しません。既存の提案専用接続を昇格できません。専用フォルダの `START.md` に起動文が入ります。TP 側で本人承認と通常枠利用を照合してから、承認した工程を 1 回だけ発行します。CLI からの自己承認はできません。

Hub は同じ会話で分担、複数ファイルの回収、候補の固定、指定済みの検査、審査を進めます。通常検査の結果は成否と時間のみです。TP は `stage-status` で確認し、`stage-stop` で撤回し、審査後は `stage-collect` で 1 回だけ回収できます。中断時は同じ依頼 ID で照合し、結果不明の操作を繰り返しません。差し戻し時も自動修正しません。採用・反映には別途判断が必要です。

## 6. Stage evidence / 工程ごとの判定

The new TP integration selects protocol v2 by adding this field to the scope **before** preview and owner approval. A fresh `--stage` invitation made by this version is required. The original v1 protocol stays strict. Never edit the previous Hub folder.

```json
{"evidence":{"effort":"requested","tools":"unused","quarantine":true}}
```

- `requested` accepts a recorded effort request when the execution value is unavailable. An observed discrepancy always holds. Select `observed` to require execution evidence. Record the actual request separately from measurements. Missing measurements stay null. Agent-reported model identity is not independent verification.
- `unused` requires a reported tool count of zero for each non-Hub role. Unknown usage or any use holds. Tool availability is recorded separately. Desktop cannot guarantee removal of tools. Do not use this mode where removal is required.
- The Hub can see the TP decision and limits in `./relay stage status ID`. It need not ask again for unchanged scope. This does not check vendor billing or suppress app permission dialogs. Stop on uncertainty or a changed constraint. See the generated `CLAUDE.md` for the complete field names.
- On hold, inspect `session status` and `session stage-status`. A hold can return exit code 2 even after saving unverified text. With explicit quarantine consent, missing effort under strict policy may leave a reply under `unverified`. Only already-started slots in `archive_allowed` may deposit further replies before expiry. `stage.held_files` is a trusted TP read of inert text. No candidate or execution is granted. Keep the original job on hold.

新しい接続で本人承認の前に上記の条件を指定します。effort の指定を確認できる場合に限り、実測が不明でも進める方式です。異なる値を観測した場合は保留します。実測必須なら `observed` を選択します。作業ツールが利用できるかと、実際に使った回数を分けます。0 回の報告を確認できない場合は保留します。アプリの権限制限が必須の案件には使えません。

### Already held replies / 旧会話に残る返答の回収

This optional exception is for replies still available in the original live conversation. Do not use it to request new work. Read [the recovery implementation](src/thinkrelay/stage_recovery.py) and [synthetic tests](tests/test_stage_recovery.py) before authorizing. The new TP library can verify an old registered pair. Use an independent installation of the new library, the original TP identity and checkout, and the exact original request ID. Do not upgrade the old project.

1. Confirm that the producers have ended and that their task IDs and original replies remain available. Only an `unknown` or missing-effort hold before build is eligible. Have the TP preview `stage_recovery.propose(root, partner, rid, slots, expires_at=deadline)`. The original plan may have expired. The new deadline covers data transfer only, up to 30 minutes.
2. Obtain separate owner consent for one transfer, the single exception to the old relay-only command rule, the existing session and original files, and the app's normal subscription usage. With that decision, the trusted TP calls `stage_recovery.prepare(root, partner, rid, slots, approved=preview, decision_id=reference, normal_only=confirmed, workers_ended=ended)`. This creates a separate local receiver. It never sends a message.
3. In the original Hub folder and conversation only, invoke the returned receiver path once, with no arguments. Pass one JSON object on standard input. For example, for one authorized slot, use `{"request_id":"example","returns":{"test":{"task":"original-id","files":{"tests/check.py":"original text"}}}}`. Include exactly the approved slots, task IDs and original file bodies. No logs, shell output, new agents, regeneration or substitutions. If any original data is unavailable, stop.
4. Check `stage_recovery.inspect(root, partner, rid)` before taking any further action. Use `collect=True` only for the authorized TP to read the unverified text locally. Never execute or submit it. A receipt is distinct from verification and original job completion. `stage_recovery.withdraw` revokes an unused transfer. Never retry an uncertain delivery.

旧会話の回収には、元の会話・案件・担当 ID と保存済みの返答が必要です。旧版フォルダを変更せず、別承認で最長 30 分、1 回だけの受信口を作ります。元の Hub から承認された本文だけを一括で渡します。再作成、再委任、検査、採用は許可されません。期限切れの旧依頼は復活しません。原文の同一性は会話側の報告に依存します。

## 7. Short CPU experiments / 短時間の CPU 実験

Use a fresh beta.4 or later stage pair and the v2 evidence policy. See the [offline tests](tests/test_experiment.py) and [runner](src/thinkrelay/experiment.py). On the TP side, place a reviewed, standalone Python script and a synthetic binary input in `.thinkrelay/artifacts/experiments/measure/` under the disposable project. Use owner-only directories (0700) and regular, single-link files named `program.py` and `input.bin` (0600). Keep the program independent of candidate submissions. No symlinks or user-supplied command strings.

In the trusted local TP integration, append a descriptor after the mandatory candidate test, before calling `stage.propose` in section 5. Show the local contract to the owner along with the rest of the plan. Keep the plan local. The preview itself grants no permission.

```python
from thinkrelay import experiment

scope["checks"].append(experiment.describe(
    root, "measure", argv=["sample"], wall_seconds=5,
    memory_mib=128, output_bytes=4096, metrics=["count"],
))
```

- The Hub requests `run` with the next ID only. The runner copies and verifies the pinned OS Python executable, script and input. It runs `/usr/bin/python3 -IBS program.py sample` in an isolated working directory. The script reads `input.bin`. Ensure enough temporary disk space for the full input copy. The 60-second maximum applies to execution. The stage deadline also covers copying.
- The runner discards stderr. Stdout becomes a private artifact under `.thinkrelay/artifacts/experiment-<digest>/output.bin` (up to 1 MiB). Keep the file inert. Treat partial files and any result without a matching ledger receipt as unresolved. Never replay an uncertain operation.
- The optional metrics are `count` (output lines, including a final unterminated line, up to 1,000,000), `progress` (100 on completion) and `passed` (true on successful exit). Use an empty list to disclose no metrics. The status still indicates completion or failure. This short profile has no intermediate progress, checkpoint resume or GPU support.

beta.4 以降の新しい工程用接続で、本人が確認した単独の Python プログラムと合成入力を上記の専用領域に置きます。TP は候補テストの後に実験を追加し、実行条件、送信可能な集計項目、期限を含む計画を本人と照合します。Hub は承認済みの実験 ID だけを選択します。入力を読み取り専用で渡し、出力は最大 1 MiB の非公開ファイルとして保存します。件数は出力行数、進捗率は成功時の 100 のみです。空のリストを指定すると集計値は返りません。工程の成否は伝わります。終了不明の依頼は再実行しません。

## 8. Longer CPU jobs / 長時間の CPU ジョブ

Use a **new beta.5 or later stage pair** with the v2 policy. Follow section 7 for program and input placement. Choose a different operation ID for each job. A compatible TP integration can append a [long job](src/thinkrelay/long_job.py) after the mandatory candidate test before requesting approval.

```python
from thinkrelay import long_job

scope["checks"].append(long_job.describe(
    root, "measure", argv=["sample"], processes=1, monitor="cpu",
    wall_seconds=120, cpu_seconds=10, memory_mib=128,
    output_bytes=4096, metrics=["passed"],
))
```

- The Hub supplies the approved ID only. The runner starts `program.py worker sample` with read-only `input.bin`. With one payload, worker stdout is private binary output. Exit 0 completes the job. Exit 75 requests a cooperative pause with **nonempty** stdout as the checkpoint. Other failures never authorize a resume.
- For `processes=2` the same script also runs as `program.py simulator sample` in a separate sandbox. The parent routes newline-terminated worker requests prefixed with `?` to simulator stdin without the prefix. The worker reads replies from stdin. Flush after each message and consume all replies. Start final output with `!` at the beginning of a line. The prefix is stripped, simulator input closes and the simulator must exit 0. Both payloads receive the same read-only inputs. See [synthetic examples](tests/test_long_job.py).
- The per-attempt wall limit is 1–86,400 seconds, also bounded by stage expiry. For N payloads (1 or 2), each receives a hard CPU limit of `(cpu_seconds - 1) // N` seconds and address-space limit of `memory_mib // N` MiB. Set CPU seconds above N and at most 86,400, memory to 16 × N through 512 MiB. The combined stdout budget including messages and framing is 1 byte through 1 MiB. The available metrics are the same as in section 7. GPU access is unavailable.
- On a pause, the Hub stops advancing. The trusted TP checks the recorded stage and calls `grant = stage.propose_resume(root, partner, rid)` locally. Show the owner the original constraints, attempt and checkpoint digest. **Only with a new owner decision**, call `stage.resume(root, partner, rid, approved=grant, decision_id=fresh_id, normal_only=True)`. Use a new unique decision ID. The TP runs the next local attempt with read-only `checkpoint.bin`. Keep the grant local. Check status in the original pair before advancing. This never extends the original stage expiry or starts an agent.
- A missing receipt, unknown exit, withdrawal, timeout or partial output is unresolved. Do not repeat the operation. The ledger records a new intent before execution and the same pause cannot authorize a second attempt. Preserve the original files and journal.

beta.5 以降の新しい工程用接続と TP 側の連携処理を使います。実験プログラムは本人が事前確認したものに限定し、Hub は承認済みの ID だけを指定します。単独の処理または専用パイプで通信する 2 処理を実行できます。停止時に終了値 75 と空でない保存内容を返し、全処理の終了を照合できた場合だけ、本人の新しい承認で再開できます。異常停止や終了不明時は再開しません。実 GPU へのアクセスはありません。

## 9. Independent Codex review / Codex による独立審査

Experimental TP integration, tested with a **simulated external reviewer**. Start a new project with a fresh `session prepare --stage` invitation. Do not edit or promote an existing pair. The Hub can ask for review. Only the trusted local TP can authorize the adapter.

**Runtime prerequisite.** The isolated Codex adapter currently requires its own private login. Run the trusted TP integration with its process-local `HOME` pointing to that dedicated home and `THINKRELAY_LOGIN_SOURCE=dedicated`. Use the supported CLI and an official sign-in there. Never label a shared home as dedicated or copy credentials. An unset login source is treated as existing and currently stops at `login_refresh_unverified`. Successful Desktop pairing alone does not establish Codex readiness. See [supported runtime layout](src/thinkrelay/runtime_sources.py) and [offline tests](tests/test_stage_codex.py).

新規の工程用接続では、Claude Desktop のログインに加え、外部審査の Codex に独立した専用ログインが必要です。TP の連携処理内だけで専用の `HOME` と `THINKRELAY_LOGIN_SOURCE=dedicated` を明示します。共用ホームの流用や認証情報の複製は避けてください。未指定なら送信前に保留します。

1. Before pairing, set the Claude roles to `claude-code` and the reviewer to `codex` in `thinkrelay.toml`. Specify models and effort. Use `request` observation for Claude and `thread` for Codex. Keep `independent_session = true` and `separation = "vendor"`. Confirm the matching role settings, account, isolated runtime and subscription limits before any real use.
2. Use the v2 evidence settings in section 6. Before the stage preview, set the reviewer's `read` and `write` lists to empty and match its model and effort to the project. For example, when the entire submission consists of two files, add the following to the TP integration.

```python
scope["external_review"] = {
    "adapter": "codex",
    "criteria": "Check the integer range and the tests for both endpoints.",
    "paths": ["clamp.py", "test_clamp.py"],
}
```

3. Obtain explicit approval for the destination, criteria and **all** submitted files in the stage decision. Use an ID matching `[a-z][a-z0-9_-]{0,47}`. Once the candidate is pinned and all checks pass, the Hub assigns the reviewer slot and sees `awaiting_tp`. It can run `./relay stage wait-review ID` once in the background. It must not start another reviewer.
4. On the trusted TP side, use `plan = stage_codex.preview(root, partner, rid)` from [the review bridge](src/thinkrelay/stage_codex.py). Inspect `plan["request"]["prompt"]` locally. The fixed instruction is followed by at most 60 KiB of UTF-8 JSON containing the ID, base, target, criteria, complete submitted files and check success. Keep the plan private. Stop on a scope mismatch or any uncertainty about permission, isolation or billing.
5. Only within that approval and after confirming included usage, the TP may invoke `stage_codex.run(root, partner, rid, approved=plan, normal_only=True)` once. This is a real model call. The Hub checks status on timeout. On `reviewed`, it runs `./relay stage finish ID` once and the TP collects as in section 5. A rejection is a valid review outcome. On interruption, the TP can verify a saved response with `stage_codex.collect(root, partner, rid)`. Leave uncertain results on hold. Never resend or silently switch reviewers.

新規の工程用接続でのみ利用できます。外部審査は模擬検証の段階です。実行前に、本人が OpenAI への送信、審査条件、提出する全ファイルを許可し、TP が本文と通常枠での利用可否を確認します。全検査合格後に Hub が審査を依頼し、TP が別スレッドで最大 1 回だけ実行します。Hub に戻るのは進行状況、観測情報、判定と定型の理由です。結果不明時は保存済みの結果だけを照合し、再送や他の担当への切り替えを行いません。

## 10. Delegate a complete change / 変更全体を Hub に任せる

Use a **stage** connection from section 5. For a first trial, keep the project small and self-contained. The user and Thinking Partner (TP) agree on the outcome and acceptance criteria. The Hub decides the work plan, assigns implementation to A, independent tests to B and an experiment with explicit evaluation criteria to C. The Hub integrates the submissions, runs the two CPU checks and asks a separate Reviewer to judge the same fixed candidate. Open the Code conversation and Background tasks to follow the team.

手順 5 の工程用接続を使います。本人は TP に目的と合格条件を伝えます。Hub が計画・分担・回収・統合を担い、A は実装、B は独立テスト、C は実験と評価を担当します。Hub が検査を 2 件実行し、両方合格した同じ候補を別担当の Reviewer が審査します。Claude Desktop の同じ Code 会話と Background tasks から進行を確認できます。

### Try the logic offline / 送信せずに判定を試す

Run these from the extracted source root. The second command compares decisions on synthetic reports against a verdict-only baseline. Neither command connects to an account or opens a live stage.

配布ソースのルートで実行します。2 本目は合成した報告について、審査結果だけを見る簡易判定と比較します。どちらもログインや実委任は不要です。

```sh
python3 -IBS tests/test_delegation.py
python3 -IBS examples/delegation_evaluation.py
```

### For a trusted TP integration / TP 側の連携処理

This is a Python API in [thinkrelay.delegation](src/thinkrelay/delegation.py). The managed launcher handles setup and the Desktop connection. Your trusted TP integration must explicitly use the matching Python package, check the account and limits, and record the owner's decision. A chat prompt alone does not install that integration.

1. Use the [test fixture](tests/test_delegation.py) as a guide to the fields. Choose the exact Git base, purpose, acceptance criteria, deadline, supported model and effort. Keep `read` limited to text that **every role** may receive. Pin local-only dependencies in `local`. Set separate write paths for `implementation`, `test` and `evaluation`. Local inputs must never be copied into shared briefs or submissions.
2. Pin `test` then `evaluation`. Each check requires `id`, `resource` set to `cpu`, `files`, `argv` and `seconds` (1–60). Include all submitted files and any needed local dependencies. Each check runs its own approved script with `/usr/bin/python3 -IBS`.
3. Call `delegation.preview(root, partner, request_id, spec)` and show the owner exactly what would run and leave the machine. Follow the approval rules in section 5. Use `delegation.issue` once with the unchanged spec, approved plan, decision ID and confirmed normal subscription use. Never silently fall back to a different model or grant tools.
4. Use the original ledger and request ID. After an answer, collect once as in section 5. Pass the trusted collected report and independently verified candidate commit to `delegation.assess(report, target)`. Inspect the actual diff and evidence before adoption. A rejected change needs a new decision and a fresh review after corrections. Reconcile any hold before further action.

TP 側には同じ版の Python API を利用する連携処理が必要です。新しい接続を作るだけでは発行されません。全担当に共有できるファイルとローカル限定の依存ファイルを分け、提出先と CPU 検査 2 件を固定します。TP は計画と送信内容を本人に示し、承認済みの工程を一度だけ発行します。返答を同じ ID で回収し、固定したコミットと照合します。合格でも自動で取り込みません。保留時は再送せずに記録を照合します。

This preset uses a single model and requested effort across roles. It accepts unavailable effort observations and reports of zero tool use under the v2 policy. These reports cannot prove that tools were disabled. It does not select an external Codex reviewer or start a long-running experiment. Sections 8 and 9 describe separate workflows.

この構成は全担当に同じモデルと effort を指定します。観測できない effort は不明のまま扱います。ツール使用 0 回の報告から権限の無効化は判断できません。長時間ジョブと別ベンダー審査は手順 8・9 の別構成です。
