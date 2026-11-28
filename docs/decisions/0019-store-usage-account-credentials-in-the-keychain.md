# 0019: Store usage account credentials in the Keychain

## Context

The circus Usage tab shows a card per provider account: several Codex logins, Factory and
OpenCode Go keys, OpenRouter keys. [ADR 0016](0016-keep-local-and-provider-usage-scopes-separate.md)
kept ringleader free of stored credentials by reading each key from the environment or reusing an
agent CLI's login. That covers one account per provider at most, and a desktop app cannot set
environment variables for a command it runs.

## Decision

- Ringleader keeps a list of usage accounts in `usage/accounts.json` under the state dir. An
  account is *added* (a key, or a Codex profile folder under `usage/codex-homes/`) or *detected*
  (the default Claude Code profile's status-line capture, a signed-in default Codex home, a
  provider key in rl's own environment). Detected accounts are ordinary list entries.
- Added keys live in the macOS Keychain, written and read only through `/usr/bin/security`:
  `security -i` with the `add-generic-password -U` command on stdin, `find-generic-password -w`
  to read, `delete-generic-password` to remove, and no `-T`/`-A`. Items therefore belong to the
  `security` binary, not to a Python build, and survive interpreter upgrades without a prompt.
- A secret is never in argv, stdout, stderr, the account list, the report cache or an exception
  message. The list stores a SHA-256 fingerprint of each key for cache lookup.
- Claude stays credential-free: the default profile's account reports its status-line capture.
  Ringleader stores no Claude credential and adds no Claude account.
- A file-backed store exists for tests and `gui_world`. It is honoured only for a path inside a
  directory carrying the `.gui-world` marker.

This supersedes the part of ADR 0016 that says ringleader stores no credentials. Its other
decisions stand, including the environment and agent-login paths of the commands without
`--account`. [ADR 0009](0009-reuse-agent-cli-auth-and-store-no-secrets.md) still governs model
calls: enrichment and harvest never read these keys.

## Consequences

- Off macOS, added key accounts are refused with `credential_store_unavailable`; detected
  accounts still work.
- Crash safety needs care: an add records an intent in the list before storing the key, and
  `account list` deletes the keys and profile folders of intents that never became accounts.
- `security -i` parses its command line itself, so keys are limited to printable ASCII without
  spaces, quotes or backslashes.

See [usage internals](../tech/usage.md#usage-accounts) and the
[JSON contract](../tech/json-contract.md#usage-json-version-1).
