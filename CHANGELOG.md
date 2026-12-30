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
