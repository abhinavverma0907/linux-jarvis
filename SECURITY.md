# Security

Jarvis can click and type on a real desktop, so security reports matter.

**Please report privately**, not in a public issue: open the [Security tab](../../security/advisories/new) and choose
"Report a vulnerability". Say what happens, how to reproduce it, and which model you used. This is a personal project, so
I'll answer as soon as I can, but I can't promise a fixed time.

Especially useful:

- getting a risky action done without the confirmation question
- getting past the password-manager, secret-text or private-folder refusals
- content on a web page or in a window that makes Jarvis act without being asked
- private data ending up in a log or being sent somewhere it shouldn't

Already known: the rules are pattern matching and not a sandbox, as the [README](README.md#safety) explains, and any
program running as your user can talk to Jarvis's socket.

Only the latest version on `main` gets fixes.
