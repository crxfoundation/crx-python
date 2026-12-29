import crx
from datetime import datetime, timedelta, timezone

# Reads CRX_WALLET_PK_FILE (or CRX_WALLET_PK).
# crx.Client(network="mainnet", allow_mainnet=True)
c = crx.Client(network="mainnet", allow_mainnet=True)

# c.market(pair)
try:
    market = c.market("USD/MXN")
except crx.CrxError as e:
    raise SystemExit(f"No deposit was made: {e}")
settles = market.next_valid_end(2 * 60 * 60)  # the next time that settles, 2 hours ahead or later
latest = datetime.now(timezone.utc) + timedelta(seconds=market.max_tenor_s or 0)
if market.paused or settles > latest:
    raise SystemExit("No deposit was made: USD/MXN has no settlement time open to a new trade.")
print(f"Settlement time: {settles:%Y-%m-%d %H:%M} UTC")

# c.deposit(amount)
d = c.deposit(100)  # returns once CRX validates the deposit
print("Validated" if d.counted else d.status, c.balance().free)

# c.quote(pair="USD/MXN" | "USD/BRL" | "USD/PHP" | "USD/INR" | "BTC/USD" | "EUR/USD", side="buy" | "sell", notional=USD 100 to 10_000_000 | BTC or EUR in c.markets() limits, settles=aware datetime | "YYYY-MM-DDTHH:MMZ" | Unix seconds)
q = c.quote("USD/MXN", "buy", 100, settles=settles)
print(q.pair, q.side, q.notional, q.rate, q.settles_at, q.closes_at)

# c.accept(quote) · c.reject(quote)
if q.rate <= 19.5:  # the most MXN you pay for 1 USD
    t = c.accept(q)  # returns once the trade is open or refused
    print(t.status)
else:
    c.reject(q)

# c.positions()
for p in c.positions():
    print(p.pair, p.side, p.notional, p.entry_price,
          p.settles_at, p.unrealized_pnl)

# c.withdraw(amount=None)
# A new deposit can be withdrawn after the next hourly check. withdraw() withdraws all free collateral.
print(f"To withdraw 50 USDC, run this after {c.next_check():%Y-%m-%d %H:%M} UTC:")
print("""python -c 'import crx; print(crx.Client(network="mainnet", allow_mainnet=True).withdraw(50).status)'""")
