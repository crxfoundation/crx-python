# Upgrade a client to post-quantum sign-in

This guide upgrades an existing crx-python client to post-quantum sign-in. A developer or a coding agent can follow it without help. Do the steps in order. Each step ends with a check. Stop at the first check that fails and follow the section [When a step fails](#when-a-step-fails).

After the upgrade, each signed call carries two signatures: the seat wallet's signature, as before, and an ML-DSA-65 (FIPS 204) signature in the `x-crx-pq-sig` header. The trading code does not change.

## Rules

- Never print, log, commit, upload or paste `pq.key` or the seat key. Never print the object that `crx.generate_pq_key()` returns: it holds the private key. Print its `.kid` only.
- Make one post-quantum key per seat wallet, once. Every process that uses the seat key uses the same `pq.key`.
- Bind each key once per network. Bind the same key again only to move its expiry.
- Change three things only: the SDK pin, the one-time bind, and the `CRX_PQ_KEY_FILE` setting. Make no other change to the client's trading code.

## Before you start

Find three things in the client:

1. The file that pins its dependencies: `requirements.txt`, `pyproject.toml` or similar.
2. How it loads the seat key: `CRX_WALLET_PK_FILE`, `CRX_WALLET_PK` or `key_file=`. The `.env` file in the client's working directory can hold these settings.
3. The network each `crx.Client` uses: `"testnet"` or `"mainnet"`.

Run each command below from the client's working directory, on the machine or in the container that runs the client, so that the SDK reads the same `.env` file and sees the same paths as the client. A relative path in `CRX_WALLET_PK_FILE`, `CRX_PQ_KEY_FILE` or `pq_key_file=` resolves against the working directory of the process.

## 1. Pin the SDK with the `pq` extra

Replace the crx-python line in the dependency file with:

```text
crx-python[pq] @ git+https://github.com/crxfoundation/crx-python@v0.6.1
```

The `pq` extra installs `cryptography>=48`, which holds ML-DSA-65. Then install from that file, so that the file stays the one record of the version:

```bash
pip install -r requirements.txt
```

For a `pyproject.toml`, put the same string in its `dependencies` and run the client's usual install command, for example `pip install .`.

Check:

```bash
python -c "import crx, cryptography; print(crx.__version__, cryptography.__version__)"
```

The first number is `0.6.1` or later. The second is `48` or later. v0.6.0 signs too, but has no self-check (step 5).

## 2. Make the key, once

Use an absolute path for `pq.key`, in the same folder as the seat key file. This command prints that path from the seat key path the client uses (from `.env` or the environment):

```bash
python -c "import os, sys; print(os.path.join(os.path.dirname(os.path.abspath(sys.argv[1])), 'pq.key'))" seat.key
```

When the client runs in a container, run it inside that container: the path must be the one the client's process sees. When the seat key comes from `CRX_WALLET_PK` with no file, use `~/.crx/pq.key`. The commands below write this path as `/path/to/pq.key`.

```bash
python -c "import crx; print(crx.generate_pq_key('/path/to/pq.key').kid)"
```

The command writes the private key with mode 0600 and prints the key id (kid). The kid is public. The command refuses a path that exists: never make a second key over the first. When the folder is inside a git repository, add `pq.key` to `.gitignore`.

Check:

```bash
ls -l /path/to/pq.key
```

The mode reads `-rw-------`.

## 3. Bind the key, once per network

Bind before any client process uses the key: the gateway refuses a post-quantum signature by a key it does not hold. The bind sends the public key to CRX, signed by the seat wallet and by the new key. CRX stores the public key only.

```bash
python -c "import time, crx; c = crx.Client(network='testnet', pq_key_file='/path/to/pq.key'); print(c.bind_pq_key(int(time.time()) + 365 * 86400))"
```

For mainnet, use `crx.Client(network='mainnet', allow_mainnet=True, pq_key_file='/path/to/pq.key')`. A binding holds on one network only: bind on each network the client uses.

`bind_pq_key` returns a dict with `kid`, `alg`, `address`, `chain_id` and `expires_at`. All are public. A repeat bind of the same key returns the same `kid` and moves `expires_at`.

`expires_at` is Unix seconds, after now and at most 366 days ahead. This command prints it as a date:

```bash
python -c "import datetime, sys; print(datetime.datetime.fromtimestamp(int(sys.argv[1]), datetime.timezone.utc))" <expires_at>
```

Record the date in the firm's own runbook or calendar, with a reminder to bind again at least 30 days before it. To bind again, run the same command with the same key: the binding then holds for up to 366 more days. A binding that has expired stops each signed call with `pq_signature_invalid` until you bind the key again.

Check: the answer's `kid` equals the kid from step 2.

### Maker seats

On a taker or viewer seat, the binding takes effect at once. On a maker seat, a new key waits for CRX approval: the bind answer marks the key as pending, and until CRX approves it, the gateway refuses a signature by that key as it refuses an unknown key (`pq_signature_invalid`). CRX states no time for the approval. Until the approval:

- Do not do step 4. The maker's processes keep signing without `pq_key_file`.
- Run `python -m crx.pq_check --network <network> --pq-key-file /path/to/pq.key` once a day. When it prints `PASS`, CRX has approved the key: do step 4.

## 4. Give every Client the key

Add one line to the `.env` file the client already reads, or to the environment of each process that makes a `crx.Client`:

```bash
CRX_PQ_KEY_FILE=/path/to/pq.key
```

Use the absolute path from step 2. Code that passes settings in place of `.env` can pass `pq_key_file="/path/to/pq.key"` to each `crx.Client(...)` instead. Cover every process: traders, makers, workers and scheduled jobs. A machine that holds a copy of the seat key also holds a copy of `pq.key`, with mode 0600. Restart each running process so that it reads the setting.

Check, with the client's network:

```bash
python -c "import crx; print(crx.Client(network='testnet').pq_kid)"
```

It prints the kid from step 2. For mainnet, use `crx.Client(network='mainnet', allow_mainnet=True)`.

## 5. Run the self-check

```bash
python -m crx.pq_check --network testnet
```

For mainnet, pass `--network mainnet`. The check reads the same settings as the client. It confirms that `pq.key` is owner-only and holds an ML-DSA-65 key, that the gateway serves post-quantum sign-in, and that one signed read (`GET /positions`) carries `x-crx-pq-sig` with your kid. It verifies that signature on your machine under the key's public half, and confirms that the gateway answered 200. It prints one line and changes no file.

A pass reads:

```text
PASS post-quantum sign-in: GET /positions answered 200 with x-crx-pq-sig kid <kid>, signature verified (testnet, <gateway host>)
```

Exit code 0 is a pass. Exit code 1 prints `FAIL` and the reason. The upgrade is complete when the check passes on each network the client uses.

## When a step fails

The SDK raises a `crx.CrxError`. Read `e.code` and `e.gateway_code`. Do not retry a refused bind in a loop, and do not make a new key unless the table says so.

| Error | Meaning | Action |
|---|---|---|
| `config` naming `pip install "crx-python[pq]"` | cryptography is older than 48. | Repeat step 1. |
| `config`: the key file is open to other users | Other users can read `pq.key`. | `chmod 600 /path/to/pq.key`. |
| `config`: the key file holds no ML-DSA-65 private key | `pq.key` is not the file step 2 wrote. | Point `CRX_PQ_KEY_FILE` at that file. When that file is lost, do step 2 with a new path, then steps 3 and 4. |
| `pq_signature_required` | CRX requires the post-quantum part and the call carried none. | Set `CRX_PQ_KEY_FILE` for that process (step 4). |
| `pq_signature_invalid` | The key is not bound on this network, its binding expired, `pq.key` is not the bound key, or (maker seat) CRX has not approved the key yet. | Run step 3 with the same key. Its answer names the kid now bound. On a maker seat, see [Maker seats](#maker-seats). |
| `pq_key_refused`, `gateway_code` `pq_key_invalid` | The gateway cannot read the binding: a field, the key or the chain. | Check the network and the SDK version (step 1). Run the self-check; when it reports the key format, do step 2 with a new path, then steps 3 and 4. |
| `pq_key_refused`, `gateway_code` `pq_binding_expired` | `expires_at` is not after now, or is more than 366 days ahead. | Check the machine's clock, then bind with `int(time.time()) + 365 * 86400`. |
| `pq_key_refused`, `gateway_code` `pq_binding_signature_invalid` | The wallet signature or the ML-DSA-65 signature does not verify. | Check that the Client loads the seat key of the approved seat. Run the bind once more. When it fails again, contact CRX. |
| `pq_key_refused`, `gateway_code` `pq_key_not_registered` | CRX holds no approved seat for this wallet on this network. | Check the seat key and the network. Contact CRX to approve the seat. |
| `pq_key_refused`, `gateway_code` `pq_key_cap` | The wallet holds 8 live keys. | Make no new key. Use a `pq.key` that is bound already, or contact CRX to remove unused keys. |
| `gateway_code` `pq_key_exists` (HTTP 409) | The wallet holds another live key, and CRX requires a signature by it to bind a new one. | Use the `pq.key` that is bound already. When it is lost, contact CRX. |
| `gateway_code` `pq_key_revoked` (HTTP 409) | CRX revoked this key. | Do step 2 with a new path, then steps 3 and 4. |
| `gateway_code` `pq_keys_unavailable` (HTTP 503) | The key store is not available. | Run the step again later. |
| `not_found` (HTTP 404) from the bind | This network's gateway does not serve post-quantum sign-in yet. | Stop. Keep the client on its current settings. |

## Roll back

Remove `CRX_PQ_KEY_FILE` from `.env` and the environment, and remove any `pq_key_file=` argument. The SDK then sends the same bytes as before the upgrade. Keep `pq.key` and the pin: setting the line again restores post-quantum sign-in with the same binding.

A rollback holds only while CRX accepts a sign-in without the post-quantum part. Once CRX requires it, a call with no part fails with `pq_signature_required`.

## Not covered

`python -m crx.test_request_worker` reads its own setting, `CRX_PQ_SEED_FILE`: a seed file of 64 hex digits, not `pq.key`. See its `--help`.
