# Security and privacy / 安全な使い方

## Report privately / 問題の報告

Use the repository's **Security → Report a vulnerability** option if enabled. If it is unavailable, ask the maintainer for a private reporting channel without disclosing the issue. Do not post credentials, reproductions containing private code, or exploit details in public issues. Include the version, affected workflow, minimal synthetic example and observed result.

非公開の脆弱性報告機能が有効な場合はそこから連絡してください。無効なら、詳細を書かずに管理者へ非公開の連絡先を確認します。実案件や認証情報を公開せず、版と合成例で再現手順を示してください。

## Trust boundaries / 信頼の範囲

- Single trusted OS user, local Linux filesystem. A terminal, model session or plugin running as you may have the same file permissions. Separate project directories do not isolate hostile processes. Use an independent environment for untrusted code.
- Treat prompts, replies and generated code as untrusted. Review before running. Keep global hooks, application permissions and other projects in mind. Use `doctor --project --include-home --details` to see categories without dumping user configuration. A diagnostic is not permission to execute.
- Local state under `.thinkrelay/`, private Hub folders and client logs may include messages, filenames, decisions and access material. Do not publish, transfer or back them up unprotected. Retain original records until outstanding work is reconciled. Removing a local copy does not erase provider-side history.
- Desktop uses the application's existing login and policy. The Hub uses local commands. A matched TP decision covers one text-only Python proposal and one independent unittest proposal. It cannot grant filesystem, execution or publication permissions. The agent must follow the scope. This protocol does not enforce a vendor sandbox or a billing limit.
- The separate automated CLI path requires supported vendor binaries, valid logins, explicit model settings and Linux isolation support including Bubblewrap. Check `hub check` before considering a real plan. Default models can produce an intentional hold. Review provider settings, costs, files and destinations independently. Do not bypass failed checks, copy credentials, or retry an unknown delivery.

同一の信頼できる OS 利用者が対象です。専用フォルダだけでは権限を分離できません。受信内容や生成コードは実行前に検査してください。台帳、専用フォルダ、アプリの履歴は非公開で扱います。ホームを含めた診断が成功しても実行許可にはなりません。

Desktop では通常のアプリ設定が適用されます。連絡用コマンドは Hub が使います。承認照合の範囲は 2 担当による文章の提案までです。アプリ側のツール実行や請求を強制的に制限する仕組みではありません。利用枠や追加利用設定も本人が確認してください。別方式の CLI 自動実行には対応する公式 CLI、認証、明示したモデル、Bubblewrap 等が必要です。診断の保留を回避せず、到達不明の依頼は再送しません。
