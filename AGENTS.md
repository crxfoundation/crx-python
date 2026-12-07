# Instructions for coding agents

This file is for a coding agent that works on a client of this SDK.

## Post-quantum upgrade

To upgrade a client to post-quantum sign-in, follow [docs/upgrade-post-quantum.md](docs/upgrade-post-quantum.md) step by step. The upgrade is complete when `python -m crx.pq_check` prints `PASS` on each network the client uses.

## Rules

- Never print, log, commit, upload or paste `pq.key` or the seat key. Print the key id (`.kid`) only.
- Make one post-quantum key per seat wallet, once. Never write a new key over an existing one.
- Bind each key once per network, before any client process uses it. Bind the same key again only to move its expiry.
- Change only the SDK pin, the one-time bind and the `CRX_PQ_KEY_FILE` setting. Make no other change to the client's trading code.
- On an error, use the table in the guide. Do not retry a refused bind in a loop.
