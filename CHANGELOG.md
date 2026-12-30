# v1.0.0-beta.7

The [Hub-led workflow](QUICKSTART.md) now has a Python API for a trusted Thinking Partner. It binds three distinct assignments, two CPU checks and an independent review to one candidate. Try the [offline comparison](examples/delegation_evaluation.py) without connecting to a model.

This prerelease includes the work from development candidates beta.2 through beta.6 below. Start with a fresh installation and a new stage pair. Preserve active installations and unresolved requests. The external Codex review path remains experimental and has only been checked with a simulated reviewer.

# v1.0.0-beta.6 candidate

Fresh Desktop stage pairs can request an independent Codex review through a trusted local thinking partner. The partner checks the exact outbound content and the pinned candidate before one authorized review. The Hub receives a decision and a short reason code. The bridge has been tested with a simulated reviewer only. See [setup and limits](QUICKSTART.md).

# v1.0.0-beta.5 candidate

Fresh stage pairs support [bounded CPU jobs](QUICKSTART.md) with one worker and an optional simulator. The TP can authorize a new attempt from a verified cooperative pause. The job runner uses synthetic GPU signals in tests only. Existing pairs retain their original scope.

# v1.0.0-beta.4 candidate

Adds a short, fixed Python CPU job to new Desktop stage invitations. A trusted local TP can pin a program and a Git-external input, authorize limits and choose which aggregate fields may leave the runner. The Hub selects a previously approved operation by ID. See [setup and limits](QUICKSTART.md). Existing invitations and projects stay pinned.

# v1.0.0-beta.3 candidate

Adds an opt-in Desktop reporting policy, structured hold reasons, separate evidence for tool use and availability, and a transfer-only receiver for held replies. A live Desktop trial on a synthetic project reached review and collection. Execution effort was unavailable.

# v1.0.0-beta.2 candidate

The experimental stage connection uses a fresh invitation and a separate approval for each stage. The stage ledger covers file submissions, isolated CPU checks and a fixed-candidate review. Verified with synthetic agents. Live Desktop use requires separate validation. The proposal protocol remains available. Keep existing projects pinned.

# v1.0.0-beta.1

Python version identifier: `1.0.0b1`. License: Apache-2.0.

- Connect a user-opened local Hub to a Thinking Partner. Track receipt, pending work, replies and stops per project.
- Review two independent text proposals in Claude Desktop, with one explicit owner decision per request. Use the managed CLI workflow for separate model selection, isolated checks and independent review.
- Check the runtime environment, run offline scenarios, and inspect recorded progress with a read-only terminal view.
- Verify managed installations, pin a release per project and protect active projects during a change of default release.
- Check combined replies offline, preserve ideographic spaces and return up to 65,536 UTF-8 bytes in one reply. Distinguish input rejection from an uncertain save.
- Keep the existing invitation on hold if the TP cannot verify the Hub's process across PID namespaces.

## Limitations and migration

Linux on one host. Manual Desktop verification has used Ubuntu. Mac and remote viewing, control of live vendor tasks, unattended recovery after a client exits and automatic renewal of provider logins are not guaranteed. The beta's new stop logic has been exercised with simulated clients. A real task can exit while a stop is pending.

For earlier development builds use a **new prefix and a separate Git clone**. Their fixed launchers may reject beta version numbers or the license directory. Keep the old prefix for outstanding tasks. Do not copy the private registry. Within a compatible installation, inspect `upgrade --check` and review `upgrade --plan` with a trusted wheel and digest. An upgrade changes the default for new projects. `rollback --plan` previews a return to the previous default. Neither migrates active work or reverts project files.
