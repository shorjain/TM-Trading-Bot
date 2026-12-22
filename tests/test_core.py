import base64
import json
import time
import types
from datetime import datetime
from decimal import Decimal as D

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

from tmbot.analytics import Markouts, VolGuard, markout_summary
from tmbot.auth import KeyFile
from tmbot.bot import Bot
from tmbot.client import ApiError
from tmbot.config import Config, PointsCfg, load_config
from tmbot.executor import PaperExecutor, classify_maker, shrink_factor
from tmbot.increments import qty_for_notional, round_price, round_qty, tick_for
from tmbot.ledger import Fill, Ledger
from tmbot.market import Book
from tmbot.sessions import ET, parse_until, session
from tmbot.state import InstanceLock, InstanceLockError, RiskState
from tmbot.strategy import Params, decide, would_cross


def book(bid="100.0", ask="101.0", ref="100.5", sym="NVDAC", ref_age=10.0, quiet=5.0, **kw) -> Book:
    now = time.time()
    return Book(sym, D(bid) if bid else None, D("1"), D(ask) if ask else None, D("1"), 1, 1,
                kw.get("ltp"), D(kw.get("ltq", "0")), kw.get("ltns", 0),
                D(ref) if ref else None, int((now - quiet) * 1e9), fetched_at=now,
                reference_changed_at=now - ref_age)


def params(**kw) -> Params:
    base = dict(position_qty=D(0), usd_budget=D(500), quote_usd=D(33), book_cap_usd=D(137),
                stock_room_usd=D(357))
    base.update(kw)
    return Params(**base)


def fake_feed(books: dict, fresh=None):
    return types.SimpleNamespace(snapshot=lambda: books, fresh=fresh or (lambda s: books.get(s)),
                                 set_books=lambda b: None)


@pytest.fixture
def cfg() -> Config:
    c = load_config("config.yaml")
    c.book_of_the_day = None
    c.path = None
    # generic mechanics: no multipliers, cost cap or small-account overrides unless a test sets them
    c.points = PointsCfg()
    c.layers.enabled = True
    c.sizing.quote_pct = D("0.06")
    c.taker.max_cost_per_1k_pts = c.taker.cash_reserve_pct = D(0)
    c.taker.budget_by_day = {}
    c.taker.min_equity_usd = c.taker.max_cost_vs_fees = D(0)
    c.taker.daily_cost_budget_usd = D(25)
    return c


# ---------------- increments ----------------
def test_increments_bucket5():
    assert tick_for(D("178.33")) == D("0.001")
    assert round_price(D("178.3337"), "buy") == D("178.333")
    assert round_price(D("178.3331"), "sell") == D("178.334")
    assert round_qty(D("0.02899"), D("178")) == D("0.028")
    assert qty_for_notional(D(5), D("178.33")) == D("0.028")


# ---------------- strategy: queue rules ----------------
def test_improves_best_bid_by_one_tick_when_inside_edge(cfg):
    d = decide(book(), cfg, params())  # wide book: best bid 100.0 is far from fair ~100.5
    bid = next(q for q in d.quotes if q.side == "buy")
    assert bid.price == D("100.001")


def test_joins_best_when_improving_would_breach_edge(cfg):
    # fair = 100.05 (ref = mid); 6 bps -> cap 99.98997; best bid 99.989: +1 tick would breach -> join
    d = decide(book(bid="99.989", ask="100.111", ref="100.05"), cfg, params())
    bid = next(q for q in d.quotes if q.side == "buy")
    assert bid.price == D("99.989")


def test_sits_behind_when_best_is_too_close_to_fair(cfg):
    d = decide(book(bid="100.04", ask="100.06", ref="100.05"), cfg, params())
    bid = next(q for q in d.quotes if q.side == "buy")
    assert bid.price < D("100.04")
    assert bid.price <= D("100.05") * (1 - D(6) / 10_000)


def test_ask_only_with_inventory_and_above_bid(cfg):
    assert all(q.side == "buy" for q in decide(book(), cfg, params()).quotes)
    d = decide(book(), cfg, params(position_qty=D("0.2")))
    sides = {q.side: q for q in d.quotes}
    assert sides["sell"].qty <= D("0.2")
    assert sides["sell"].price > sides["buy"].price


def test_caps_block_bid(cfg):
    d = decide(book(), cfg, params(position_qty=D("1.4")))  # ~$140 held > $137 book cap
    assert all(q.side == "sell" for q in d.quotes)
    d2 = decide(book(), cfg, params(usd_budget=D("0.5")))
    assert d2.quotes == []


# ---------------- maker-only cross check ----------------
def test_would_cross():
    assert would_cross("buy", D("100.5"), D("100"), D("100.5"))      # at the ask = taker
    assert would_cross("buy", D("100.5"), D("100"), D("100.4"))      # through the ask
    assert not would_cross("buy", D("100.399"), D("100"), D("100.4"))
    assert would_cross("sell", D("100.0"), D("100.0"), D("101"))
    assert not would_cross("sell", D("100.001"), D("100.0"), D("101"))


def test_strategy_never_quotes_a_crossing_price(cfg):
    for bid, ask in (("100.000", "100.001"), ("100.000", "100.002"), ("99.5", "100.5")):
        d = decide(book(bid=bid, ask=ask, ref="100.0"), cfg, params(position_qty=D("0.3")))
        for q in d.quotes:
            assert not would_cross(q.side, q.price, D(bid), D(ask)), (bid, ask, q)


def test_bot_skips_order_that_would_cross_fresh_book(cfg):
    cfg.books = ["NVDAC"]
    ex = PaperExecutor(D(500))
    stale = book(bid="100.0", ask="101.0")
    moved = book(bid="100.0", ask="100.001")  # the ask dropped right before we send
    bot = Bot(cfg, fake_feed({"NVDAC": stale}, fresh=lambda s: moved), ex,
              Ledger(path="/tmp/tmbot-t1.jsonl"), "t", log=lambda *_: None)
    bot.step(1)
    # the front bid at 100.001 would have crossed the moved ask: skipped. The depth bid (behind) is fine.
    assert not any(o.layer == "front" for o in ex.orders.values())
    assert all(not would_cross(o.side, o.price, D("100.0"), D("100.001")) for o in ex.orders.values())


def test_maker_classification_from_price():
    assert classify_maker("buy", D("100"), D("100"), False)          # filled at our bid
    assert not classify_maker("buy", D("100"), D("99.9"), False)     # crossed: got the ask
    assert not classify_maker("buy", D("100"), D("100"), True)       # deliberate taker
    assert classify_maker("sell", D("100"), D("100"), False)
    assert not classify_maker("sell", D("100"), D("100.2"), False)


# ---------------- buffer + 422 shrink ----------------
def test_shrink_factor_from_metadata_and_message():
    e = ApiError("PATCH", "/orders/x", 422, {"type": "failed_precondition", "code": "insufficient_balance",
                                              "message": "x", "metadata": {"needed": "4", "shortfall": "1"}})
    assert D("0.74") < shrink_factor(e) < D("0.75")
    e2 = ApiError("PATCH", "/orders/x", 422, {"code": "insufficient_balance",
                  "message": "insufficient USDC: the order needs 3.47838, but only 2.736355 of your 20.4 balance is available"})
    assert D("0.78") < shrink_factor(e2) < D("0.79")
    assert shrink_factor(ApiError("POST", "/x", 409, {"message": "in flight"})) is None


def test_usdc_buffer_is_never_committed(cfg):
    cfg.books = ["NVDAC", "METAC", "PLTRC", "AAPLC"]
    cfg.loop.action_budget_secs = 10
    ex = PaperExecutor(D(100))
    books = {s: book(sym=s) for s in cfg.books}
    bot = Bot(cfg, fake_feed(books), ex, Ledger(path="/tmp/tmbot-t2.jsonl"), "t", log=lambda *_: None)
    bot.step(1)
    committed = sum(o.leaves * o.price for o in ex.orders.values() if o.side == "buy")
    buffer = max(D(100) * cfg.sizing.usdc_buffer_pct, cfg.sizing.usdc_buffer_min_usd)
    assert D(0) < committed <= D(100) - buffer


# ---------------- book of the day ----------------
def test_botd_added_first_and_doubles_size(cfg):
    cfg.books = ["NVDAC", "METAC"]
    cfg.book_of_the_day = "PLTRC"
    assert cfg.all_books()[0] == "PLTRC"
    ex = PaperExecutor(D(500))
    books = {s: book(sym=s) for s in cfg.all_books()}
    bot = Bot(cfg, fake_feed(books), ex, Ledger(path="/tmp/tmbot-t3.jsonl"), "t", log=lambda *_: None)
    actions = bot.plan(books, now=datetime(2026, 11, 20, 11, 0, tzinfo=ET))  # regular hours
    places = [a for a in actions if a.kind == "place"]
    assert places[0].book == "PLTRC"
    botd = next(a for a in places if a.book == "PLTRC").quote.notional
    other = next(a for a in places if a.book == "NVDAC").quote.notional
    assert botd > other * D("1.8")


def test_botd_fill_counts_double():
    f = Fill(0, "PLTRC", "buy", D("0.1"), D(100), maker=True, order_id="a", daily_book=True)
    assert f.points == D(10) * 3 * 2


# ---------------- stale / closed markets ----------------
def test_one_sided_book_pulls(cfg):
    d = decide(book(ask=None), cfg, params())
    assert d.pull and not d.quotes


def test_stale_reference_uses_mid_and_wider_spread(cfg):
    fresh = decide(book(bid="99.9", ask="100.1", ref="100.0"), cfg, params())
    stale = decide(book(bid="99.9", ask="100.1", ref="105.0", ref_age=10_000), cfg, params())
    assert stale.reference_stale and stale.fair == D("100.0")  # ignores the stale 105 reference
    fb = next(q for q in fresh.quotes if q.side == "buy").price
    sb = next(q for q in stale.quotes if q.side == "buy").price
    assert sb < fb  # wider (12 bps) when stale


def test_stale_reference_and_wide_book_pulls(cfg):
    assert decide(book(bid="99", ask="101", ref="100", ref_age=10_000), cfg, params()).pull


def test_dead_market_pulls(cfg):
    d = decide(book(bid="99.99", ask="100.01", ref="100", ref_age=10_000, quiet=4000), cfg, params())
    assert d.pull


def test_sessions():
    p = load_config("config.yaml").pace
    assert session(datetime(2026, 11, 20, 10, 0, tzinfo=ET), p) == "regular"
    assert session(datetime(2026, 11, 20, 17, 0, tzinfo=ET), p) == "extended"
    assert session(datetime(2026, 11, 20, 23, 0, tzinfo=ET), p) == "closed"
    assert session(datetime(2026, 11, 26, 10, 0, tzinfo=ET), p) != "regular"    # Thanksgiving
    assert session(datetime(2026, 11, 27, 12, 0, tzinfo=ET), p) == "regular"
    assert session(datetime(2026, 11, 27, 14, 0, tzinfo=ET), p) != "regular"    # early close 13:00
    u = parse_until("07:30", datetime(2026, 11, 20, 22, 0, tzinfo=ET))
    assert (u.day, u.hour, u.minute) == (21, 7, 30)


def test_volatility_pause():
    v = VolGuard(D(40), 30, 120)
    assert not v.update("X", D(100), now=1)
    assert v.update("X", D("100.5"), now=5)      # 50 bps in 4 s -> pause
    assert v.update("X", D("100.5"), now=100)
    assert not v.update("X", D("100.5"), now=200)


# ---------------- risk persistence ----------------
def test_risk_limits_persist(tmp_path):
    path = tmp_path / "risk.json"
    r = RiskState(path)
    now = datetime(2026, 11, 20, 12, 0, tzinfo=ET)
    assert r.check(D(0), D(0), D(20), D(150), now) is None           # sets the day baseline
    reason = r.check(D(-15), D(-6), D(20), D(150), now)
    assert reason and "daily" in reason
    assert RiskState(path).halted(now) is not None                   # survives a "restart"
    assert RiskState(path).halted(datetime(2026, 11, 21, 0, 1, tzinfo=ET)) is None  # next day clears
    assert "round" in RiskState(path).check(D(-140), D(-11), D(1000), D(150), now)
    assert RiskState(path).halted(datetime(2026, 12, 5, tzinfo=ET))  # round halt never expires


# ---------------- instance lock ----------------
def test_instance_lock(tmp_path):
    a = InstanceLock(tmp_path)
    a.acquire()
    a.add("mine-1")
    active = [{"order_id": "mine-1"}, {"order_id": "pc-9"}, {"order_id": "svc", "placed_by": "service"}]
    assert [o["order_id"] for o in a.foreign(active)] == ["pc-9"]
    # a second live process on the same machine is refused. Use our parent process: it is alive on
    # every OS (pid 1 doesn't exist on Windows) and isn't this process.
    import os
    (tmp_path / "instance.lock").write_text(json.dumps({"machine": a.machine, "pid": os.getppid(), "started": "x"}))
    with pytest.raises(InstanceLockError):
        InstanceLock(tmp_path).acquire()
    # a dead pid's lock is taken over
    (tmp_path / "instance.lock").write_text(json.dumps({"machine": a.machine, "pid": 999999, "started": "x"}))
    InstanceLock(tmp_path).acquire()


def test_bot_stops_when_foreign_orders_appear(cfg, tmp_path):
    lock = InstanceLock(tmp_path)
    ex = PaperExecutor(D(100))
    ex.c = types.SimpleNamespace(list_orders=lambda status=None: [{"order_id": "other-computer"}])
    bot = Bot(cfg, fake_feed({}), ex, Ledger(path="/tmp/tmbot-t4.jsonl"), "t", log=lambda *_: None,
              lock=lock, live=True)
    bot._check_foreign()
    assert not bot.running and "foreign" in bot.stop_reason


# ---------------- markouts ----------------
def test_markouts(tmp_path):
    m = Markouts(tmp_path / "mk.jsonl")
    f = Fill(1000.0, "NVDAC", "buy", D("0.1"), D(100), maker=True, order_id="a")
    m.on_fill(f, D(100))
    m.update({"NVDAC": D("100.1")}, now=1011)   # +10 bps after 10 s
    m.update({"NVDAC": D("99.9")}, now=1061)    # -10 bps after 60 s
    s = markout_summary(tmp_path / "mk.jsonl")
    assert round(s["NVDAC"][10][0], 2) == 10.0 and round(s["NVDAC"][60][0], 2) == -10.0


# ---------------- ledger / paper ----------------
def test_points_and_pnl():
    led = Ledger(path="/tmp/tmbot-test-fills.jsonl")
    led.path.unlink(missing_ok=True)
    led.record(Fill(0, "NVDAC", "buy", D("0.1"), D(100), maker=True, order_id="a"))
    led.record(Fill(0, "NVDAC", "sell", D("0.1"), D(101), maker=False, order_id="b", daily_book=True))
    s = led.summary({})
    assert s["maker_volume"] == D(10) and s["taker_volume"] == D("10.1")
    assert s["points"] == D(10) * 3 + D("10.1") * 2
    assert s["realized_pnl"] == D("0.1")


def test_paper_fill_is_maker_at_limit():
    ex = PaperExecutor(D(50))
    o = ex.place("NVDAC", "buy", D("100.5"), D("0.02"))
    assert ex.poll_fills({"NVDAC": book()}) == []
    fills = ex.poll_fills({"NVDAC": book(bid="100.0", ask="100.4")})
    assert len(fills) == 1 and fills[0].maker and fills[0].price == D("100.5")
    assert o.order_id not in ex.orders


def test_live_bot_does_not_outbid_itself(cfg):
    ex = PaperExecutor(D(500))
    o = ex.place("NVDAC", "buy", D("100.001"), D("0.04"))
    o.order_id = "live-1"
    ex.orders = {"live-1": o}
    bot = Bot(cfg, fake_feed({}), ex, Ledger(path="/tmp/tmbot-x.jsonl"), "t", log=lambda *_: None)
    d = decide(bot._without_own(book(bid="100.001")), cfg, params())
    assert next(q for q in d.quotes if q.side == "buy").price == D("100.001")


# ---------------- auth signing ----------------
def _b64(n: int) -> str:
    return base64.urlsafe_b64encode(n.to_bytes(32, "big")).rstrip(b"=").decode()


def test_challenge_signature_verifies(tmp_path):
    pk = ec.generate_private_key(ec.SECP256R1())
    nums = pk.private_numbers()
    jwk = {"kty": "EC", "crv": "P-256", "d": _b64(nums.private_value),
           "x": _b64(nums.public_numbers.x), "y": _b64(nums.public_numbers.y)}
    f = tmp_path / "key.json"
    f.write_text(json.dumps({"key_id": "00000000-0000-0000-0000-000000000000", "private_key": jwk}))
    f.chmod(0o600)
    kf = KeyFile.load(f)
    body = kf.sign_challenge(1_700_000_000)
    raw = base64.urlsafe_b64decode(body["signature"] + "==")
    r, s = int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big")
    msg = f"{body['key_id']}.{body['timestamp']}".encode()
    pk.public_key().verify(encode_dss_signature(r, s), msg, ec.ECDSA(hashes.SHA256()))
    stamp = json.loads(base64.urlsafe_b64decode(kf.stamp('{"x":1}\n') + "=="))
    assert stamp["scheme"] == "SIGNATURE_SCHEME_TK_API_P256" and len(stamp["publicKey"]) == 66


# ================= layered quoting =================
def test_two_layers_per_side_split_and_placement(cfg):
    d = decide(book(), cfg, params(position_qty=D("0.3")))
    by = {(q.side, q.layer): q for q in d.quotes}
    assert set(by) == {("buy", "front"), ("buy", "depth"), ("sell", "front"), ("sell", "depth")}
    fb, db = by[("buy", "front")], by[("buy", "depth")]
    assert db.price == D("100.0") - 2 * D("0.001")          # 2 ticks behind the best bid
    assert db.price < fb.price
    assert db.qty > fb.qty * 2                                # most size in depth (75/25)
    fa, da = by[("sell", "front")], by[("sell", "depth")]
    assert da.price == D("101.0") + 2 * D("0.001") and da.price > fa.price
    assert fa.qty + da.qty <= D("0.3")                        # never offer more than we hold


def test_layers_respect_edge_caps_and_cash_combined(cfg):
    d = decide(book(bid="100.04", ask="100.06", ref="100.05"), cfg, params(usd_budget=D("20"), quote_usd=D("33")))
    bids = [q for q in d.quotes if q.side == "buy"]
    cap = D("100.05") * (1 - D(6) / 10_000)
    assert all(q.price <= cap for q in bids)                  # both layers inside min edge to fair
    assert sum(q.notional for q in bids) <= D("20")           # cash budget across BOTH layers


def test_layers_never_cross_each_other(cfg):
    for bid, ask, ref in (("100.000", "100.003", "100.0"), ("99.9", "100.1", "100.0"), ("100", "101", "100.5")):
        d = decide(book(bid=bid, ask=ask, ref=ref), cfg, params(position_qty=D("0.5")))
        bids = [q.price for q in d.quotes if q.side == "buy"]
        asks = [q.price for q in d.quotes if q.side == "sell"]
        if bids and asks:
            assert max(bids) < min(asks), (bid, ask, d.quotes)


def test_single_layer_books_and_tiny_size_fall_back_to_one_order(cfg):
    assert len([q for q in decide(book(), cfg, params(layered=False)).quotes if q.side == "buy"]) == 1
    assert len([q for q in decide(book(), cfg, params(quote_usd=D("1.5"))).quotes if q.side == "buy"]) == 1


def test_front_upkeep_runs_before_any_depth_upkeep(cfg):
    cfg.books = ["NVDAC", "METAC"]
    ex = PaperExecutor(D(500))
    books = {s: book(sym=s) for s in cfg.books}
    bot = Bot(cfg, fake_feed(books), ex, Ledger(path="/tmp/tmbot-t5.jsonl"), "t", log=lambda *_: None)
    acts = [a for a in bot.plan(books) if a.kind == "place"]
    layers = [a.quote.layer for a in acts]
    assert layers.index("depth") > max(i for i, l in enumerate(layers) if l == "front")


# ================= self-trade guard + taker =================
from tmbot.taker import TakerEngine, own_conflicts  # noqa: E402


def test_own_conflicts():
    from tmbot.executor import LiveOrder
    mine = [LiveOrder("a", "X", "sell", D("100.05"), D(1)), LiveOrder("b", "X", "buy", D("100.00"), D(1)),
            LiveOrder("c", "X", "sell", D("100.10"), D(1))]
    assert [o.order_id for o in own_conflicts("buy", D("100.05"), mine)] == ["a"]   # would lift our own ask
    assert [o.order_id for o in own_conflicts("sell", D("100.00"), mine)] == ["b"]  # would hit our own bid
    assert own_conflicts("buy", D("100.04"), mine) == []


def taker_bot(cfg, ex, fresh_book, log=None):
    cfg.books = ["NVDAC"]
    cfg.taker.enabled = True
    cfg.taker.fill_wait_secs = 0.2
    cfg.taker.cancel_confirm_secs = 0.3
    cfg.taker.book_cooldown_secs = 0
    books = {"NVDAC": fresh_book}
    bot = Bot(cfg, fake_feed(books), ex, Ledger(path="/tmp/tmbot-tk.jsonl"), "t",
              log=log or (lambda *_: None), log_dir="/tmp/tmbot-tk-logs")
    bot.books_now = books
    return bot


def test_taker_round_trip_flattens_and_scores(cfg):
    Ledger(path="/tmp/tmbot-tk.jsonl").path.unlink(missing_ok=True)
    ex = PaperExecutor(D(500))
    tight = book(bid="100.00", ask="100.05", ref="100.02")      # 5 bps
    bot = taker_bot(cfg, ex, tight)
    assert bot.taker.round_trip("NVDAC")
    fills = bot.ledger.fills
    assert [(f.side, f.maker, f.layer) for f in fills] == [("buy", False, "taker"), ("sell", False, "taker")]
    assert ex.total_holding("NVDAC") == 0                       # flat again
    assert bot.taker.budget_left() < cfg.taker.daily_cost_budget_usd


def test_taker_cancels_our_resting_orders_before_trading(cfg):
    ex = PaperExecutor(D(500))
    tight = book(bid="100.00", ask="100.05", ref="100.02")
    bot = taker_bot(cfg, ex, tight)
    own_ask = ex.place("NVDAC", "sell", D("100.05"), D("0.01"), False, "front")   # OUR order is the best ask
    own_bid = ex.place("NVDAC", "buy", D("100.00"), D("0.01"), False, "depth")
    seen = []
    real_place = ex.place

    def spy_place(book_, side, price, qty, taker=False, layer="front"):
        if taker:
            seen.append({o.order_id for o in ex.orders.values() if o.book == book_})
        return real_place(book_, side, price, qty, taker, layer)

    ex.place = spy_place
    bot.taker.round_trip("NVDAC")
    # at the moment ANY taker order was sent, we had zero orders on that book
    assert len(seen) == 2 and all(s == set() for s in seen)
    assert own_ask.order_id not in ex.orders and own_bid.order_id not in ex.orders


def test_taker_skips_when_cancel_not_confirmed(cfg):
    class SlowCancel(PaperExecutor):
        def cancel(self, o):
            o.status = "cancel_pending"  # exchange never confirms

    ex = SlowCancel(D(500))
    bot = taker_bot(cfg, ex, book(bid="100.00", ask="100.05", ref="100.02"))
    ex.place("NVDAC", "sell", D("100.05"), D("0.01"), False, "front")
    sent = []
    real_place = ex.place
    ex.place = lambda *a, **k: sent.append(a) or real_place(*a, **k)
    assert not bot.taker.round_trip("NVDAC")
    assert sent == []                                            # no taker order was sent


def test_taker_respects_spread_and_budget(cfg):
    ex = PaperExecutor(D(500))
    wide = book(bid="100.00", ask="100.20", ref="100.1")          # 20 bps > 10 bps max
    bot = taker_bot(cfg, ex, wide)
    assert not bot.taker.round_trip("NVDAC") and not bot.ledger.fills
    bot2 = taker_bot(cfg, PaperExecutor(D(500)), book(bid="100.00", ask="100.05", ref="100.02"))
    bot2.taker._spent = cfg.taker.daily_cost_budget_usd           # budget used up
    assert not bot2.taker.maybe_trade(bot2.books_now)


def test_taker_prefers_book_of_the_day(cfg):
    cfg.books = ["NVDAC", "METAC"]
    cfg.book_of_the_day = "METAC"
    books = {"NVDAC": book(sym="NVDAC", bid="100.00", ask="100.02", ref="100.01"),
             "METAC": book(sym="METAC", bid="100.00", ask="100.08", ref="100.04")}
    bot = Bot(cfg, fake_feed(books), PaperExecutor(D(500)), Ledger(path="/tmp/tmbot-t6.jsonl"), "t",
              log=lambda *_: None)
    assert bot.taker.candidates(books)[0] == "METAC"


# ================= small-account floor + taker on extra books =================
def test_min_quote_floor_keeps_small_accounts_quoting(cfg):
    cfg.books = ["NVDAC", "METAC"]
    cfg.book_of_the_day = "NVDAC"
    ex = PaperExecutor(D(40))
    books = {s: book(sym=s) for s in cfg.feed_books()}
    bot = Bot(cfg, fake_feed(books), ex, Ledger(path="/tmp/tmbot-t7.jsonl"), "t", log=lambda *_: None)
    acts = bot.plan(books, now=datetime(2026, 11, 19, 18, 0, tzinfo=ET))  # after hours, half size
    placed = {}
    for a in acts:
        if a.kind == "place":
            placed[a.book] = placed.get(a.book, D(0)) + a.quote.notional
    assert placed.get("METAC", 0) >= D("4.8")       # 6% x $40 x 0.5 = $1.2 -> floored to ~$5 (lot rounding)
    assert placed.get("NVDAC", 0) >= D("7.8")       # book of the day floor $8 (lot rounding)
    assert "AMZNC" not in placed                     # taker-only books are not quoted


def test_taker_trades_extra_books_and_leftovers_are_sell_only(cfg):
    cfg.books = ["NVDAC"]
    cfg.taker.extra_books = ["AMZNC"]
    cfg.taker.fill_wait_secs = 0.2
    cfg.taker.cancel_confirm_secs = 0.3
    books = {"NVDAC": book(sym="NVDAC", bid="100.00", ask="100.30", ref="100.15"),   # too wide for taker
             "AMZNC": book(sym="AMZNC", bid="200.00", ask="200.10", ref="200.05")}   # 5 bps
    ex = PaperExecutor(D(500))
    bot = Bot(cfg, fake_feed(books), ex, Ledger(path="/tmp/tmbot-t8.jsonl"), "t", log=lambda *_: None,
              log_dir="/tmp/tmbot-t8-logs")
    bot.books_now = books
    assert bot.taker.candidates(books) == ["AMZNC"]
    # a leftover AMZNC position gets a sell-only quote and blocks new AMZNC round trips
    ex.holdings["AMZNC"] = D("0.05")
    acts = bot.plan(books)
    amz = [a for a in acts if a.book == "AMZNC" and a.kind == "place"]
    assert amz and all(a.side == "sell" for a in amz)
    assert "AMZNC" not in bot.taker.candidates(books)


# ================= taker-first mode: no maker quotes, leftover flatten, sell retries, dust =================
def taker_first_bot(cfg, books, ex, tag):
    cfg.books = []
    cfg.taker.enabled = True
    cfg.taker.extra_books = list(books)
    cfg.taker.fill_wait_secs = 0.2
    cfg.taker.cancel_confirm_secs = 0.3
    cfg.taker.extra_book_cooldown_secs = 0
    Ledger(path=f"/tmp/tmbot-{tag}.jsonl").path.unlink(missing_ok=True)
    bot = Bot(cfg, fake_feed(books), ex, Ledger(path=f"/tmp/tmbot-{tag}.jsonl"), "t", log=lambda *_: None,
              log_dir=f"/tmp/tmbot-{tag}-logs")
    bot.books_now = books
    return bot


def test_taker_first_quotes_nothing_and_botd_is_taker_only(cfg):
    books = {"NVDAC": book(sym="NVDAC", bid="100.00", ask="100.05", ref="100.02"),
             "AMZNC": book(sym="AMZNC", bid="200.00", ask="200.10", ref="200.05")}
    bot = taker_first_bot(cfg, books, PaperExecutor(D(500)), "tf1")
    cfg.book_of_the_day = "METAC"
    assert cfg.all_books() == [] and cfg.taker_only_books()[0] == "METAC"
    bot.ex.holdings["AMZNC"] = D("0.05")                       # leftover: no sell-only maker quote either
    assert [a for a in bot.plan(books) if a.kind == "place"] == []


def test_dust_does_not_block_round_trips(cfg):
    books = {"AMZNC": book(sym="AMZNC", bid="200.00", ask="200.10", ref="200.05")}
    bot = taker_first_bot(cfg, books, PaperExecutor(D(500)), "tf2")
    bot.ex.holdings["AMZNC"] = D("0.001")                      # $0.20: below the $1 minimum
    assert bot.leftover("AMZNC") == 0
    assert bot.taker.candidates(books) == ["AMZNC"]
    bot.ex.holdings["AMZNC"] = D("0.05")                       # $10: a real leftover blocks new trips
    assert bot.taker.candidates(books) == []


def test_leftover_is_flattened_with_a_taker_sell(cfg):
    books = {"AMZNC": book(sym="AMZNC", bid="200.00", ask="200.10", ref="200.05")}
    ex = PaperExecutor(D(500))
    bot = taker_first_bot(cfg, books, ex, "tf3")
    ex.holdings["AMZNC"] = D("0.05")
    assert bot.taker.maybe_trade(books)                        # flattens instead of a new round trip
    sells = [f for f in bot.ledger.fills if f.side == "sell"]
    assert sells and not any(f.maker for f in sells)
    assert bot.leftover("AMZNC") == 0
    assert not any(f.side == "buy" for f in bot.ledger.fills)


def test_flatten_runs_even_with_budget_used_up(cfg):
    books = {"AMZNC": book(sym="AMZNC", bid="200.00", ask="200.10", ref="200.05")}
    ex = PaperExecutor(D(500))
    bot = taker_first_bot(cfg, books, ex, "tf4")
    bot.taker._spent = cfg.taker.daily_cost_budget_usd
    ex.holdings["AMZNC"] = D("0.05")
    assert bot.taker.maybe_trade(books) and bot.leftover("AMZNC") == 0


def test_sell_leg_retries_after_a_failure(cfg):
    books = {"AMZNC": book(sym="AMZNC", bid="200.00", ask="200.10", ref="200.05")}
    ex = PaperExecutor(D(500))
    bot = taker_first_bot(cfg, books, ex, "tf5")
    real_place, failed = ex.place, []

    def flaky(book_, side, price, qty, taker=False, layer="front"):
        if side == "sell" and not failed:
            failed.append(1)
            raise ApiError("POST", "/orders", 500, {"message": "temporary"})
        return real_place(book_, side, price, qty, taker, layer)

    ex.place = flaky
    assert bot.taker.round_trip("AMZNC")
    assert failed and ex.total_holding("AMZNC") == 0           # second attempt sold it
    cfg.taker.sell_retries = 0
    failed.clear()
    bot.taker.last_trade.clear()
    assert bot.taker.round_trip("AMZNC")
    assert ex.total_holding("AMZNC") > 0                       # no retries -> leftover remains


# ================= sweep: take deeper levels than the best price =================
def test_sweep_off_caps_trip_at_best_level_size(cfg):
    thin = Book("AMZNC", D("200.00"), D("0.0125"), D("200.10"), D("0.0125"), 1, 1, None, D(0), 0,
                D("200.05"), int(time.time() * 1e9), fetched_at=time.time(), reference_changed_at=time.time())
    books = {"AMZNC": thin}
    cfg.taker.sweep_bps = D(0)
    bot = taker_first_bot(cfg, books, PaperExecutor(D(500)), "sw1")
    assert bot.taker._size(thin, D(40)) == D("0.012")          # ~$2.50: what shows at the best price


def test_sweep_sizes_by_cash_and_sends_limits_past_the_best_price(cfg):
    thin = Book("AMZNC", D("200.00"), D("0.0125"), D("200.10"), D("0.0125"), 1, 1, None, D(0), 0,
                D("200.05"), int(time.time() * 1e9), fetched_at=time.time(), reference_changed_at=time.time())
    books = {"AMZNC": thin}
    cfg.taker.sweep_bps = D(10)
    ex = PaperExecutor(D(500))
    bot = taker_first_bot(cfg, books, ex, "sw2")
    assert bot.taker._size(thin, D(40)) == qty_for_notional(D(40), bot.taker.buy_limit(D("200.10")))
    assert bot.taker.buy_limit(D("200.10")) == D("200.300")     # ask + 10 bps, on the tick
    assert bot.taker.sell_limit(D("200.00")) == D("199.800")    # bid - 10 bps, on the tick
    sent = []
    real_place = ex.place
    ex.place = lambda b, side, price, qty, taker=False, layer="front": sent.append((side, price, qty)) or \
        real_place(b, side, price, qty, taker, layer)
    assert bot.taker.round_trip("AMZNC")
    buys = [s for s in sent if s[0] == "buy"]
    assert buys[0][1] == D("200.300") and buys[0][2] * D("200.10") > D(30)   # one big order, not $2.50
    assert bot.leftover("AMZNC") == 0                          # sold back; at most sub-$1 dust remains


def test_sweep_cost_is_checked_against_budget_worst_case(cfg):
    books = {"AMZNC": book(sym="AMZNC", bid="200.00", ask="200.10", ref="200.05")}
    cfg.taker.sweep_bps = D(10)
    bot = taker_first_bot(cfg, books, PaperExecutor(D(500)), "sw3")
    bot.taker._spent = cfg.taker.daily_cost_budget_usd - D("0.05")  # 5 cents left < worst case ~$0.06
    assert not bot.taker.round_trip("AMZNC") and not bot.ledger.fills


# ================= Round 2: 10x books, day multipliers, taker fees =================
LOW = ["AAPLC", "MSFTC", "AMZNC", "SNDKC", "ANTC", "AMDC", "HOODC", "SPY", "QQQ", "MSTR", "TSLA", "NVDA"]


def test_december_config():
    c = load_config("config.yaml")
    assert not c.taker_first() and set(c.all_books()) == set(LOW) == set(c.points.low_liquidity_books)
    assert c.points.mult("NVDA", "2026-12-22") == 30 and c.points.mult("NVDA", "2026-12-23") == 10
    assert c.points.mult("NVDAC", "2026-12-23") == 1
    assert c.taker.fee_bps == 10 and c.taker.sweep_bps == 0
    assert session(datetime(2026, 12, 25, 11, tzinfo=ET), c.pace) != "regular"
    assert session(datetime(2026, 12, 24, 14, tzinfo=ET), c.pace) != "regular"


def test_points_multiplier_is_saved_and_old_rounds_are_skipped(tmp_path):
    led = Ledger(path=tmp_path / "f.jsonl")
    led.record(Fill(100, "NVDA", "buy", D(1), D(10), maker=True, order_id="old"))
    led.record(Fill(200, "NVDA", "buy", D(1), D(10), maker=True, order_id="new", mult=D(30)))
    again = Ledger(path=tmp_path / "f.jsonl")
    again.load(since=150)
    assert [f.points for f in again.fills] == [D(900)]


def test_taker_fee_counts_in_cost_budget_and_pnl(cfg):
    books = {"SPY": book(sym="SPY", bid="100.00", ask="100.001", ref="100.00")}
    bot = taker_first_bot(cfg, books, PaperExecutor(D(500)), "fee1")
    assert bot.taker.round_trip("SPY")
    vol = sum(f.notional for f in bot.ledger.fills)
    assert abs((cfg.taker.daily_cost_budget_usd - bot.taker.budget_left()) - vol / 1000) < D("0.002")
    assert abs(bot.ledger.fees - vol / 1000) < D("0.0001") and bot.ledger.realized() < 0


def test_cost_cap_only_allows_cheap_points(cfg):
    books = {"SPY": book(sym="SPY", bid="100.00", ask="100.001", ref="100.00"),
             "NVDAC": book(sym="NVDAC", bid="100.00", ask="100.001", ref="100.00")}
    bot = taker_first_bot(cfg, books, PaperExecutor(D(500)), "cap1")
    cfg.points.low_liquidity_books = ["SPY"]
    cfg.taker.max_cost_per_1k_pts = D("0.13")
    assert bot.taker.candidates(books) == ["SPY"]              # ~$0.10 vs ~$1.00 per 1,000 points
    assert not bot.taker.round_trip("NVDAC")


def test_day_budget_overrides_default(cfg):
    from tmbot.sessions import now_et
    bot = taker_first_bot(cfg, {}, PaperExecutor(D(500)), "day1")
    cfg.taker.budget_by_day = {now_et().date().isoformat(): 4.5}
    assert bot.taker.budget_left() == D("4.5")


def test_low_liquidity_book_joins_the_best_price(cfg):
    b = book(sym="SPY", bid="100.000", ask="100.001", ref="100.0005")
    far = decide(b, cfg, params(position_qty=D("0.5")))
    cfg.points.low_liquidity_books = ["SPY"]
    near = decide(b, cfg, params(position_qty=D("0.1")))
    top = lambda d, side: next(q.price for q in d.quotes if q.side == side and q.layer == "front")
    flat = decide(b, cfg, params())
    assert top(flat, "buy") == D("100.000") and top(far, "buy") < D("99.95")
    assert top(near, "sell") == D("100.001")


def test_cash_is_reserved_for_taker_trips(cfg):
    cfg.books = ["SPY"]
    books = {"SPY": book(sym="SPY")}
    cfg.sizing.quote_pct = cfg.sizing.book_cap_pct = D(1)
    cfg.sizing.total_stock_cap_pct = D(1)
    cfg.taker.cash_reserve_pct = D("0.5")
    bot = Bot(cfg, fake_feed(books), PaperExecutor(D(20)), Ledger(path="/tmp/tmbot-res.jsonl"), "t",
              log=lambda *_: None, log_dir="/tmp/tmbot-res-logs")
    used = lambda: sum(a.quote.notional for a in bot.plan(books, now=datetime(2026, 12, 22, 11, tzinfo=ET))
                       if a.kind == "place")
    assert used() < D(10)
    bot.taker._spent = D(25)                                    # budget used: makers get all the cash
    assert used() > D(9.5)


def test_taker_stops_at_equity_floor(cfg):
    books = {"SPY": book(sym="SPY", bid="100.00", ask="100.001", ref="100.00")}
    bot = taker_first_bot(cfg, books, PaperExecutor(D(20)), "floor1")
    cfg.taker.min_equity_usd = D(25)
    assert not bot.taker.maybe_trade(books) and not bot.ledger.fills
    cfg.taker.min_equity_usd = D("4.5")
    assert bot.taker.maybe_trade(books)


def test_taker_stops_when_real_cost_is_too_high_and_remembers(cfg, tmp_path):
    from tmbot.taker import TakerEngine
    books = {"SPY": book(sym="SPY", bid="100.00", ask="100.001", ref="100.00")}
    bot = taker_first_bot(cfg, books, PaperExecutor(D(500)), "gate1")
    cfg.taker.gate_after_usd, cfg.taker.max_cost_vs_fees = D(3), D("1.35")
    bot.taker._track(time.time(), D("2.9"), D(1))
    assert bot.taker.stopped() == ""                            # not enough spent to judge
    bot.taker._track(time.time(), D("0.2"), D("0.1"))
    assert "no more today" in bot.taker.stopped() and not bot.taker.maybe_trade(books)
    bot.taker.trip_fee_sum = D(3)
    assert bot.taker.stopped() == ""                            # 1.03x the fees is fine
    bot.log_dir = tmp_path
    (tmp_path / "taker.jsonl").write_text(json.dumps({"ts": time.time(), "cost": "4", "est_fee": "1"}) + "\n")
    assert "no more today" in TakerEngine(bot).stopped()


def test_higher_real_fee_is_charged(cfg):
    books = {"SPY": book(sym="SPY", bid="100.00", ask="100.001", ref="100.00")}
    ex = PaperExecutor(D(500))
    bot = taker_first_bot(cfg, books, ex, "fee2")
    real = ex.poll_fills

    def pricey(b):
        fs = real(b)
        for f in fs:
            f.fee = f.notional * D("0.002")                     # 20 bps instead of 10
        return fs

    ex.poll_fills = pricey
    assert bot.taker.round_trip("SPY")
    assert bot.taker.trip_cost_sum > D("1.9") * bot.taker.trip_fee_sum


def test_price_loss_limit_ignores_planned_taker_costs(tmp_path):
    r = RiskState(tmp_path / "risk.json")
    big = (D(65), D(90))
    assert r.check(D(0), D(0), *big, price_max=D(10)) is None
    r.add_taker_cost(D(40))
    assert r.check(D(-45), D(0), *big, price_max=D(10)) is None        # $40 planned fees + $5 price loss
    assert "price loss limit" in r.check(D(-45), D(-6), *big, price_max=D(10))
    assert r.halted()


def test_runner_restarts_after_crash_and_freeze_then_cancels(tmp_path, monkeypatch):
    import sys
    from datetime import timedelta
    import run_bot
    monkeypatch.chdir(tmp_path)
    runs = []

    def fake(minutes):
        runs.append(minutes)
        code = {1: "raise SystemExit(1)", 2: "import time; time.sleep(60)"}.get(len(runs), "pass")
        return [sys.executable, "-c", code]

    cancel = [sys.executable, "-c", "open('cancelled','a').write('x')"]
    run_bot.supervise(datetime.now(ET) + timedelta(seconds=5), fake, cancel, restart_delay=0.3,
                      freeze_secs=1, check_secs=0.2)
    log = (tmp_path / "logs/runner.log").read_text()
    assert len(runs) >= 3 and "exited (code 1)" in log and "WATCHDOG" in log
    assert len((tmp_path / "cancelled").read_text()) == 2              # after the freeze, and at the end


def test_stuck_shares_are_sold_so_trips_can_continue(cfg):
    good = book(sym="AMDC", bid="475.243", ask="475.244", ref="475.24")
    books = {"AMDC": good}
    ex = PaperExecutor(D(500))
    bot = taker_first_bot(cfg, books, ex, "stuck1")
    cfg.books = ["AMDC"]                                        # maker quotes on, like December
    cfg.taker.no_bid_wait_secs = 0
    n = []

    def fresh(sym):                                             # the bid vanishes right after our buy
        n.append(1)
        return good if len(n) <= 2 or any(f.side == "buy" for f in bot.ledger.fills) is False else \
            book(sym="AMDC", bid=None, ask="475.244", ref="475.24")

    bot.feed.fresh = fresh
    assert bot.taker.round_trip("AMDC") and bot.leftover("AMDC") > 0
    bot.feed.fresh = lambda s: good
    assert not bot.taker.flatten(books)                         # just bought: give the maker ask a chance
    bot.taker.held_since["AMDC"] -= 60
    assert bot.taker.maybe_trade(books) and bot.leftover("AMDC") == 0
    ex.holdings["AMDC"] = D("0.024")
    bot.taker.held_since["AMDC"] = 0
    bot.taker._spent = cfg.taker.daily_cost_budget_usd          # no budget (Dec 23+): makers handle it
    assert not bot.taker.flatten(books)
