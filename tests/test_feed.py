from lwbot.feed import PriceFeed, _parse_bitstamp, _parse_coinbase, _parse_gemini, _parse_kraken


def test_composite_is_median_of_fresh_venues():
    f = PriceFeed(["coinbase", "kraken", "bitstamp"], fresh_s=10)
    f.on_trade(100.0, 100.0, 1, True, recv_time=100, venue="coinbase")
    f.on_trade(101.0, 102.0, 1, True, recv_time=101, venue="kraken")
    f.on_trade(102.0, 150.0, 1, False, recv_time=102, venue="bitstamp")  # outlier
    assert f.px[102] == 102.0  # median ignores the spike
    f.on_trade(115.0, 103.0, 1, True, recv_time=115, venue="kraken")  # others now stale
    assert f.px[115] == 103.0
    flow, vol = f.flow_imbalance(115, 20)
    assert vol == 4 and abs(flow - 0.5) < 1e-9


def test_brti_ref_is_average_of_minute_before():
    f = PriceFeed()
    for t in range(0, 200):
        f.on_trade(t, float(t), 1, True, recv_time=t)
    assert f.brti_ref(120) == sum(range(60, 120)) / 60


def test_parsers():
    assert _parse_coinbase({"type": "match", "time": "2026-12-02T00:00:00Z", "price": "1",
                            "size": "2", "side": "sell"})[0][1:] == (1.0, 2.0, True)
    assert _parse_kraken({"channel": "trade", "type": "update", "data": [
        {"timestamp": "2026-12-02T00:00:00.5Z", "price": 3, "qty": 0.1, "side": "sell"}]})[0][1:] == (3.0, 0.1, False)
    assert _parse_bitstamp({"event": "trade", "data": {"microtimestamp": "1764633600500000",
                            "price": 4, "amount": 0.2, "type": 0}})[0] == (1764633600.5, 4.0, 0.2, True)
    assert _parse_gemini({"type": "trade", "timestamp": 1764633600500, "price": "5",
                          "quantity": "0.3", "side": "buy"})[0] == (1764633600.5, 5.0, 0.3, True)
    assert _parse_kraken({"channel": "heartbeat"}) == []
