# Security and privacy / 安全な使い方

## Report privately / 問題の報告

Use the repository's **Security → Report a vulnerability** option if enabled. If it is unavailable, ask the maintainer for a private reporting channel without disclosing the issue. Do not post credentials, reproductions containing private code, or exploit details in public issues. Include the version, affected workflow, minimal synthetic example and observed result.

非公開の脆弱性報告機能が有効な場合はそこから連絡してください。無効なら、詳細を書かずに管理者へ非公開の連絡先を確認します。実案件や認証情報を公開せず、版と合成例で再現手順を示してください。

## Trust boundaries / 信頼の範囲

- Single trusted OS user, local Linux filesystem. A terminal, model session or plugin running as you may have the same file permissions. Separate project directories do not isolate hostile processes. Use an independent environment for untrusted code.
- Treat prompts, replies and generated code as untrusted. Review before running. Keep global hooks, application permissions and other projects in mind. Use `doctor --project --include-home --details` to see categories without dumping user configuration. A diagnostic is not permission to execute.
- Local state under `.thinkrelay/`, private Hub folders and client logs may include messages, filenames, decisions and access material. Do not publish, transfer or back them up unprotected. Retain original records until outstanding work is reconciled. Removing a local copy does not erase provider-side history.
- Desktop uses the application's existing login and policy. The Hub uses local commands. With `--tp-approval`, a matched TP decision covers one text-only Python proposal and one independent unittest proposal. It cannot grant filesystem, execution or publication permissions. The agent must follow the scope. This protocol does not enforce a vendor sandbox or a billing limit.
- The separate automated CLI path requires supported vendor binaries, valid logins, explicit model settings and Linux isolation support including Bubblewrap. Check `hub check` before considering a real plan. Default models can produce an intentional hold. Review provider settings, costs, files and destinations independently. Do not bypass failed checks, copy credentials, or retry an unknown delivery.

同一の信頼できる OS 利用者が対象です。専用フォルダだけでは権限を分離できません。受信内容や生成コードは実行前に検査してください。台帳、専用フォルダ、アプリの履歴は非公開で扱います。ホームを含めた診断が成功しても実行許可にはなりません。

Desktop では通常のアプリ設定が適用されます。連絡用コマンドは Hub が使います。従来の `--tp-approval` での承認照合の範囲は 2 担当による文章の提案までです。アプリ側のツール実行や請求を強制的に制限する仕組みではありません。利用枠や追加利用設定も本人が確認してください。別方式の CLI 自動実行には対応する公式 CLI、認証、明示したモデル、Bubblewrap 等が必要です。診断の保留を回避せず、到達不明の依頼は再送しません。

## Stage boundary / 工程委任の境界

- The experimental `--stage` pair trusts the owner, TP, OS user, local Git metadata, system runtime and Desktop permissions. Only the local checker runs inside Bubblewrap. Never grant a Hub unrestricted shell access or place sensitive material in the invitation. Role identity, model, effort and task exit are Hub reports. The relay cannot attest to vendor billing, enforce a separate app's permissions or cancel vendor tasks itself. Stop on uncertainty.
- Use a minimal disposable Git checkout. The private candidate repository contains a copy of the committed base tree. Only declared inputs enter the check directory. Files under `local` are never included in the model brief. Do not use confidential inputs. Check status and duration reveal information, even with both output streams discarded. Inspect the actual content before approving any file. Path checks cannot detect embedded secrets.
- CPU checks use fixed Python or mawk invocations, read-only inputs and a short timeout. No real GPU support, arbitrary shell, automatic merge, publication or push. Review [the implementation](src/thinkrelay/stage_policy.py) before any trial.

工程専用接続で隔離するのはローカル検査です。Desktop の権限、追加利用、実担当の終了は別途確認してください。独立候補には基点のツリーを複製します。ローカル専用の入力や生ログを返信に含めませんが、成否と時間から情報を推測できます。機密情報を扱わず、送信前に内容を確認してください。

### Return-only access

A separate recovery decision is required for an earlier held job. A helper under the owner's home stores an inert JSON payload in its own private journal. Protect this folder like the original ledger. The original task reference, paths, session and pair are checked. No file is materialized in the checkout. A matching receipt digest verifies the data saved by the helper. It cannot prove that the app reproduced the original response exactly. Never infer permission to execute, publish, retry or adopt a recovered file. A revoked or inactive original connection cannot use this path.

The optional CPU job pins the interpreter executable, script, arguments, input and limits. It trusts the local owner, OS libraries, Bubblewrap and prlimit. Use a dedicated disposable project and reviewed code. Never treat aggregate fields, timing or success/failure as leak-proof. A program can encode information in output length or behavior. Only approve fields and data that can be shared under those conditions. Keep private artifacts, the registry and receipts on the original host.

CPU 実験は OS ライブラリとホストの隔離機能を信頼します。実行ファイルを固定しても、件数・時間・成否を通じて情報が伝わる可能性があります。機密データや未確認のプログラムを使わず、非公開の出力を自動実行しないでください。

### Long CPU jobs / 長時間ジョブ

Each approved payload runs in its own Bubblewrap namespace. The parent only supervises its own child handles. CPU and address-space reservations are fixed per payload. They exclude the trusted parent, OS, sandbox setup and temporary storage. Use a disposable local project with enough disk space. The monitor polls the local stage and enforces a separate watchdog. A host outage or lost journal does not prove exit. Synthetic conflicts do not establish real GPU exclusivity.

Checkpoints are private, untrusted bytes. A digest verifies identity only. Use a safe data format, validate it in the approved program and never execute or unpickle a checkpoint. A deliberate pause, aggregate fields and timing can convey data to the model. Review this disclosure explicitly. An interrupted or failed job cannot be resumed using a stray file.

CPU 時間と仮想メモリは実験プログラムごとに分割します。監督処理や一時コピーなど、ホスト全体の消費量は上限の対象外です。保存内容は未検証のデータとして扱い、実行や危険な逆シリアライズを避けてください。中断状態や時間、合否も情報を伝えるため、送信可能な入力だけを使用してください。

### Independent review / 別ベンダーへの審査依頼

An external review sends the full submitted files and criteria to OpenAI. A path allowlist does not detect secrets in their contents. The trusted partner must inspect the final prompt and keep the local plan, approvals and transport metadata private. Experiment inputs, checkpoints and logs are excluded from the review payload. Thread observations describe the adapter's recorded session settings. They cannot prove the provider's internal computation. A review grants no command, experiment or merge authority.

別ベンダーには提出ファイルの全文と審査条件が渡ります。ファイル名の照合だけでは機密情報の混入を防げません。TP は最終本文を確認し、承認情報を含む計画を外部へ出さないでください。審査担当にはコマンド実行、実験、取り込みの権限を与えません。
