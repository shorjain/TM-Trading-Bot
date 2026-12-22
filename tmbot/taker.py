"""Taker round trips (approved by True Markets, 2026-11-19).

Buy at the best ask, then immediately sell the same quantity at the best bid. Points: 1x per
side, so a round trip of notional N earns ~2N points (4N on the book of the day) and costs
~spread x N. Runs only in spare order-action slots, on tight books, within a daily cost budget.

SELF-TRADE GUARD. The API has no client-order-id or self-trade prevention we can rely on. Our
resting orders are often the best bid/ask (front layer), and once those are cancelled our own
depth layer can become the best price. So before ANY taker leg we:
  1. cancel EVERY order of ours on that book (both sides, both layers),
  2. wait until the exchange confirms each one final (canceled/filled), or abort,
  3. re-read a fresh book and re-check that we have no order left on that book,
and only then send the taker order. Maker quotes return on the next loop.
"""

from __future__ import annotations

import json
import time
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from .client import ApiError
from .sessions import ET, now_et
from .increments import meets_min_notional, qty_for_notional, round_price, round_qty

D = Decimal
BPS = D(10_000)


def own_conflicts(taker_side: str, limit: Decimal, own_orders) -> list:
    """Our orders that a taker order on `taker_side` at `limit` could trade against:
    a taker buy can hit our sells priced <= limit; a taker sell can hit our buys >= limit.
    Orders whose cancel isn't confirmed yet still count."""
    if taker_side == "buy":
        return [o for o in own_orders if o.side == "sell" and o.price <= limit]
    return [o for o in own_orders if o.side == "buy" and o.price >= limit]


class TakerEngine:
    def __init__(self, bot):
        self.bot = bot
        self.cfg = bot.cfg.taker
        self.last_trade: dict[str, float] = {}
        self.path = Path(bot.log_dir) / "taker.jsonl"
        self._stop_note = ""
        self.held_since: dict[str, float] = {}
        self.trip_day, self.trip_cost_sum, self.trip_fee_sum = "", D(0), D(0)
        self._load_today()

    def _load_today(self) -> None:
        """Today's (ET) trip costs so far, so the reality check survives a restart."""
        if not self.path.exists():
            return
        for line in self.path.read_text().splitlines():
            r = json.loads(line) if line.strip() else {}
            if "est_fee" in r:
                self._track(r["ts"], D(r["cost"]), D(r["est_fee"]))

    def _track(self, ts: float, cost: Decimal, est_fee: Decimal) -> None:
        day = datetime.fromtimestamp(ts, ET).date().isoformat()
        if day != self.trip_day:
            self.trip_day, self.trip_cost_sum, self.trip_fee_sum = day, D(0), D(0)
        self.trip_cost_sum += cost
        self.trip_fee_sum += est_fee

    def stopped(self) -> str:
        """Why no new round trips should start right now ("" = fine)."""
        c = self.cfg
        if c.min_equity_usd > 0 and self.bot._equity()[0] <= c.min_equity_usd:
            return f"equity is down to the ${c.min_equity_usd} floor"
        if (c.max_cost_vs_fees > 0 and self.trip_day == now_et().date().isoformat() and self.trip_fee_sum > 0
                and self.trip_cost_sum >= c.gate_after_usd
                and self.trip_cost_sum > c.max_cost_vs_fees * self.trip_fee_sum):
            return (f"today's trips cost {self.trip_cost_sum / self.trip_fee_sum:.2f}x the expected fees "
                    f"(limit {c.max_cost_vs_fees}x); no more today")
        return ""

    # ------------------------------------------------------------------ helpers
    def buy_limit(self, ask: Decimal) -> Decimal:
        """Taker buy limit: the best ask, or up to `sweep_bps` above it to also take deeper asks."""
        if self.cfg.sweep_bps <= 0:
            return ask
        return max(ask, round_price(ask * (1 + self.cfg.sweep_bps / BPS), "buy"))

    def sell_limit(self, bid: Decimal) -> Decimal:
        """Taker sell limit: the best bid, or down to `sweep_bps` below it to also hit deeper bids."""
        if self.cfg.sweep_bps <= 0:
            return bid
        return min(bid, round_price(bid * (1 - self.cfg.sweep_bps / BPS), "sell"))

    def _size(self, fb, usd: Decimal) -> Decimal:
        """Round-trip size. Without a sweep it's capped by what shows at the best bid/ask; with a
        sweep only by cash (deeper levels fill the rest; any unsold part is retried/flattened)."""
        qty = qty_for_notional(usd, self.buy_limit(fb.ask))
        if self.cfg.sweep_bps <= 0:
            qty = min(qty, round_qty(fb.ask_qty, fb.ask), round_qty(fb.bid_qty, fb.bid))
        return qty

    def budget_left(self) -> Decimal:
        spent = self.bot.risk.taker_cost_today() if self.bot.risk else getattr(self, "_spent", D(0))
        by_day = self.cfg.budget_by_day.get(now_et().date().isoformat())
        budget = self.cfg.daily_cost_budget_usd if by_day is None else D(str(by_day))
        return budget - spent

    def trip_cost(self, buy_px: Decimal, sell_px: Decimal, qty: Decimal) -> Decimal:
        """Round-trip cost: price difference plus the taker fee on both legs."""
        return (buy_px - sell_px) * qty + (buy_px + sell_px) * qty * self.cfg.fee_bps / BPS

    def cost_per_1k(self, sym: str, b) -> Decimal:
        """Estimated dollars per 1,000 points for a round trip at the current best prices."""
        buy, sell = self.buy_limit(b.ask), self.sell_limit(b.bid)
        return self.trip_cost(buy, sell, D(1)) / ((buy + sell) * self.bot.points_mult(sym)) * 1000

    def too_costly(self, sym: str, b) -> bool:
        cap = self.cfg.max_cost_per_1k_pts
        return cap > 0 and self.cost_per_1k(sym, b) > cap

    def _charge(self, usd: Decimal) -> None:
        if self.bot.risk:
            self.bot.risk.add_taker_cost(usd)
        else:
            self._spent = getattr(self, "_spent", D(0)) + usd

    def candidates(self, books: dict) -> list[str]:
        out = []
        now = time.time()
        quoted = set(self.bot.cfg.all_books())
        for sym in self.bot.cfg.all_books() + self.bot.cfg.taker_only_books():
            b = books.get(sym)
            d = self.bot.last_decisions.get(sym)
            if b is None or not b.bid or not b.ask or (d is not None and d.pull):
                continue
            # quoted books already fed their mid to the volatility guard in plan(); others feed it here
            paused = self.bot.vol.paused_until.get(sym, 0) > now if sym in quoted else self.bot.vol.update(sym, b.mid)
            if paused:
                continue
            if sym not in quoted and self.bot.leftover(sym, b.bid) > 0:
                continue  # leftover from a previous trip: flatten it first (sub-$1 dust doesn't count)
            cooldown = self.cfg.book_cooldown_secs if sym in quoted else self.cfg.extra_book_cooldown_secs
            if now - self.last_trade.get(sym, 0) < cooldown:
                continue
            if b.spread_bps is None or b.spread_bps > self.cfg.max_spread_bps or self.too_costly(sym, b):
                continue
            out.append(sym)
        botd = self.bot.cfg.book_of_the_day
        # book of the day first (2x points), then books we DON'T quote (no quotes to clear), then tightest
        out.sort(key=lambda s_: (not (self.cfg.prefer_book_of_the_day and s_ == botd), s_ in quoted,
                                 self.cost_per_1k(s_, books[s_])))
        return out

    def _poll(self, sym: str) -> None:
        """Process fills/status for our orders (records any fills through the bot)."""
        fresh = self.bot.feed.fresh(sym)
        books = {sym: fresh} if fresh else self.bot.books_now
        for f in self.bot.ex.poll_fills(books):
            self.bot.record_fill(f)

    def clear_book(self, sym: str) -> bool:
        """Self-trade guard steps 1-2: cancel all our orders on `sym` and wait for confirmation."""
        for o in list(self.bot.own_orders_on(sym)):
            if o.status != "cancel_pending":
                try:
                    self.bot.ex.cancel(o)
                except ApiError as e:
                    self.bot.log(f"  - taker {sym}: couldn't cancel our {o.side} [{o.layer}] ({e}); skipping")
                    return False
        deadline = time.time() + self.cfg.cancel_confirm_secs
        while self.bot.own_orders_on(sym):
            if time.time() > deadline:
                self.bot.log(f"  - taker {sym}: our cancels not confirmed in time; skipping (self-trade guard)")
                return False
            time.sleep(0.4)
            self._poll(sym)
        return True

    def _leg(self, sym: str, side: str, qty: Decimal, price: Decimal):
        """Send one taker leg (limit at the touch), wait briefly, cancel any remainder.
        Returns (filled_qty, avg_price)."""
        o = self.bot.ex.place(sym, side, price, qty, True, "taker")
        start_exec = D(0)
        deadline = time.time() + self.cfg.fill_wait_secs
        while o.order_id in self.bot.ex.orders and time.time() < deadline:
            time.sleep(0.3)
            self._poll(sym)
        if o.order_id in self.bot.ex.orders:  # still resting: don't leave a taker order behind
            try:
                self.bot.ex.cancel(o)
            except ApiError:
                pass
            end = time.time() + self.cfg.cancel_confirm_secs
            while o.order_id in self.bot.ex.orders and time.time() < end:
                time.sleep(0.4)
                self._poll(sym)
        filled = o.executed - start_exec
        avg = (o.exec_value / o.executed) if o.executed else price
        return filled, avg

    def _guard_ok(self, sym: str, side: str, limit: Decimal) -> bool:
        """Self-trade guard step 3: nothing of ours left that this taker order could hit."""
        own = self.bot.own_orders_on(sym)
        if own or own_conflicts(side, limit, own):
            self.bot.log(f"  - taker {sym} {side}: we still have {len(own)} order(s) on the book; skipped")
            return False
        return True

    def _sell(self, sym: str, qty: Decimal, budget_check=None) -> tuple[Decimal, Decimal]:
        """Taker-sell `qty` at the best bid, retrying the unfilled rest up to `sell_retries` more
        times against a fresh book. Stops early if the rest is below the $1 minimum (dust), the
        bid is gone, or `budget_check(bid, qty)` says no. Returns (sold_qty, avg_price)."""
        bot = self.bot
        sold, value = D(0), D(0)
        for attempt in range(1 + max(self.cfg.sell_retries, 0)):
            fb = bot.feed.fresh(sym)
            if not fb or not fb.bid:
                bot.log(f"  . taker {sym}: no bid to sell to right now")
                time.sleep(self.cfg.no_bid_wait_secs)
                continue
            limit = self.sell_limit(fb.bid)
            rest = round_qty(qty - sold, limit)
            if not meets_min_notional(rest, limit):
                break
            if budget_check is not None and not budget_check(limit, rest):
                bot.log(f"  - taker {sym}: selling {rest} @ {limit} would exceed the taker budget; held")
                break
            if not self._guard_ok(sym, "sell", limit):
                break
            if attempt:
                bot.log(f"  . taker {sym}: sell retry {attempt}: {rest} @ {limit}")
            try:
                q, px = self._leg(sym, "sell", rest, limit)
            except ApiError as e:
                bot.log(f"  ! taker {sym} sell failed: {e}")
                continue
            sold += q
            value += q * px
        return sold, (value / sold if sold else D(0))

    def flatten(self, books: dict) -> bool:
        """Taker-first mode: sell leftover shares on taker-only books at the bid (sub-$1 dust is
        ignored). Runs before new round trips and even when the taker budget is used up, since it
        reduces risk. Skips books wider than risk.max_book_spread_bps. True if it acted.

        With maker quotes on: while there is taker budget left, shares held longer than
        `unstick_secs` are sold too (only on tight books), so a trip whose sell didn't go
        through can't tie up the cash. The sale costs no more per point than a normal trip."""
        bot = self.bot
        first = bot.cfg.taker_first()
        ready = bot.cfg.taker_only_books()
        if not first:
            now, ready = time.time(), []
            for sym in bot.cfg.all_books():
                if bot.leftover(sym) <= 0:
                    self.held_since.pop(sym, None)
                elif now - self.held_since.setdefault(sym, now) >= self.cfg.unstick_secs:
                    ready.append(sym)
            if self.budget_left() <= 0:
                return False
        max_spread = bot.cfg.risk.max_book_spread_bps if first else self.cfg.max_spread_bps
        for sym in ready:
            b = books.get(sym)
            if b is None or not b.bid or not b.ask or b.spread_bps is None:
                continue
            if b.spread_bps > max_spread:
                continue
            qty = bot.leftover(sym, b.bid)
            if qty <= 0 or not self.clear_book(sym):
                continue
            pos = bot.ledger.positions.get(sym)
            avg = pos.avg if pos is not None and pos.qty else None  # read before the sell changes it
            bot.log(f"  > FLATTEN {sym}: sell leftover {qty} @ ~{b.bid} (spread {b.spread_bps:.1f} bps)")
            sold, px = self._sell(sym, qty)
            cost = max(((avg or px) - px) * sold, D(0)) + sold * px * self.cfg.fee_bps / BPS
            self._charge(cost)
            with self.path.open("a") as fh:
                fh.write(json.dumps({"ts": time.time(), "book": sym, "flatten": True, "sold": str(sold),
                                     "points": str(sold * px * bot.points_mult(sym)),
                                     "sell_px": str(px), "cost": str(cost)}) + "\n")
            bot.log(f"  < FLATTEN {sym}: sold {sold} of {qty} @ {px:.4f}; cost ${cost:.4f}")
            self.last_trade[sym] = time.time()
            return True
        return False

    # ------------------------------------------------------------------ round trip
    def maybe_trade(self, books: dict) -> bool:
        if self.flatten(books):
            return True
        if self.budget_left() <= 0:
            return False
        why = self.stopped()
        if why != self._stop_note:
            self._stop_note = why
            self.bot.log(f"  - taker trips paused: {why}" if why else "  - taker trips resumed")
        if why:
            return False
        for sym in self.candidates(books):
            if self.round_trip(sym):
                return True
        return False

    def round_trip(self, sym: str) -> bool:
        bot, cfg = self.bot, self.cfg
        self.last_trade[sym] = time.time()
        fb = bot.feed.fresh(sym)
        if not fb or not fb.bid or not fb.ask or fb.spread_bps is None or fb.spread_bps > cfg.max_spread_bps:
            return False
        equity, _ = bot._equity()
        z = bot.cfg.sizing
        buffer = max(equity * z.usdc_buffer_pct, z.usdc_buffer_min_usd)
        own_bid_hold = sum((o.hold_usd for o in bot.own_orders_on(sym)), D(0))  # freed when we cancel
        cash = bot.ex.usd_total() - bot.ex.bid_holds() + own_bid_hold - buffer
        usd = min(cfg.max_trade_usd, cash)
        qty = self._size(fb, usd)
        if qty * fb.ask < max(cfg.min_trade_usd, D(1)) or not meets_min_notional(qty, fb.bid):
            return False
        est_cost = self.trip_cost(self.buy_limit(fb.ask), self.sell_limit(fb.bid), qty)  # worst case with a sweep
        if self.too_costly(sym, fb):
            return False
        if est_cost > self.budget_left():
            return False

        # --- self-trade guard: clear the book of our orders, then re-read it ---
        if not self.clear_book(sym):
            return False
        fb = bot.feed.fresh(sym)
        if not fb or not fb.bid or not fb.ask or fb.spread_bps is None or fb.spread_bps > cfg.max_spread_bps:
            bot.log(f"  - taker {sym}: spread moved after clearing our quotes; skipped")
            return False
        if self.too_costly(sym, fb):
            return False
        qty = min(qty, self._size(fb, usd))
        buy_lim = self.buy_limit(fb.ask)
        if not meets_min_notional(qty, fb.bid) or not self._guard_ok(sym, "buy", buy_lim):
            return False

        fees0 = bot.ledger.fees
        # --- leg 1: buy at the ask (up to buy_lim with a sweep) ---
        sweep = f", limit {buy_lim}" if buy_lim != fb.ask else ""
        bot.log(f"  > TAKER {sym}: buy {qty} @ {fb.ask}{sweep} then sell @ ~{fb.bid} (spread {fb.spread_bps:.1f} bps)")
        try:
            q1, buy_px = self._leg(sym, "buy", qty, buy_lim)
        except ApiError as e:
            bot.log(f"  ! taker {sym} buy failed: {e}")
            return False
        if q1 <= 0:
            bot.log(f"  - taker {sym}: buy didn't fill (ask moved)")
            return True

        # --- leg 2: sell the same quantity at the bid, right away ---
        sold, sell_px = self._sell(sym, q1, budget_check=lambda px, q: self.trip_cost(buy_px, px, q) <= self.budget_left())
        if sold < q1:
            later = "the next loop will flatten it" if bot.cfg.taker_first() else "maker quotes will sell it near fair"
            bot.log(f"  - taker {sym}: {q1 - sold} left after the round trip; {later}")
        est_fee = (q1 * buy_px + sold * sell_px) * cfg.fee_bps / BPS
        cost = (buy_px - sell_px) * sold + max(est_fee, bot.ledger.fees - fees0)  # the real fee if higher
        self._track(time.time(), cost, est_fee)
        self._charge(max(cost, D(0)))
        mult = bot.points_mult(sym)
        pts = (q1 * buy_px + sold * sell_px) * mult
        rec = {"ts": time.time(), "book": sym, "qty": str(q1), "buy_px": str(buy_px), "sold": str(sold),
               "sell_px": str(sell_px), "cost": str(cost), "points": str(pts), "mult": str(mult),
               "est_fee": str(est_fee)}
        with self.path.open("a") as fh:
            fh.write(json.dumps(rec) + "\n")
        bot.log(f"  < TAKER {sym}: +{pts:.0f} pts for ${cost:.4f}"
                f"{f' (${cost / pts * 1000:.3f} per 1k pts)' if pts else ''}; budget left ${self.budget_left():.2f}")
        return True
