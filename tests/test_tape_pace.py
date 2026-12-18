"""A long tape read stays under the read limit and waits out a short 429."""

import threading

import crx
import pytest

from .conftest import Clock

GAP = [0.25] * 3  # the waits before pages 41, 42 and 43 of a read


def event(seq):
    return {"type": "trade.opened", "seq": seq, "ts": 1_700_000_000_000, "data": {"trade_id": str(seq)}}


def tape(refusals, retry_after):
    """45 full pages, then one short page. The first ``refusals`` reads of the page after 42000 answer 429."""
    reads = []

    def serve(req):
        after = int(req["query"]["after"][0])
        reads.append(after)
        if after == 42_000 and reads.count(after) <= refusals:
            return 429, {"code": "rate_limited", "error": "too many requests"}, {"Retry-After": str(retry_after)}
        if after < 45_000:
            return {"trades": [event(after + i) for i in range(1, 1001)], "seq": after + 1000}
        return {"trades": [event(after + 1)], "seq": after + 1}
    return serve, reads


# A case: its name, the read (rfqs with its wait in s), the 429s and their Retry-After, the waits, and the reads
# of the page after 42000.
CASES = [
    ("trades: one short 429", "trades", 1, 2, GAP + [2.0] + GAP, 2),
    ("rfqs catch-up: one short 429", ("rfqs", 60), 1, 2, GAP + [2.0] + GAP, 2),
    ("trades: a 429 over 30 s raises", "trades", 1, 120, GAP, 1),
    ("trades: the sixth 429 raises", "trades", 6, 1, GAP + [1.0] * 5, 6),
    ("rfqs catch-up: a wait past its end raises", ("rfqs", 2), 1, 5, GAP, 1),
]


@pytest.mark.parametrize("name,read,refusals,retry_after,waits,page_reads", CASES, ids=[c[0] for c in CASES])
def test_a_long_tape_read_paces_and_waits_out_a_short_429(
    make_client, session, name, read, refusals, retry_after, waits, page_reads,
):
    clock = Clock(1_700_000_000)
    c = make_client(clock=clock)
    pauses = []

    def sleep(s):
        pauses.append(s)
        clock.sleep(s)
    c._sleep = sleep
    serve, reads = tape(refusals, retry_after)
    session.routes[("GET", "/trades")] = serve
    stop = threading.Event()
    stop.set()  # the rfqs stream ends after its catch-up
    run = (lambda: c.trades()) if read == "trades" else (lambda: list(c.rfqs(after=0, wait=read[1], stop=stop)))
    if page_reads == 2:
        got = run()
        assert reads == [n * 1000 for n in range(43)] + [n * 1000 for n in range(42, 46)]
        if read == "trades":
            assert [e.seq for e in got] == list(range(1, 45_002))
    else:
        with pytest.raises(crx.RateLimited):
            run()
        assert reads == [n * 1000 for n in range(42)] + [42_000] * page_reads
    assert pauses == waits
