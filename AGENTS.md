# Instructions for coding agents

This file is for a coding agent that works on a client of this SDK.

## Update to 0.6.1 or later: post-quantum upgrade

An update from a version before 0.6.0 includes the post-quantum upgrade. From the cut-over date, each signed call needs a registered post-quantum key. Do these steps in order, from the client's working directory. Details, the action for each error and the rollback: [docs/upgrade-post-quantum.md](docs/upgrade-post-quantum.md).

1. Set the client's pin to `crx-python[pq] @ git+https://github.com/crxfoundation/crx-python@v0.7.0`, then `pip install -r requirements.txt` (or the client's own install command).
2. `python -m crx.pq_check --key-path` prints the path for the key. Make the key once: `python -c "import crx; print(crx.generate_pq_key('<path>').kid)"`.
3. Register the key once per network: `python -c "import time, crx; c = crx.Client(network='testnet', pq_key_file='<path>'); print(c.bind_pq_key(int(time.time()) + 365 * 86400))"`. For mainnet: `network='mainnet', allow_mainnet=True`.
4. Add `CRX_PQ_KEY_FILE=<path>` to the `.env` the client reads, or to the environment of each client process.
5. `python -m crx.pq_check --network testnet` (or `mainnet`) prints `PASS`. The upgrade is complete when it passes on each network the client uses.

## Rules

- Never print, log, commit, upload or paste `pq.key` or the seat key. Print the key id (`.kid`) only.
- Make one post-quantum key per seat wallet, once. Never write a new key over an existing one.
- Bind each key once per network, before any client process uses it. Bind the same key again only to move its expiry.
- Change only the SDK pin, the one-time bind and the `CRX_PQ_KEY_FILE` setting. Make no other change to the client's trading code.
- Report the binding's expiry date in your final message. Write it to no file.
- On an error, use the table in the guide. Do not retry a refused bind in a loop.
