# ThinkRelay

[English](README.md) · [初回接続](QUICKSTART.md) · [安全な使い方](SECURITY.md) · [ビルドとテスト](CONTRIBUTING.md)

本人は **Thinking Partner（TP）** と目的と合格条件を決めます。**Hub** が計画を立て、**Spoke A** に実装、**B** に独立テスト、**C** に実験・評価を任せます。Hub が成果を統合して検査を実行し、両方合格した候補を別担当の **Reviewer** が独立審査します。TP が成果を評価し、本人に報告します。

[接続手順の第 10 節](QUICKSTART.md)で、送信せずに判定を試せます。実際の委任には Python API を呼ぶ TP 側の連携処理と、本人による工程の承認が必要です。

**v1.0.0-beta.7 プレリリース**（Python 版番号 `1.0.0b7`）。単一の Linux 端末、同じ OS ユーザー、ローカルファイルシステム、Python 3.12 以上と Git が対象です。Ubuntu で検証しました。ベータ期間中に操作方法や保存形式が変わる可能性があります。

## まずはオフラインで試す

ソースのルートで実行します。アカウントやネットワークは不要です。

```sh
PYTHONPATH="$PWD/src" python3 -BPS -m thinkrelay benchmark
```

一時領域で 6 件の合成シナリオを試します。意図的に返事を欠かせた例が未完了のままになることを確認できます。

## 管理版を導入する

配布ファイルを同じフォルダに置き、信頼できる配布元の照合値と比較します。同梱の一覧だけでは配布元の本人性は確認できません。不一致なら実行を中止します。

```sh
sha256sum -c SHA256SUMS
python3 -IBS thinkrelay-install.pyz --prefix "$HOME/.thinkrelay-beta7" --plan
python3 -IBS thinkrelay-install.pyz --prefix "$HOME/.thinkrelay-beta7"
TR="$HOME/.thinkrelay-beta7/bin/thinkrelay"
"$TR" --version
"$TR" upgrade --check
"$TR" benchmark
```

新しい導入先を Git 管理外に用意します。既存の管理版と作業中の案件はそのまま残します。pip や仮想環境は不要です。wheel の pip 導入だけでは Desktop 接続に必要な管理版ランチャーが入りません。

## できること

- **作業を見る**　普段の Codex で相談し、自分で開いた Claude Desktop の Code 会話で Hub と複数の Spoke の進行を確認します。[接続手順](QUICKSTART.md)を参照してください。
- **承認を引き継ぐ**　TP で個別に承認した Python 実装案と独立 unittest 案を 2 担当に依頼できます。Spoke はツールを使わず文章で提案し、Hub が連絡用コマンドを使います。承認付き依頼の送信には TP 側の連携処理が必要です。
- **自動実行する**　別方式の管理版 CLI ではタスクごとにモデルと effort を選び、ベンダーを分けた独立審査や隔離検査ができます。実行条件は [安全な使い方](SECURITY.md)を確認してください。
- **工程を任せる（実験機能）**　`session prepare --stage` で新しい専用接続を作成します。TP 側の連携処理で複数ファイルの提出、オフライン CPU 検査、長時間ジョブと独立審査を工程ごとに承認します。[手順と制限](QUICKSTART.md)を参照してください。3 担当で開発する場合は第 10 節を参照してください。
- **Codex に独立審査を依頼する（実験機能）**　新しい工程用接続では、全検査合格後に TP が送信を許可された提出物を別ベンダーに渡し、Hub で判定を確認できます。この経路の外部審査は模擬検証のみです。
- **記録を確認する**　`watch` は記録された進捗を閲覧する補助機能です。Desktop の会話をそのまま表示する機能はありません。

受領・完了・検証を区別し、結果が不明なときは再送を保留します。インストールだけでモデルは起動しません。実際に各社のアプリに入力すると、外部送信や利用枠の消費が発生し得ます。

[ベータ版の制限](CHANGELOG.md) · [Apache License 2.0](LICENSE)
