# ThinkRelay

**One thinking partner. An orchestra of AI agents.**  
[日本語](README.ja.md) · [Start a project](QUICKSTART.md) · [Security](SECURITY.md) · [Build and test](CONTRIBUTING.md)

You agree on a goal and acceptance criteria with your **Thinking Partner**. The **Hub** plans and integrates the change. It assigns implementation, independent tests and an evaluation to three **Spokes**. After both checks pass, a separate **Reviewer** examines the fixed candidate. The Thinking Partner evaluates the result with you.

See [section 10 of the guide](QUICKSTART.md) for an offline comparison and the Python API. Live delegation needs a trusted Thinking Partner integration and an explicitly approved stage.

**v1.0.0-beta.7 prerelease** · Linux, Python 3.12+, Git. Single user, one host, local filesystem. Tested on Ubuntu. The Python package version is `1.0.0b7`. Interfaces and on-disk formats can change. Most CLI help and the generated Hub guide are in Japanese.

## Try the offline demo

From a clean source checkout, run the following at the repository root.

```sh
PYTHONPATH="$PWD/src" python3 -BPS -m thinkrelay benchmark
```

The demo runs six synthetic scenarios in temporary projects. It needs no accounts or network. One deliberately missing reply stays incomplete. This demonstrates why a receipt alone cannot mark a task as finished.

## Install the managed CLI

With the release files in one folder, compare their SHA-256 digests against a trusted release record. The check below verifies the local copies against the accompanying manifest. It cannot authenticate the publisher.

```sh
sha256sum -c SHA256SUMS
python3 -IBS thinkrelay-install.pyz --prefix "$HOME/.thinkrelay-beta7" --plan
python3 -IBS thinkrelay-install.pyz --prefix "$HOME/.thinkrelay-beta7"
TR="$HOME/.thinkrelay-beta7/bin/thinkrelay"
"$TR" --version
"$TR" upgrade --check
"$TR" benchmark
```

Use a fresh prefix outside Git. Leave earlier development installations and active projects in place. The installer needs neither pip nor a virtual environment. A wheel installed with pip alone does not supply the managed launcher needed for Desktop sessions.

## Choose a workflow

| Goal | How it works in this beta |
|---|---|
| Watch the Hub and Spokes | Open a local Claude Desktop Code conversation yourself. Connect a local Codex session as Thinking Partner. Inspect the Hub conversation and its background tasks. See the [connection guide](QUICKSTART.md). |
| Reuse an approval on Desktop | One approved request can authorize two parallel text proposals, a Python implementation and independent unittest tests. The Spokes use no tools. The Hub uses local relay commands. A trusted Thinking Partner integration is required to send approved requests. |
| Delegate a development stage (experimental) | Prepare a fresh pair with `session prepare --stage`. A trusted TP integration can bind multiple file submissions, offline CPU checks, bounded local jobs and review to one explicit decision. [Scope and limitations](QUICKSTART.md). See section 10 for the three-Spoke workflow. |
| Request an independent Codex review (experimental) | With a fresh stage pair, a trusted local TP can send the approved files to a separate vendor after all checks pass. The Hub can track the verdict. Only a simulated external reviewer has been tested. |
| Run an automated team | The separate managed CLI workflow supports explicit models and effort by task, cross-vendor review, isolated checks and recovery. Real execution has additional requirements. Start with `hub check` and review [the boundaries](SECURITY.md). |
| Inspect a recorded run | Use the read-only `watch` command for recorded stages. It does not attach to a vendor's live conversation. |

ThinkRelay keeps a local ledger, distinguishes delivery from completion and holds uncertain results for reconciliation. It does not scrape your chats or start a model when you install it. Vendor applications, accounts and their terms are separate. A live prompt can send data to an external service and consume quota.

[Beta notes](CHANGELOG.md) · Licensed under the Apache License, Version 2.0. See [LICENSE](LICENSE).
