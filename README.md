# CRX Python SDK

From the cut-over date, coming soon, each signed call needs a registered post-quantum key. Set it up once: [Post-quantum sign-in](#post-quantum-sign-in).

Trade FX forwards on CRX from Python.

## Install

```bash
pip install "crx-python[pq] @ git+https://github.com/crxfoundation/crx-python@v0.7.0"
```

The `pq` extra installs cryptography 48 or later, for the post-quantum key.

Python 3.10 or newer.

Hybrid post-quantum TLS (X25519MLKEM768) needs a Python linked to OpenSSL 3.5 or later. `python3 -c "import ssl; print(ssl.OPENSSL_VERSION)"` prints the linked version. A Python with an older OpenSSL connects with classical TLS.

With the `crx` logger at DEBUG, the SDK logs the TLS version of each new connection. Python 3.15 or later also logs the key exchange group. An earlier Python logs the OpenSSL version in place of the group.

## Seat key

Make the seat key on your own machine. Only its address goes to CRX:

```bash
crx-key new
```

It writes a new key to `~/.crx/seat.key` (owner-only on macOS and Linux; on Windows the file takes its folder's access) and prints the address. Enter the address in Discover under Settings › Company details › Trading wallet › Use your own wallet, or send it to CRX. CRX approves the seat for that address. The key never leaves your machine: CRX never asks for it and cannot recover it, so keep an offline backup. `crx-key new PATH` writes elsewhere and refuses a path that exists. `crx-key address [PATH]` prints the address of a key file. In Python: `crx.key.new_key_file(path)` and `crx.key.key_address(path)` return the address.

Set `CRX_WALLET_PK` to the private key of an onboarded seat wallet. To read the key from a file, pass `key_file="seat.key"` or set `CRX_WALLET_PK_FILE`. When other users can open the file and it is yours, the SDK sets it to owner-only (0600) and prints `set seat.key to owner-only (0600)`. It refuses a key file of another user, or one whose mode does not change. The SDK never prints or logs the key. On mainnet, the wallet needs ETH for the network fee of a deposit.

Mainnet needs no RPC of your own: the client sends its chain calls to the gateway's `/rpc` route, authenticated like its other gateway calls. `CRX_RPC` is optional and replaces that route with your own node. A `CRX_RPC` that holds `<` or `>` is ignored.

The client also reads the `CRX_*` settings from a `.env` file in the working directory:

```bash
# .env
CRX_WALLET_PK_FILE=seat.key
```

One `NAME=VALUE` per line; `#` starts a comment; quotes are optional. Nothing is expanded. A name set in the environment wins over the file. A `.env` file with a `CRX_*` line gets the same owner-only rule as a key file.

## Quickstart

Make and register the post-quantum key once, beside the seat key:

```python
import time

import crx

crx.generate_pq_key("/path/to/pq.key")                          # mode 0600; prints nothing
c = crx.Client(network="testnet", pq_key_file="/path/to/pq.key")
print(c.bind_pq_key(int(time.time()) + 365 * 86_400)["kid"])     # once per network
```

Then set `CRX_PQ_KEY_FILE=/path/to/pq.key` for every client process and run the Quickstart:

```bash
CRX_WALLET_PK=0x... CRX_PQ_KEY_FILE=/path/to/pq.key python -m crx.quickstart
```

The script runs the API Quickstart on testnet: deposit, request a quote, accept, read positions and margin, withdraw. With no key set, it asks for the key and hides the input. Each step prints the route it calls and its result:

```text
15:40:18 0x656e3a8c4f1d2b07e9a65c3d4b8f2e1a90c76bed
15:40:42 1/6 Deposit 20000 USDC POST /deposit              -> credited, free 20000.000000
15:40:52 2/6 Request a quote    POST /rfqs                 -> USD/BRL 5.2511, rfq 0x44fd...42f8
15:41:10 3/6 Accept             POST /rfqs/{rfq_id}/accept -> open
15:41:10 4/6 Positions          GET  /positions            -> USD/BRL buy 25000 at 5.2511, open, P&L -1.204512
15:41:10 5/6 Margin (IM)        GET  /balance              -> IM 3059.657629
15:41:34 6/6 Withdraw 1000 USDC POST /withdraw             -> accepted
```

On mainnet, start with the script of the [API Quickstart](https://discover.crxfx.com/api-docs/api-overview) page on Discover. `examples/quickstart.py` is the same script. It deposits 100 USDC and requests a quote for 100 USD of USD/MXN. It accepts the quote at 19.5 or lower, reads the positions and prints the command that withdraws 50 USDC.

## Tasks

Each call signs, checks amounts and reads the status itself. A refusal raises a `crx.CrxError` with a `code` ([Errors](#errors)).

```python
import crx
from datetime import datetime, timedelta, timezone

c = crx.Client(network="mainnet", allow_mainnet=True)  # reads CRX_WALLET_PK

try:
    market = c.market("USD/MXN")
except crx.CrxError as e:
    raise SystemExit(f"No deposit was made: {e}")
settles = market.next_valid_end(2 * 60 * 60)       # the next time that settles, 2 hours ahead or later
latest = datetime.now(timezone.utc) + timedelta(seconds=market.max_tenor_s or 0)
if market.paused or settles > latest:
    raise SystemExit("No deposit was made: USD/MXN has no settlement time open to a new trade.")
print(f"Settlement time: {settles:%Y-%m-%d %H:%M} UTC")

d = c.deposit(100)                                 # USDC from the seat wallet
print(d.status, c.balance().free)

q = c.quote("USD/MXN", "buy", 100, settles=settles)  # one firm quote, nothing accepted
print(q.pair, q.side, q.notional, q.rate, q.settles_at, q.closes_at)
if q.rate <= 19.5:                                 # the most MXN to pay for 1 USD
    t = c.accept(q)                                # accept before q.closes_at
    print(t.status)
else:
    c.reject(q)

for p in c.positions():
    print(p.pair, p.side, p.notional, p.entry_price, p.settles_at, p.unrealized_pnl)
# After the next hourly check: c.withdraw(50), or c.withdraw() for all free collateral.
print(f"Withdraw after {c.next_check():%Y-%m-%d %H:%M} UTC")
```

If no quote arrives or the quote is refused after the deposit, request it again with `c.quote()`, or withdraw the deposit with `c.withdraw()` after the next hourly check. Do not run the full script again: it makes a new deposit. If the withdrawal is refused because the deposit has not settled, request it again after the following check.

`network` is `"testnet"` (default, Avalanche Fuji) or `"mainnet"` (Ethereum). The wallet pays the network fee of a deposit, and CRX sends every other transaction and pays its fee. `unrealized_pnl` is in USDC, from the seat's side.

## Calls

`wait=` on `accept()`, `deposit()`, `withdraw()`, `confirm()` and `test_request()` caps how long the call waits for its result, in seconds. Default: 1800 on testnet, 900 on mainnet.

| Call | Does |
|---|---|
| `health()` | Reads the gateway status with no key. |
| `markets()` | Lists each pair with its session, pause state, notional limits and premium cap, with no key. |
| `market(pair)` | Returns one pair, or raises `market_paused` when this network does not offer it. |
| `next_check()` | Returns the time of the next hourly check, UTC, with no request. |
| `quote(pair, side, notional, settles=)` | Opens an RFQ and returns one firm quote when quoting closes, usually 5 to 10 s after the request. |
| `ask(pair, side, notional, settles=)` | Opens an RFQ and returns at once, and `.quote()` on the result returns the winner when quoting closes, usually 5 to 10 s after the request. |
| `accept(quote)`, `trade(quote)` | Signs the trade, posts it once and waits up to `wait` for `open` or `refused`. |
| `reject(quote)` | Sends nothing, and makes a later `accept()` on the quote's RFQ raise `quote_rejected`. |
| `close_trade(trade_id, to=None, limit=None)` | Closes an open trade with its counterparty, when the gateway offers it and picks the counterparty's answer; else a quote of another seat, or of the seat `to` names, takes over this seat's side. `limit` is the worst close rate this seat takes: the lowest on a buy, the highest on a sell. Past it, nothing is signed (`refused_to_sign`). Waits up to `wait` for `closed` or `refused`; `pending` means that the close can still take effect. |
| `close_requests()`, `answer_close(request, rate)` | Yields each request of a counterparty to close a trade with this seat. `answer_close()` answers one; an answer the gateway picks closes the trade for both seats. |
| `deposit(amount)` | Deposits USDC and waits up to `wait` for it to count in free collateral. A call after an earlier deposit has landed deposits again: after an error or a restart, read `balance()` first. On testnet, it first mints the test USDC the wallet lacks. |
| `withdraw(amount=None)` | Withdraws USDC to the seat wallet, or all free collateral with no amount. |
| `balance()` | Returns collateral, free collateral, margin and withdraw state. |
| `positions()` | Lists open positions with entry price, mark price, mark time and unrealized P&L. The mark and the P&L are `None` with no mark. |
| `trades(after=0, market=False, recover_restore=False)` | Returns the event tape of the seat, oldest first. With `recover_restore=True`, a cursor that the gateway refuses after a service restore reads the tape again from the start, once per call; a second refusal raises `conflict`. |
| `confirmation(trade_id)` | Reads this seat's confirmation for one trade. |
| `confirmations(after=0, limit=100)` | Reads one page of this seat's confirmations. Pass `page.cursor` as `after` for the next page. |
| `add_viewer(addr)`, `remove_viewer(addr)`, `viewers()` | Grants, takes back and lists read access to the seat, for up to 5 wallets. |

`quote()` and `ask()` take the same terms:

| Argument | Values |
|---|---|
| `pair` | `"USD/MXN"`, `"usdmxn"` or `"USD-MXN"`. `"USDC/USDT"` names the API code `USD/UST`: `Quote.pair` returns `USD/UST`, and `crx.pair_label(q.pair)` returns `USDC/USDT`. |
| `side` | `"buy"` or `"sell"`, the seat's side in the base currency. |
| `notional` | Base currency amount, at most 6 decimals, from `Market.min_notional` to `Market.max_notional`. |
| `settles` | The exact UTC time the trade settles. See the forms below. No default. |
| `expiry` | The older form of `settles`: a datetime, a timedelta or unix ms. Pass one of the two. |
| `premium_bps` | Upfront premium, -10000 to 10000, default 0. Above 0 the taker pays. |
| `collateral_wait` | Waits up to this many seconds, default 600, for a new deposit to count. |
| `client_rfq_id` | A caller id for the RFQ, 1 to 128 printable ASCII characters. |

- `settles` takes an exact UTC time: a datetime with a timezone, an ISO 8601 time with `Z` or an offset (`"2026-10-24T15:00Z"`, `"2026-10-24T10:00-05:00"`), or a Unix time in seconds (`1792854000`; an int, a numpy integer or a float).
- The time is sent as given, never moved. It must be at least the pair's shortest tenor (`tenor.min_secs`, 1 h on mainnet) plus 3 minutes from now, outside the next long close and within the longest tenor. Else `bad_request` names the next time that settles in `details["next_time"]`. A request sent again after a collateral refusal is checked again.
- A missing `settles` (with no `expiry`) raises `bad_request`. So does any other value: a tenor (`"1M"`), an hour tenor (`"1H"`), a date (`"2026-12-18"`), a time with no timezone, a bool, or a number in milliseconds.

`Quote.settles_at` is the settlement time, `Quote.expires_at` the quote end, and `Quote.closes_at` the last time to accept (120 s after the request). A signed accept can still open a trade until 120 s after `Quote.rfq["quote_expiry_max"]` (Unix seconds), which can be later than `expires_at`. `accept()` signs only a premium within the market's `max_premium_bps`.

`Trade.status` is `open` or `refused`, or `sending` or `pending` when `wait` ends first. `Deposit.status` is `credited` or `pending`, and `Deposit.counted` is true once the deposit counts in free collateral. `Withdraw.status` is `sending`, `pending` or `accepted` while in progress, and `paid`, `partial`, `refused` or `returned` when final.

A chain reorg can still take back an `open` trade. `Trade.provisional` is true while CRX marks the open provisional. `final` on a `Trade` or `Position` turns true once CRX marks the trade final, and no `trade.retracted` follows.

`trades()` returns `trade.opened`, `trade.refused`, `trade.settled`, `trade.closed`, `trade.closed_out`, `trade.novated`, `trade.retracted`, `trade.final`, `margin.called`, `margin.cured` and the seat's RFQ events. Key trades on `trade_id`. A later `trade.opened` with no `provisional` key replaces a provisional one. `trade.final`, or a `trade.opened` with `final: true`, marks the trade final. `after=` takes the last `Event.seq` read and returns newer events only. `market=True` adds every open RFQ a maker seat receives, with no owner named.

`Event.from_wire()` parses a `trade.confirmation` frame into `Event.confirmation`. The typed confirmation keeps the full response in `.raw`, including fields added by later gateway versions.

## Maker

A maker seat quotes the RFQs other seats open.

```bash
python -m crx.quickstart_maker
```

Set `CRX_WALLET_PK` or `CRX_WALLET_PK_FILE`. The script uses one approved maker account on Ethereum mainnet at `https://api.crxfx.com`, and asks for a missing key with hidden input. Under 20 USDC of free collateral, it deposits the shortfall, at least the 100 USDC minimum deposit. It then calls `test_request()`, quotes the returned `reference_rate` and reads the trade from `positions()` until it is final:

```text
19:22:22 0x7e57de5c4a0c1f3b9e2d58a6c07b41e93f6d0a01
19:27:48 1/4 Deposit        POST /deposit              -> 100 USDC, free 100.000000
19:27:49 2/4 Test request   POST /test-requests        -> USD/MXN sell 100, rfq 0x44fd...42f8
19:27:50 3/4 Quote          POST /rfqs/{rfq_id}/quotes -> quoted 18.493143
19:45:25 4/4 Final position GET  /positions            -> USD/MXN sell 100 at 18.493143, open, final
```

The script exits with success only when the trade is `open` and final. A deposit, trade or finality timeout fails it. `examples/maker.py` runs the same flow.

| Call | Does |
|---|---|
| `test_request()` | Requests a 100 USD USD/MXN test RFQ for this maker and returns an `Rfq` with `reference_rate`. |
| `rfqs()` | Yields the open RFQs the seat can quote, as they arrive. |
| `rfq(rfq_id)` | Returns one RFQ, with the winning quote for its taker or the maker's own quotes. |
| `send_quote(rfq, rate)` | Signs and posts a binding quote, and returns a `MakerQuote`. |
| `confirm(quote, timeout=None)` | Waits for the accept up to `timeout` (default: the quote window), then up to `wait` for the trade. |
| `drop_quote(quote)` | Ends the binding quote at once. |
| `quote_live(price, seconds=3600)` | Quotes each new RFQ at `price(rfq)`, drops every live quote on exit and returns the trades that opened. |

```python
c = crx.Client(network="mainnet", allow_mainnet=True)
rfq = c.test_request()
mq = c.send_quote(rfq, rfq.reference_rate)   # binds the seat until rfq.quote_expiry_max
print(c.confirm(mq).status)
c.quote_live(lambda rfq: "18.49" if rfq.pair == "USD/MXN" else None, seconds=600)
```

`test_request()`: a request lasts 15 minutes. Each RFQ closes after 120 seconds and settles one hour after `request_expires_at`. `pair=` names the market: USD/MXN (default), USD/BRL or USD/PHP; an older gateway refuses `pair=` with 422 `unprocessable_entity`. A repeat call returns the RFQ that still takes quotes, or renews an expired one with the same deadlines, except in the last minute. Once its quote is accepted, the next call opens a new test (no daily limit). While the test capacity is in use, the call fails with `service_unavailable`; request again after an open test settles. `wait` covers a rate limit and a new deposit that does not count yet. On a network without test requests, the code is `test_requests_off`.

`rfqs()`: a seat with no collateral receives no RFQ. `only=` (an `Ask` or an RFQ id) yields that RFQ alone. `after=` (an `Rfq.seq`) starts after that RFQ. With `recover_restore=True`, a cursor that the gateway refuses after a service restore restarts the stream from the start of the tape, once per stream; a second refusal raises `conflict`. The stream ends after `wait=` seconds or when `stop=` is set, and by default never ends.

`send_quote()`: normal RFQs usually take quotes for 5 to 10 seconds. The taker receives one quote. The SDK signs a premium of 0 and the settlement in `rfq.expiry`. Pass `premium_bps=` or `expiry=` (a datetime, unix ms or a timedelta bound) when the rate prices other terms. The call waits until the RFQ's `closes_at` for a new deposit to count. The quote binds the seat until the RFQ's `quote_expiry_max` or a `drop_quote()`. Nothing is signed after the accept. A later quote on the same RFQ replaces the earlier one.

`quote_live()`: `price(rfq)` returns a rate with at most 6 decimals, or `None` to pass. `log=` takes one line per event (default `print`).

The gateway counts a maker live for 15 s after it reads `/trades`. The first maker call starts a background thread that reads `/trades` when the client has read none for 5 s. `Client(keepalive=)` sets the interval, 1 to 10 s, and `None` turns it off. `close()` stops it.

`python -m crx.test_request_worker` accepts dedicated test requests. It requires `--enable`, `--key-file` and `--state-dir`, sends its chain calls to the gateway's `/rpc` route or to `CRX_RPC` when set, and does not renew RFQs.

## Custodian signer

Pass `signer=` in place of a key: `crx.Client(signer=my_custodian, network="testnet")`. The signer has these members:

| Member | Does |
|---|---|
| `address` | The seat wallet. |
| `sign_typed_data(obj)` | Signs the EIP-712 object the SDK built (`eth_signTypedData_v4`). |
| `sign_message(data)` | Signs `data` bytes with EIP-191, for the login. |
| `sign_hash(digest)` | Replaces `sign_typed_data` on a signer that signs only a hash. The SDK first rebuilds and compares the digest. |

The custodian must allow EIP-191 text signing. The client logs in with one signature per 8 h, and again after a restart or revoke on the CRX side. `deposit()`, `send_quote()` and `confirm()` need a local key.

## Post-quantum sign-in

An ML-DSA-65 (FIPS 204) key bound to the seat wallet adds a second signature to each sign-in. Install the SDK with the `pq` extra (cryptography 48 or later), make the key, then bind it once. Step-by-step upgrade of an existing client, error actions and rollback: [docs/upgrade-post-quantum.md](docs/upgrade-post-quantum.md).

```bash
pip install "crx-python[pq] @ git+https://github.com/crxfoundation/crx-python@v0.7.0"
```

```python
import time
import crx

crx.generate_pq_key("pq.key")                   # private key file, mode 0600
c = crx.Client(pq_key_file="pq.key")            # or CRX_PQ_KEY_FILE
c.bind_pq_key(int(time.time()) + 365 * 86_400)  # POST /v1/pq-keys; at most 366 days ahead
```

Each signed call then carries `x-crx-pq-sig: v1 kid=<kid> sig=<base64>`, the ML-DSA-65 signature of the login's EIP-191 digest. Bind the key before other signed calls: the gateway refuses a key it does not hold (`pq_signature_invalid`). Without `pq_key_file`, the SDK sends the same bytes as before.

`python -m crx.pq_check` checks the setup: the key file, the gateway, and one signed read with the post-quantum part. It prints one `PASS` or `FAIL` line and exits 0 or 1.

## Read another wallet (viewer)

The owner grants read access. The viewer passes `account=` with its own key, and can call `balance()`, `positions()` and `trades()` only. Other calls raise `config`.

```python
owner = crx.Client(network="testnet")  # owner key in CRX_WALLET_PK
owner.add_viewer("0x5b38da6a701c568545dcfcb03fcb875f56beddc4")
viewer = crx.Client(key_file="viewer.key", network="testnet", account=owner.address)
print(viewer.balance().free)  # 900.000000
```

## Guardian

A guardian is a wallet that CRX names for a firm. Each manual price waits 2 hours before its write. In that wait the guardian can cancel it, with a reason that the same wallet signs. A cancel writes no price and moves no funds. Pause and desk holds stay with CRX.

Quick Start, in Test mode:

1. Sign in at [discover.crxfx.com/settings/guardian](https://discover.crxfx.com/settings/guardian), connect the wallet in Test mode and join with the invite from CRX.
2. Install the SDK:

   ```bash
   pip install "git+https://github.com/crxfoundation/crx-python@v0.7.0"
   ```

3. Load the guardian wallet. Set the key from a file your firm controls: `export GUARDIAN_KEY="$(cat guardian.key)"`.

   ```python
   import os
   from crx import Guardian
   g = Guardian(key=os.environ["GUARDIAN_KEY"], test=True)
   ```

4. Post a test price 3 % above the reference: `p = g.post_test_price("USD/BRL", off_bp=300)`
5. List the waiting prices, oldest first:

   ```python
   for p in g.proposals():
       print(p.pair, p.price, p.reference, p.diff_bp, p.seconds_left)
   ```

6. Cancel the last one with a reason: `print(g.cancel(p, reason="3 % off Pyth spot"))` prints `Cancelled. Transaction <hash>. Reason recorded.`

Live: drop `test=True` and pass `rpc_url=` or set `CRX_RPC`. Live reads work now. A Live cancel raises `not_guardian` until CRX adds the wallet; adding a wallet and removing one each take 72 hours.

| Call | Returns |
|---|---|
| `proposals()` | Each `Proposal` that waits for its write: `pair`, `kind`, `price`, `price_time` (Unix seconds), `reference`, `diff_bp`, `ready_at` (UTC), `seconds_left`, `proposer`, `tx`. |
| `cancel(p, reason)` | A `Cancel`: `tx`, `reason_recorded`, `reason_error`. One transaction from the wallet; the network fee is in the chain's coin. |
| `record_reason(tx, feed_id, expiry, reason)` | `(recorded, error)`. Sends the reason of a mined cancel again. |
| `history(days=30, pair=None)` | Each `Outcome` of the period, newest first: `cancelled`, `written`, `replaced` or `pending`, with `by`, `outcome_tx`, `outcome_at`, `reason`. A cancel's `by` is the wallet that sent it; its `reason` comes from the portal's history (30 days at most), else `None`. |
| `watch(every=30)` | Yields each new proposal once. No end. |
| `post_test_price(pair, off_bp=0, kind="fixing")` | Test only. A new `Proposal` on the Test venue. `kind`: `fixing`, `final_price` or `steward_mark`. At most 5 open per wallet. |

- `kind` is `fixing`, `final_price`, `steward_mark` or `trade_price`. `pair` is `USD/BRL`, `USD/MXN`, `USDC/USDT`, `EUR/USD`, `USD/INR`, `USD/PHP` or `BTC/USD`. It is `None` for a trade price and for a pair outside this list.
- `reference` is Pyth spot from `hermes_url=` or `CRX_HERMES_URL` when set, else the portal's reference (Pyth spot under 5 minutes old, else the latest CRX print), else the latest CRX print on the chain. `reference_source` is `pyth` or `crx`. `diff_bp` is (price - reference) / reference x 10,000. `post_test_price()` uses the same reference as `proposals()`.
- `cancel()` refuses a trade hold release and the listed mark of a pair with `not_cancellable`, before any send. The reason is 10 to 280 characters on one line.
- The reason goes to `portal_url=` (default `https://discover.crxfx.com`, or `CRX_SAFE_URL`). A reason that is not recorded leaves the cancel in force: `reason_recorded` is `False` and `reason_error` holds the code. `record_reason(c.tx, p.feed_id, p.expiry, reason)` sends it again. A portal that has not read the cancel yet gets the same post again, 3 posts over about 20 seconds.
- The Guardian takes its key from `key=` or `key_file=` only, never from `CRX_WALLET_PK`. Without a key, only the reads work.
- `account=` takes a custody or hardware signer in place of a key: an object with `address`, `sign_transaction(dict)` and `sign_message(SignableMessage)`, as an eth_account `LocalAccount`. The SDK checks each signature before it sends.
- Live and Test addresses are pinned in the SDK. Live (chain 1): core `0x0d716cA9Fc2BFD8c66D2AF2fB38b56D08809A8cc`. The RPC must serve the mode's chain, else `config`.

### Run a price guardian

`crx.guard` runs a guardian as a bot in one line. Each pass reads the manual prices that wait for their write and compares each one with the firm price of its pair. A gap above the tolerance cancels the price at once, with a reason that names both prices, the gap and the tolerance.

1. Install the SDK as in the Quick Start above.
2. Test first: a dry run on the Test venue logs each cancel it would send. It sends nothing and needs no key.

   ```bash
   crx-guardian --price USD/BRL=5.98 --tolerance-bp 50 --dry-run --once
   ```

3. Run the bot with the guardian key file:

   ```python
   import crx
   crx.guard(5.98, 50, pair="USD/BRL", key_file="guardian.key")
   ```

   ```bash
   crx-guardian --key-file guardian.key --price USD/BRL=5.98 --price "USD/MXN=https://prices.example.com/{pair}?at={time}" --tolerance-bp 50
   ```

4. For a running bot, give a function or a URL that takes the time, so each CRX price is compared with your price at the same time:

   ```python
   def price_at(pair, when):         # when: Unix seconds
       return desk.twap(pair, when)  # your 5-minute average up to that time

   crx.guard(price_at, 50, key_file="guardian.key")
   ```

- The Test venue is the default. Live needs `live=True` (`--live`) and an RPC.
- The firm price is a number with `pair=`, a mapping of pair to price, an https URL, or a function that takes the pair, or the pair and a time, and returns a number or `None`. In a URL, `{pair}` becomes the pair, such as `USD/BRL`, and `{time}` becomes the time in Unix seconds. The URL answers a plain number, a JSON number, or JSON with `price` or the pair as a key.
- A function gets the time when its second argument has no default. A function that can be called with the pair alone gets the pair alone. Wrap a decorated function: `lambda pair, when: price_at(pair, when)`. The `START` line shows which sources get the time.
- Return your own 5-minute average up to the given time: the mean of six one-minute prices, the first and the last minute included. This is the rule of the CRX price. A source that returns its price now can cancel a correct price of an earlier settlement time.
- The time by kind (`Proposal.price_time`):

  | `kind` | Time |
  |---|---|
  | `fixing` | The settlement time. |
  | `trade_price` | The settlement time of the trade. The bot reports this kind and does not compare it. |
  | `steward_mark`, `final_price` | The time CRX proposed the price. The proposal does not carry the end of the averaging interval. |

- A fixing is the average of the 5 minutes that end at the settlement time. After an outage it is the first full 5-minute interval in the hour after that time, else the last full one before it. `GET /positions` gives the end of the interval in `calculation_agent_rates[].source_time`, where CRX states it.
- After an outage, a steward mark or a final price is the average of the last clean 5-minute interval before the price source stopped. That interval ends before the given time, and the two prices can differ for that reason alone. Compare with care: when your source had also stopped at that time, return your last full 5-minute average before the stop.
- Gap = |CRX price - firm price| / firm price x 10,000. Above `tolerance_bp`: cancel. At or below: keep. Each pass compares a kept price again while its wait lasts.
- One log line per event, in New York time:
  - `START`: the wallet, the venue, the tolerance, the firm price sources, the pairs that are covered and `NOT COVERED`, and the pass interval.
  - `CANCEL`: the gap passes the tolerance. The line names the cancel transaction and whether the reason was recorded.
  - `KEEP`: the gap is within the tolerance. One line per price.
  - `DRY-RUN`: the gap passes the tolerance; nothing is sent.
  - `NO-PRICE`: no firm price: the function returned `None`, no number above 0 or raised an error, or the URL did not answer or sent no number above 0. The next pass tries again.
  - `FAILED`: the cancel did not go through, for example no ETH for the network fee; the next pass tries again while the wait lasts.
  - `REPORT`: no action. The wallet holds no guardian role, the role does not cover this cancel, the kind is outside the guardian role, or the price is `NOT COVERED`: a trade price, or a pair outside this SDK version. The bot does not compare and does not cancel a price that is not covered.
  - `SKIP`: `NOT COVERED`: no firm price is set for the pair. The bot does not cancel its prices.
  - `LATE`: the 2-hour wait is over; the bot sends no cancel.
  - `ERROR`: the read of the waiting prices failed; the next pass tries again.

  A decision line names the pair, the kind, the CRX price, the firm price, the gap, the tolerance and the transactions. A URL shows as its host only.
- No firm price, or a failed cancel: the next pass tries again while the wait lasts.
- The bot uses the one power of the guardian role: the cancel of a manual price in its wait. A price the role does not cover (a trade price, a trade hold, a wallet with no role) gets a `REPORT` line and no action.
- `once=True` (`--once`) runs one pass and returns the decisions, for a scheduled job. `every=` (`--every`) sets the seconds between passes, 15 by default.
- `crx-guardian` exits 0 when done; 1 on a failed read, or with `--once` on a failed cancel or a missing firm price; 2 on a setup error, shown in one line.

## Propose a change to the Safe

The SDK puts a CRX change in the queue of a CRX Safe. The owners then confirm it in the Safe app. The SDK never confirms.

1. Install:

   ```bash
   pip install "git+https://github.com/crxfoundation/crx-python@v0.7.0"
   ```

2. Set the agent key from the CRX portal: `export CRX_AGENT_KEY="crxca_..."`.
3. Use a delegate key of the Safe, not an owner key. An owner adds the delegate once:

   ```python
   import crx
   crx.SafeProposer(key_file="owner.key").add_delegate(safe, chain_id, "0x<delegate address>")
   ```

4. Propose the change:

   ```python
   r = crx.SafeProposer(key_file="delegate.key").propose("deposits", {"state": "open"})
   print(r.safe_tx_hash, r.queue_url)
   ```

What happens, in order:

1. CRX reviews the change and returns the Safe transaction.
2. The SDK computes the Safe transaction hash (EIP-712) and stops if it differs from the CRX hash.
3. The SDK checks at the Safe Transaction Service that the key is a delegate of the Safe.
4. CRX records the proposal.
5. The SDK signs the hash with the delegate key and posts it to the queue, with 0 confirmations.
6. The owners confirm it in the Safe app. `r.queue_url` opens it.

Test first: `propose(..., dry_run=True)` runs steps 1 to 3 and posts nothing.

The Safe Transaction Service counts the signature of an owner's proposal as that owner's confirmation, and it hides an unsigned proposal from the queue. The SDK therefore refuses an owner key with `owner_key`.

| Call | Returns |
|---|---|
| `propose(action, values, safe="committee", name=None, dry_run=False)` | A `SafeProposal`: `safe_tx_hash`, `safe`, `chain_id`, `nonce`, `title`, `plan`, `queue_url`, `recorded`, `proposed`. `safe` is `committee`, `emergency` or `steward`. Each change and its values are in `actions.json` on the CRX portal. |
| `propose_recorded(safe_tx_hash)` | Queues a proposal that CRX holds, after the same hash check. |
| `propose_tx(safe, chain_id, tx)` | Queues a Safe transaction of the firm's own. `tx` needs `to` and `nonce`. |
| `add_delegate(safe, chain_id, delegate)`, `remove_delegate(safe, chain_id, delegate)` | Owner key only. `remove_delegate` returns `False` when the delegate was not listed. |

- Chains: Ethereum (1), Sepolia (11155111), Base Sepolia (84532), Avalanche (43114). `tx_service_url=` names another Safe Transaction Service.
- The key comes from `key=`, `key_file=` or `account=`, never from `CRX_WALLET_PK`. `account=` takes an object with `address` and `sign_typed_data` or `sign_hash`.
- `url=` names the CRX portal (default `https://discover.crxfx.com`).

| Code | What to do |
|---|---|
| `hash_mismatch` | Do not propose. Send `details` to CRX. |
| `owner_key` | Add a delegate with `add_delegate()` and propose with the delegate key. |
| `not_delegate` | An owner adds the key with `add_delegate()`. |
| `change_not_now`, `safe_changed` | Review the change again. |
| `already_waiting` | Confirm the waiting proposal in the Safe app. |
| `chain_not_served` | Use a listed chain, or pass `tx_service_url=`. |
| `safe_not_indexed` | Call again when the Safe Transaction Service lists the Safe. |
| `service_refused` | Fix what the message names. |
| `unauthorized` | Check the agent key. |

## Errors

Every error is a `crx.CrxError`. Branch on `.code`. Show `str(e)`: on a gateway refusal it is the gateway's `message`. When the gateway names a time to call again, `details["retry_after_secs"]` holds the wait in seconds and `details["time_utc"]` the UTC time (`17:05 UTC`). `except crx.NoQuotes` also catches `rfq_cancelled`, `except crx.Declined` catches `rate_out_of_band` and `mark_unavailable`, and `except crx.ServerError` catches `service_unavailable`.

| Code | What to do |
|---|---|
| `config` | Fix the client setup the message names: key, network, `allow_mainnet` or RPC. |
| `bad_request` | Fix the argument the message names. |
| `not_whitelisted`, `seat_not_ready` | Finish onboarding the seat. |
| `seat_cannot_sign` | Use an EOA or MPC address. A contract wallet cannot sign trades. |
| `market_paused` | Wait until `markets()` shows the pair live. |
| `platform_paused` | Trading is paused. Request a new quote later. |
| `below_min`, `above_max` | Change the notional. From `withdraw()` with no amount, free collateral is under 1 USDC. |
| `insufficient_collateral` | Deposit more, or withdraw at most `details["free"]` when `withdraw()` raised it. |
| `no_quotes`, `rfq_cancelled`, `quote_expired`, `quote_rejected`, `quote_not_yours`, `rate_out_of_band` | Request a new quote. `rfq_cancelled.reason` names why. |
| `mark_unavailable` | From `accept()`, after a signed accept: call it again with the same quote until the trade reads `open` or `refused`. Request a new quote only when it reads `refused`. When nothing was signed, request a new quote later. From `withdraw()`: call it again later. |
| `service_unavailable` | From `accept()`, after a signed accept: the trade may still open. Call it again with the same quote until the trade reads `open` or `refused`, before you accept another quote. Else call again later. |
| `own_round_open` | Wait until the seat's last round closes. |
| `quote_dropped` | Pass `.best`, the best live quote on the same RFQ, to `accept()` when it is not `None`. |
| `trade_unknown` | Do not trade again. `accept()` with the first quote reads its trade and signs nothing. After a restart, read `trades()` or `positions()` after the time the message names, 120 s after the RFQ's `quote_expiry_max`. |
| `earlier_outcome` | Read the earlier call's answer in `details`, then call again. |
| `quote_lost`, `quote_window_closed`, `leg_id_taken` | Quote again, or quote the next RFQ. `quote_lost.reason` is `another_maker`, `expired`, `cancelled`, `dropped` or `timeout`. After `timeout` the quote can still be accepted: call `confirm()` again, or read `GET /trades`. |
| `leg_live` | Quote again, or call `drop_quote(rfq, leg_id=err.leg_id)`. |
| `quote_format_outdated` | Update the SDK. |
| `pq_signature_required` | Pass `pq_key_file=` and bind the key with `bind_pq_key()`. |
| `pq_signature_invalid` | Bind the key with `bind_pq_key()`, or bind it again when its binding expired. |
| `pq_key_refused` | Read `gateway_code`: `pq_key_invalid`, `pq_binding_expired`, `pq_binding_signature_invalid`, `pq_key_not_registered` or `pq_key_cap` (8 live keys on the address). |
| `network`, `conflict`, `quote_fills_full`, `rate_limited` | Call again later. `rate_limited.retry_after` is the wait in seconds, when sent. |
| `conflict` on `after` | The cursor is past the head of a restored tape. Read again from `after=0`, or pass `recover_restore=True` to `trades()` or `rfqs()`. |
| `already_accepted` | The taker accepted before the drop. Call `confirm()`. |
| `unknown_or_ended` | The RFQ ended. Nothing to drop. |
| `deposit_failed`, `bad_answer` | Read `balance()` before the next deposit or call. |
| `withdraw_in_progress`, `trade_in_flight` | Withdraw again once the earlier withdraw is paid, or the opening trade has an answer. `trade_in_flight` on an accept: this accept opened no trade. Request a new quote once the trade in progress has an answer. |
| `withdraw_unknown` | Call `withdraw()` with the same amount to read it. After a restart, that call signs a new withdrawal: read `balance()` first. |
| `viewer_cap` | Remove one of the 5 viewers first. |
| `refused_to_sign` | Read the message. The SDK signed nothing. |
| `tx_failed` | Read the message. |
| `send_unknown` | The transaction can still land. Check `.tx` on the chain before a new send. No receipt after 300 s. |
| `not_guardian` | The wallet holds no guardian role in this mode. Nothing was sent. Ask CRX to add the wallet. |
| `not_cancellable` | The price is a trade hold release or the listed mark. Nothing was sent. |

## Safety

- The SDK rebuilds every digest and transaction before it signs. A mismatch, or a signature that does not recover to the seat, raises `refused_to_sign`. Every signature leaves with low `s` and `v` 27 or 28.
- A trade carries a readable `summary` line. The SDK builds its own `Trade` from the request and the quote's rate, and compares it with the served one member by member. It checks the domain, the quote end and the nonce, and signs its own.
- Each network pins its chain id and core contract. Testnet (Avalanche Fuji, chain 43113): `0x072000D0EB830F767DC5128ED28139bB731b1521`. Mainnet (chain 1): `0x0d716cA9Fc2BFD8c66D2AF2fB38b56D08809A8cc`. The signing domain is built from the pin.
- When `/health` names another chain id, core or domain, each signing call raises `refused_to_sign` or `config` and signs nothing. `core=` replaces the pinned core: pass only an address that CRX publishes.
- Keep DEBUG logging off in production. At DEBUG, urllib3 logs request paths, and a path can hold an RPC key.

## Settings

| Argument | Environment | Default |
|---|---|---|
| `allow_mainnet=True` | `CRX_ALLOW_MAINNET=1` | Off. Mainnet needs it. |
| `rpc_url=` | `CRX_RPC` | Optional. Testnet: a public RPC. Mainnet: the gateway's `/rpc` route at the base URL, authenticated like the other gateway calls. An RPC set here gets no authentication. |
| `base_url=` | `CRX_BASE` | Testnet: `https://api.sandbox.crxfx.com`. Mainnet: `https://api.crxfx.com`. |
| `state_dir=` | `CRX_STATE_DIR` | `~/.crx-quickstart/`, which holds the nonce floor and the hashes of sent transactions (`txs.json`), and is shared with the quickstart scripts. |

## Trade confirmations

`client.confirmation(trade_id)` reads the caller's leg. `client.confirmations(after=0, limit=100)` returns a page; pass its `cursor` as the next `after`. A `trade.confirmation` stream event exposes the typed record as `event.confirmation`. Each `Confirmation` has typed fields for its leg, parties, status text, fixing election, opening status, economics, settlement terms, reporting fields and delivery. Unknown fields remain in `confirmation.raw`.

## Tests

```bash
pip install -e '.[test]'
pytest                      # unit tests, no network
```

## License

Use only to access CRX services. See [LICENSE](LICENSE).
