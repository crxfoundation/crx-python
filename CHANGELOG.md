# Changelog

## 0.7.0 (unreleased)

- a repeated call returns the transaction that already landed
- `crx.guard` and the `crx-guardian` command run a price guardian in one line: each pass compares every manual price in its wait with the firm's own price (a number, a URL or a function) and cancels a price whose gap passes the tolerance, with a reason that names both prices, the gap and the tolerance. Test venue by default; `live=True` or `--live` for Live; `dry_run` sends nothing.
- `crx.guard` gives the time of the CRX price to a price function that needs a second argument, and to a price URL that holds `{time}` (Unix seconds). A function that takes the pair alone and a URL without `{time}` get the same call as before. `Proposal.price_time` is new: the settlement time of a fixing or a trade price; the proposal time of a steward mark or a final price.
- `Guardian` and `crx.guard` name four more pairs: EUR/USD, USD/INR, USD/PHP and BTC/USD. A price function or URL that serves every pair is now called for these pairs too.
- The bot names the pairs that are covered and `NOT COVERED` at start. A waiting price that is not covered gets one line that says so: the bot does not compare it and does not cancel it.
- `crx.SafeProposer` puts a change in a Safe's queue: `propose(action, values)` reviews it through the decisions API, checks the Safe transaction against its hash, records it and proposes it to the Safe Transaction Service; `propose_tx` takes any Safe transaction; `add_delegate` and `remove_delegate` manage the proposing key. The owners confirm in the Safe app; the SDK never confirms. An owner key is refused (its proposal would count as its confirmation).
- Live cancel opens: the Live guardian role contract is `0x810e82301f0688091AFe588746062F16CD80C0ad`, role `VETO`. A wallet that holds the role can cancel manual prices; any other wallet gets `not_guardian` and nothing is sent.
- `Guardian` reads and posts to `https://discover.crxfx.com` by default. `safe.crxfx.com` is retired. The paths, the fields and the signed reason text are unchanged; the text names the new host on its `Domain` line. `portal_url=` and `CRX_SAFE_URL` still name another host: a client that sets one of them to `https://safe.crxfx.com` changes it to `https://discover.crxfx.com`.
- An earlier version does the same with `portal_url="https://discover.crxfx.com"` or `CRX_SAFE_URL=https://discover.crxfx.com`. Without either, its `cancel()` still cancels on the chain and returns `reason_recorded` `False`; `history()` gives no `reason`; `reference` comes from Hermes when set, else the latest CRX print.
- 0.7.0 holds every change of 0.6.3 and 0.6.4.
- The install line names `@v0.7.0`. The default of `portal_url=` is the one argument default that changes. No existing call, field or error code changes.

## 0.6.4

- If the answer to a signed accept is missing or says the service is unavailable, the trade may still open. Wait for the result before you accept another quote. After a 503 `service_unavailable` on a signed accept, the package keeps the accept and still raises `ServiceUnavailable`. `accept()` with the same quote reads the trade and signs nothing. An `accept()` of a quote on another RFQ raises `trade_unknown` until the trade has its result. Before, the package dropped the accept and the message said that the trade was not opened. Any other 5xx answer to a signed accept keeps the accept too.
- `close_trade()` and `answer_close()`: a 503 `mark_unavailable`, or any other 5xx answer, to a close signature no longer raises. The same signature is sent again while the round waits for it. After `rfq.expired` a signed close reads `pending` until `GET /trades` or the close itself shows the result; before, it read `refused`. When its signature gets no answer, `close_trade()` reads `pending`, no longer `unsigned`. Do not close the trade again while it reads `pending`: read `trades()` until it shows `trade.closed`, `trade.novated` or `trade.closed_out` for the trade.
- A takeover signature that gets a 5xx or an unreadable answer is sent again. When a repeat is refused, the package raises `trade_unknown` and declines nothing, because the takeover can still take effect. Before, it declined the award and raised the refusal.
- The install line names `@v0.6.4`. A client gets this change only when it installs this version.
- No call, field or error code is added or removed, and no argument default changes.

## 0.6.3

- After a 409 `conflict` on an accept, the package raises `trade_unknown` instead of `quote_expired`: the trade can be open. Call `accept()` again on the same quote with the same client. It reads the trade and signs nothing. Do not trade again while it reads `sending` or `pending`. After a restart, read `GET /trades` to its last page once the time that the error names has passed, 120 s after the RFQ's `quote_expiry_max`.
- The install line names `@v0.6.3`. A client gets these changes only when it installs this version.
- A long `/trades` read (`trades()`, `rfqs()`, `quote_live()`, `close_requests()`, `answer_close()` and the test request worker) sends its first 40 pages of 1000 back to back and each later page 0.25 s apart, under the default read limit. A 429 on a page waits its Retry-After (at least 1 s) and reads the same page again, at most 5 times a read and never past the call's `wait`; a Retry-After over 30 s raises `RateLimited` as before.
- `accept()`, `trade()` and the check before the next accept read `GET /trades` before a trade with no `trade_status` reads `refused`. An RFQ that reads `expired` or `cancelled`, or a quote end with no position, leaves the trade `pending` until `trade.opened`, `trade.refused` or `rfq.expired` is there. `rfq.cancelled` ends the wait 120 s after the quote end. The `trade_unknown` message names `GET /trades`. Before, such a trade could read `refused` and still open, for example after a 503 `service_restarting`.
- A 409 `conflict` on a signed accept raises `TradeUnknown` (`trade_unknown`), and the SDK keeps the accept: the next `accept()` or `trade()` on that quote reads `GET /trades`. Before, it raised `QuoteExpired` (`quote_expired`) and dropped the accept, although the trade could be open.
- `confirm()` and `quote_live()` read a quote as lost on an ended RFQ only after `GET /trades` shows how the RFQ ended. Until then the wait goes on, and `confirm()` ends with `quote_lost.reason` `timeout`. `rfq.accepted` for the quote on the tape counts as the accept. `quote_live()` follows such a quote until the tape names its end, or until `seconds` pass. Before, a quote could read `expired` or `cancelled` while its trade was open.
- `close_trade()` and `answer_close()` read a signed close as `refused` on an ended round only after `GET /trades` shows it. `trade.closed` or `trade.novated` for the round there reads `closed`. Until then the close reads `pending`; before, it could read `refused` or `unsigned` and still take effect.
- A 409 `conflict` to the unsigned template request of `accept()` also raises `TradeUnknown`, and the SDK keeps the accept.
- A 409 `market_paused`, `platform_paused` or `trade_in_flight` on a signed accept, with no 503 `service_restarting` before it, raises with its own code. Before, they raised `trade_unknown`.
- `accept()` and `trade()` on a quote whose trade is open and not final read `GET /trades` again 120 s after the quote end when the RFQ names no trade status. `Trade.provisional` and `Trade.final` follow the tape, and `trade.retracted` returns the trade to `pending`.
- `confirm()` reads the trade status from `GET /trades` when the RFQ names none.
- `close_trade()` and `answer_close()`: a refusal of a repeated close signature no longer raises, because the first post can hold the signature. The round decides. After the signature is sent, a refused or unreadable answer to a read, or an unreadable answer to the signature, no longer raises: the wait goes on. A close not decided when the wait ends reads `pending`; before, `close_trade()` could read `sending`.
- `accept()` and `trade()` on a quote signed before: a `trade.retracted` or `trade.refused` on `GET /trades` stands over a position that still reads `open`. An open position with no `trade.opened` on the tape reads `Trade.provisional` True. It stands over `rfq.expired`, also in the first 120 s after the quote end.
- The error for a cryptography package older than 48 names `pip install "cryptography>=48"`.
- No call, field or error code is added or removed, and no argument default changes.

## 0.6.2 (7 Dec 2026)

- A `Client` with a signing key and no post-quantum key logs one warning at start: from the cut-over date each signed call needs a post-quantum key, with the link to `docs/upgrade-post-quantum.md`.
- Gateway calls send the User-Agent `crx-python/<version> python-requests/<version>`. A User-Agent set on your own session stays.
- The install line names `@v0.6.2`. No existing call, field, error code or argument default changes.

## 0.6.1 (7 Dec 2026)

- `python -m crx.pq_check` checks the post-quantum sign-in setup and prints one line, `PASS` or `FAIL`, with exit code 0 or 1. It checks that the key file is owner-only and holds an ML-DSA-65 key, that the gateway serves `POST /v1/pq-keys`, and that one signed `GET /positions` carries `x-crx-pq-sig`, verifies under the key's public half and answers 200. It changes no file and prints no key material.
- `python -m crx.pq_check --key-path` prints the path for a new post-quantum key, beside the seat key file that `CRX_WALLET_PK_FILE` names.
- `docs/upgrade-post-quantum.md`: the upgrade of an existing client, step by step, with the action for each error and the rollback. `AGENTS.md` opens with the same steps for coding agents.
- README: a line under the title on the post-quantum key; the Install line takes the `pq` extra; the Quickstart makes and registers the key.
- Update from a version before 0.6.0: do the post-quantum upgrade in `docs/upgrade-post-quantum.md`. From the cut-over date, each signed call needs a registered post-quantum key.
- The install line names `@v0.6.1`. No existing call, field, error code or argument default changes.

## 0.6.0 (6 Dec 2026)

- The install line names `@v0.6.0`.

- Post-quantum sign-in, optional. `crx.generate_pq_key()` makes an ML-DSA-65 key. `Client(pq_key_file=)` (or `CRX_PQ_KEY_FILE`) adds `x-crx-pq-sig` to each signed call. `Client.bind_pq_key(expires_at)` binds the key to the wallet (`POST /v1/pq-keys`). Needs cryptography 48 or later (extra `pq`). Without a PQ key, request bytes and headers are unchanged.
- New errors: `PqSignatureRequired` (`pq_signature_required`) and `PqSignatureInvalid` (`pq_signature_invalid`), both `AuthError`; `PqKeyRefused` (`pq_key_refused`) for a refused binding.
- `quote()`, `ask()` and `market()` take `USDC/USDT` (or `usdcusdt`) for the API code `USD/UST`. Return values and fields keep `USD/UST`.
- `crx.pair_label(pair)` returns the name a person reads: `USDC/USDT` for `USD/UST`, else the pair.
- Error texts and the `quote_live()` lines name `USDC/USDT` in place of `USD/UST`. `details["pair"]` keeps the API code.
- With the `crx` logger at DEBUG, the SDK logs one line for each new TLS connection: the TLS version and the key exchange group (Python 3.15 or later), or the linked OpenSSL version and whether it offers hybrid post-quantum key exchange. Nothing changes at other log levels.
- README: hybrid post-quantum TLS (X25519MLKEM768) needs a Python linked to OpenSSL 3.5 or later. An older OpenSSL connects with classical TLS.
- `python -m crx.test_request_worker`: `CRX_PQ_SEED_FILE` (an owner-only ML-DSA-65 seed file: 64 hex digits, or 32 bytes) adds `x-crx-pq-sig` to each signed call; `--bind-pq-days N` binds that key for N days and exits. `--enable` stays required for a scan. Without the variable the worker's calls are unchanged.

## 0.5.4

- `crx-key new [PATH]` is new: it writes a new seat key to a new file (default `~/.crx/seat.key`; owner-only on macOS and Linux) and prints its address. The firm sends CRX the address; the key stays on its machine. An existing path is refused and stays unchanged. `crx-key address [PATH]` prints the address of a key file. `python -m crx.key` runs the same command.
- `crx.key.new_key_file()` and `crx.key.key_address()` are the same steps in Python.
- No existing call, field, error code or argument default changes.
- The install line names `@v0.5.4`. 0.5.4 carries the 0.5.3 changes.

## 0.5.3

- Add typed `confirmation()` and cursor-paged `confirmations()` reads, plus typed parsing for `trade.confirmation` event frames, with per-leg status text and fixing elections. Unknown fields remain available in `raw`.
- No existing call, field, error or argument default changes.

## 0.5.2

- `history()`: a cancel's `by` is the wallet that sent the cancel transaction (the guardian wallet, or CRX), read with `eth_getTransactionByHash`. 0.5.1 gave the venue Safe that the cancel log names. A write's `by` does not change.
- `Outcome.reason` is new: the reason CRX holds for a cancel, from the portal's `/api/v1/history` (30 days at most). `None` for any other outcome, for a cancel with no reason on record, and when the portal does not answer. It is the last field, with a default, so an `Outcome` built by position keeps working.
- `str()` of a `Cancel` whose reason CRX recorded ends `Reason recorded.`
- No call, argument default or error code changes.
- The install line names `@v0.5.2`.

## 0.5.1

- `Guardian(account=...)` takes a custody or hardware signer in place of a key: an object with `address`, `sign_transaction(dict)` and `sign_message(SignableMessage)`, as an eth_account `LocalAccount`. Set one of `key`, `key_file` and `account`. The SDK checks each signature before it sends: a transaction other than the one asked, or from another address, raises `refused_to_sign` with nothing sent.
- A reason the `account=` signer does not sign leaves the cancel in force: `reason_recorded` is `False` and `reason_error` is `not_signed`.
- `post_test_price()` and `proposals()` compare with one reference: Pyth from `hermes_url` when set, else the portal's reference, else the latest CRX print. One read of a pair's reference serves both calls for 15 seconds. The portal's reference follows its own base: Pyth spot under 5 minutes old, else the latest CRX print.
- The wallet signs the v2 reason text: it adds the pair (or the trade id), the fixing time in New York time, the portal host and the signing time. The post adds `issuedAt` and `domain`. A portal that answers `bad_signature` or `bad_proof` to the v2 text gets the v1 text once. `crx.guardian.reason_message_v2` builds the v2 text.
- No existing call, field, error code or argument default changes. A 0.5.0 client keeps working: the portal takes the v1 text.
- The install line names `@v0.5.1`.

## 0.5.0

- `crx.Guardian` is new. A guardian wallet reads the manual prices that wait for their write (`proposals()`), cancels one with a signed reason (`cancel()`), sends a reason that is not recorded again (`record_reason()`), reads the outcomes of the last days (`history()`) and follows new proposals (`watch()`). `Guardian(test=True)` works on the Test venue, where `post_test_price()` proposes a test price.
- `crx.guardian.Proposal`, `Cancel` and `Outcome` are the results. `crx.NotGuardian` (`not_guardian`) is new.
- A Live cancel raises `not_guardian` until CRX adds the wallet. Live reads work now.
- `Guardian(test=...)` takes `True` or `False` only; any other value raises `config`.
- No existing call, field, error or default changes.
- The install line names `@v0.5.0`.

## 0.4.1

- `test_request(pair=None)` takes `"USD/MXN"`, `"USD/BRL"` or `"USD/PHP"`. Without `pair`, the request body is unchanged and the market is USD/MXN.
- The test-request checks of the maker and of `TestRequestWorker` take each of the three markets. A `test_request()` answer on another market than the one asked raises `BadAnswer`.
- `TestRequestWorker` signs each test on its own market. It reads an opened test again from its expiry, then once a minute until it settles, and ends a test whose trade was refused, so its reads stay within the gateway's read limit while many tests are open.
- The `test_request()` docstring and the README state the gateway's rule: an RFQ that still takes quotes comes back unchanged; after its accept, the next call opens a new test; no daily limit; while the test capacity is in use, the call fails with `service_unavailable`.
- An accept refused with `desk_limit_reached` or `pair_limit_reached` reads as a decline: it raises that refusal, not `TradeUnknown`, even after the Trade was signed.
- The install line names `@v0.4.1`.

## 0.4.0

- `trades()` and `rfqs()` take `recover_restore=False`. With `True`, a `conflict` on `after` (a cursor past the head of a restored tape) reads the tape again from the start, once per `trades()` call or `rfqs()` stream; a second conflict raises. The default keeps the 0.3.21 behaviour: the call raises `conflict`.
- Close and takeover signatures show the pair, direction, size, settlement, incoming party and payment terms. A takeover at a benchmark shows its pricing rule and conditional fee. The client checks each displayed term before signing.
- Existing close, answer and takeover calls keep their arguments. The earlier signature format remains supported during the release transition.
- Once the network runs the updated rulebook engine, 0.3.21 refuses to sign these close and takeover signatures. Sign them with 0.4.0 or later.
- The install line names `@v0.4.0`.

## 0.3.21

- A POST that answers `503 service_restarting` is sent again after each `Retry-After` (1 s when absent, 0.5 s at least), for up to 6 s from the first send, with the same body bytes. A signed call signs new headers for each send; a session call sends its token again. A session client's `POST /session` sign-in does the same, for every call, GETs included.
- Once a POST was sent again, any answer other than a 2xx, or no answer, reads as its `503 service_restarting`, with the `details` of each such 503 (for example the `rfq_id` of an open RFQ). Past 6 s that 503 goes back too. Each call reads it as in 0.3.20: `accept()` and `withdraw()` read their status, the close calls wait on the round, and other calls raise `ServerError`.
- The close-round accept, both decline posts and the takeover bid are sent again within their own deadlines. Not sent again: an `eth_sendRawTransaction` on the `/rpc` route (its hash tracks it), and the close posts that repeat on their own (close open, novation, close answer, close sign, takeover sign), sign-in included. Other answers and the GETs of a signed client are unchanged.

## 0.3.20

- `close_trade(trade_id, to=None, limit=None, wait=None)` closes an open trade. When the gateway offers closes with the counterparty and picks its answer, the trade ends for both seats. Else the best quote of another seat, or of the one seat `to` names, takes over this seat's side. `limit=` is the worst close rate the seat takes. The SDK checks the close against the trade before it signs. On a mismatch it raises `RefusedToSign` and signs nothing. The call returns a `crx.Close`.
- `close_requests()` yields each request of a counterparty to close a trade with this seat. `answer_close(request, rate)` answers one. When the gateway picks the answer, the SDK checks the close against the trade and the rate, then signs it.
- `crx.Close` is new: the result of `close_trade()` and `answer_close()`.
- A `GET /markets` that fails with `NetworkError`, `ServerError` or `MarkUnavailable` goes once more after a random pause of 0.5 to 1 s. Before, the pause was 0.5 s. Other GETs keep 0.5 s. Each GET still goes at most twice.
- The install line names `@v0.3.20`.

## 0.3.19

- On testnet, each signed gateway call names its chain. The signed message carries `Chain: 43113` after `Audience: crx-gateway`, and the call sends the header `x-crx-chain: 43113`. The Sandbox gateway refuses a signed call that names no chain (401). On mainnet (chain 1) the signed message and the headers are unchanged.

## 0.3.18

- The test request worker (`python -m crx.test_request_worker`) accepts each test request on its own. A trade with no answer does not stop the accept of another request, and a scan does not wait for a trade status. Test requests from two makers at the same time each get an accept. `accept()` is unchanged: while an earlier accept has no answer, it raises `TradeUnknown`.
- `crx.RelayUnavailable` is removed. It was a second name for `crx.ServiceUnavailable`: catch that class. The SDK no longer reads the gateway code `relay_unavailable`. The gateway sends `service_unavailable`.
- `examples/quickstart.py` is the script of the API Quickstart page. It deposits 100 USDC and requests a quote for 100 USD of USD/MXN. It accepts the quote at 19.5 or lower, reads the positions and withdraws 50 USDC. Before, it deposited 20,000 USDC and traded 25,000 USD of USD/BRL. `python -m crx.quickstart` on testnet is unchanged.

## 0.3.17

- Mainnet needs no RPC of your own. With no `rpc_url=` and no `CRX_RPC`, the client sends its chain calls to `<base URL>/rpc` (`https://api.crxfx.com/rpc`, or the `base_url=` / `CRX_BASE` host) as gateway calls: the signed headers over the exact body bytes (`x-crx-address`, `x-crx-ts`, `x-crx-sig`, and `x-crx-signer` for a delegate), or the session token of a custodian signer. Redirects are not followed. `rpc_url=` or `CRX_RPC` replaces the route and gets no authentication. A `CRX_RPC` that holds `<` or `>` is ignored, with one log line. Testnet is unchanged.
- On the `/rpc` route, any answer other than 200 raises the typed gateway error (`AuthError`, `NotWhitelisted`, `RateLimited`, `ServerError` and others), with `details['method']`. A 429 waits `Retry-After` once (60 s at most) and sends the call again, then raises `RateLimited`. A 5xx to a send is tracked by the transaction hash, as a send with no answer.
- On the `/rpc` route, the pinned chain id, core and domain from `/health` stand: no chain id or core code read. Nonce and receipt reads pause 4 s.
- Each JSON-RPC call carries a random `id`. A refused receipt read after a send raises `SendUnknown` with the transaction hash.

## 0.3.16

- `quote()` and `ask()` need `settles=` (or the older `expiry=`); there is no default. A call with neither raises `BadRequest` that names the accepted forms.
- `settles=` takes an exact UTC time only: a datetime with a timezone, an ISO 8601 time with `Z` or an offset (`"2026-10-24T15:00Z"`), or a Unix time in seconds as an integer (`int` or any `numbers.Integral`, such as a numpy integer) or a float (`1792854000`). The time is sent as given.
- An exact time must be at least the shortest tenor plus 3 minutes from now (the time to open the request), outside the next long close and within the longest tenor. Else `BadRequest` before any request, with `details['next_time']`. A request sent again after a collateral refusal is checked again with the same rule.
- `settles=` no longer takes a tenor (`"1D"`, `"1W"`, `"1M"`), an hour tenor (`"1H"` to `"23H"`) or a date (`"2026-12-18"`): each raises `BadRequest` that names the accepted forms. A bool, or a number of 100,000,000,000 or more (milliseconds or finer), raises `BadRequest`. `expiry=` is unchanged.
- The `tzdata` dependency on Windows is removed: no code reads a time zone database.
- The Solana network is removed: `network="solana"`, `Client(keypair=, check_rpc_url=)`, `CRX_CHECK_RPC`, `bind()`, `bind_state()`, `deposit(keypair=, unsigned=, authority=)`, the errors `SeatStopped`, `SeatBoundOtherPayout`, `BindInProgress` and `BindFailed`, and the `crx-python[solana]` extra. `network="solana"` raises `ConfigError` (unknown network); a removed argument raises `TypeError`. Testnet and mainnet are unchanged.
- On testnet, a `/health` chain id other than 43113 raises `ConfigError` ("not a testnet"). Nothing is signed, as before.
