"""Read margin call notices with a separate cursor."""

import crx


def test_margin_call_notices_pages_a_notice_and_its_withdrawal(make_client, session):
    notice = {"notice_id": "mcn_123", "calculated_at": 1795300000000}
    session.routes[("GET", "/margin-call-notices")] = [
        {"events": [{"type": "margin.call_notice", "seq": 17, "ts": 1795300000010,
                     "data": {**notice, "notice_blob": "0x1234"}}], "next_after": 17},
        {"events": [{"type": "margin.call_withdrawn", "seq": 21, "ts": 1795314400010,
                     "data": notice}], "next_after": 21},
    ]
    client = make_client()
    first = client.margin_call_notices()
    second = client.margin_call_notices(after=first.next_after)

    assert isinstance(first, crx.MarginCallNoticePage)
    sent, withdrawn = first.events[0], second.events[0]
    assert (sent.type, withdrawn.type) == ("margin.call_notice", "margin.call_withdrawn")
    assert sent.data == {**notice, "notice_blob": "0x1234"}
    assert withdrawn.data == notice
    assert (sent.seq, withdrawn.seq, second.next_after) == (17, 21, 21)
    assert [call["query"] for call in session.calls] == [{"after": ["0"]}, {"after": ["17"]}]
    assert all(call["headers"].get("x-crx-sig") for call in session.calls)
