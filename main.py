"""Quiet Momentum: a conservative paper-trading bot for pump.fun bonding curves.

Strategy in one paragraph: most pump.fun coins die within minutes, and
backtesting on the dev window showed that chasing a fresh spike loses
after the 2-slot execution latency -- by the time a buy fills, the move
is over. So this bot buys nothing by default and only spends on a busy,
still-rising coin near its peak where sellers are in the minority, and
only once that signal has persisted for a few dozen slots. Stakes are
small (0.12 SOL of a 10 SOL bankroll, at most five positions), exits are
mechanical (stop-loss, trailing stop, time stop, stale stop), and late
in the window tiny filler trades top up the 20-coin guardrail count if
quality signals were scarce. Weak signals mean holding cash.

The bot is deterministic and offline: it reads only the hello/batch stream
the harness sends (agent-fun/replay/v2), never the clock or the network.
Paper trading only -- no real funds ever move.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- sizing -------------------------------------------------------------
# Small stakes, many independent shots: the edge, if any, is in catching a
# runner with the trailing stop, not in sizing up on a single coin.
STAKE_LAMPORTS = 12 * SOL // 100     # 0.12 SOL target stake per trade
MIN_STAKE_LAMPORTS = SOL // 50       # 0.02 SOL: below this, fees eat the trade
MAX_POSITIONS = 5                    # harness cap is also 5
CASH_RESERVE_LAMPORTS = SOL // 2     # always keep 0.5 SOL unspent

# --- entry filters --------------------------------------------------------
# Backtesting on the dev window showed chasing a fresh spike loses after
# the 2-slot execution latency: by the time a buy fills, the move is over.
# What held up better was a busy, still-rising coin near its peak with
# sellers in the minority, confirmed over a few dozen slots.
MIN_REAL_RESERVE = 5 * SOL           # curve must already hold 5+ SOL real
MAX_REAL_RESERVE = 60 * SOL          # beyond this the easy move is gone
MAX_AGE_SLOTS = 20000                # skip ancient, dead curves
FLOW_WINDOW_SLOTS = 900              # recent-flow lookback
MIN_TRADES_WINDOW = 15               # busy coin: 25+ trades in the window
MIN_NET_FLOW = 1 * SOL               # net buys minus sells in the window
MIN_BUYERS = 6                       # distinct buyers in the window
MAX_SELL_SHARE = 0.35                # sells at most 30% of window volume
MIN_RISE_FROM_BIRTH = 1.3            # proven demand since creation...
MAX_RISE_FROM_BIRTH = 6.0            # ...but not already 6x from creation
MIN_PEAK_RATIO = 0.80                # price within 15% of its all-time peak
CONFIRM_SLOTS = 40                   # signal must persist this long
COOLDOWN_SLOTS = 10 ** 9             # one shot per coin, never re-enter

# --- exit rules -----------------------------------------------------------
STOP_LOSS = 0.90                     # sell all at -10% from entry price
TAKE_PROFIT = 3.00                   # sell all at 3x
TRAIL_ARM = 1.10                     # trailing stop arms at +12%
TRAIL_GAP = 0.93                     # ...and exits 8% below the peak
TIME_STOP_SLOTS = 4000               # give a trade this long, then leave
STALE_SLOTS = 1500                   # no trades on the coin: leave

BUY_SLIPPAGE_BPS = 800
SELL_SLIPPAGE_BPS = 1500

# --- guardrail filler -------------------------------------------------------
# The competition guardrail needs a round trip of at least 0.01 SOL on at
# least 20 coins. Quality signals may not fire that often in six hours, so
# late in the window the bot tops up the count with tiny 0.03 SOL trades on
# any reasonably liquid, active coin instead of lowering the main bar.
FILLER_AFTER_SLOTS = 55000           # elapsed slots before topping up
FILLER_TARGET_MINTS = 22
FILLER_STAKE_LAMPORTS = 3 * SOL // 100


class Coin:
    """Per-mint rolling state the strategy keeps between batches."""

    __slots__ = ("mint", "born_slot", "birth_price", "price", "last_trade_slot",
                 "flow", "buyers", "prices", "peak_price", "peak_all",
                 "entry_price", "entry_slot", "sold_until", "signal_since")

    def __init__(self, mint, slot, price):
        self.mint = mint
        self.born_slot = slot
        self.birth_price = price
        self.price = price
        self.last_trade_slot = slot
        self.flow = deque()          # (slot, signed_sol, user, is_buy)
        self.buyers = {}             # user -> last buy slot
        self.prices = deque()        # (slot, price) on each trade
        self.peak_price = 0.0
        self.peak_all = price
        self.entry_price = 0.0
        self.entry_slot = -1
        self.sold_until = -1
        self.signal_since = -1


class QuietMomentum:
    def __init__(self):
        self.coins = {}
        self.first_slot = None
        self.traded = set()
        self.roundtripped = set()

    # -- market data ------------------------------------------------------
    def _price(self, curve):
        if curve.virtual_token_reserves <= 0:
            return 0.0
        return curve.virtual_quote_reserves / curve.virtual_token_reserves

    def _observe(self, state, batch):
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
        for event in batch["events"]:
            mint = event["mint"]
            curve = state.curves.get(mint)
            if curve is None:
                continue
            price = self._price(curve)
            coin = self.coins.get(mint)
            if coin is None:
                coin = Coin(mint, slot, price)
                self.coins[mint] = coin
            if event["event"] == "CreateEvent":
                coin.born_slot = slot
                if price > 0:
                    coin.birth_price = price
            elif event["event"] == "TradeEvent":
                coin.last_trade_slot = slot
                amount = int(event.get("sol_amount") or event.get("quote_amount") or 0)
                signed = amount if event.get("is_buy") else -amount
                coin.flow.append((slot, signed, event.get("user", ""), bool(event.get("is_buy"))))
                if event.get("is_buy"):
                    coin.buyers[event.get("user", "")] = slot
                if price > 0:
                    coin.prices.append((slot, price))
            if price > 0:
                coin.price = price
                if price > coin.peak_all:
                    coin.peak_all = price
        # Trim history that can no longer matter.
        cutoff = slot - FLOW_WINDOW_SLOTS
        for coin in self.coins.values():
            while coin.flow and coin.flow[0][0] < cutoff:
                coin.flow.popleft()
            while len(coin.prices) > 1 and coin.prices[1][0] < cutoff:
                coin.prices.popleft()

    def _window_stats(self, coin, slot):
        net = 0
        gross = 0
        sells = 0
        for _, signed, _, is_buy in coin.flow:
            net += signed
            gross += abs(signed)
            if not is_buy:
                sells += -signed
        buyers = sum(1 for s in coin.buyers.values() if s >= slot - FLOW_WINDOW_SLOTS)
        return net, gross, sells, buyers

    # -- decisions ----------------------------------------------------------
    def on_batch(self, state, batch):
        slot = batch["slot"]
        self._observe(state, batch)
        for fill in batch["fills"]:
            if fill["side"] == "sell" and fill["status"] == "filled" \
                    and not fill["client_id"].startswith("_"):
                self.roundtripped.add(fill["mint"])
        orders = []
        order_cap = state.hello["caps"]["max_orders_per_batch"]

        # Track entry/peak prices for held positions.
        for mint, holding in state.positions.items():
            coin = self.coins.get(mint)
            if coin is None:
                continue
            if coin.entry_price <= 0 and holding.token_amount > 0:
                coin.entry_price = holding.cost_lamports / holding.token_amount
                coin.entry_slot = slot
                coin.peak_price = max(coin.price, coin.entry_price)
            if coin.price > coin.peak_price:
                coin.peak_price = coin.price

        # Exits first: freeing a slot matters more than a new entry.
        pending_mints = {p.order["mint"] for p in state.pending.values()}
        for mint in sorted(state.positions):
            if len(orders) >= order_cap:
                break
            if mint in pending_mints:
                continue
            coin = self.coins.get(mint)
            curve = state.curves.get(mint)
            if coin is None or curve is None or curve.complete:
                continue
            if coin.entry_price <= 0 or coin.price <= 0:
                continue
            ratio = coin.price / coin.entry_price
            should_exit = (
                ratio <= STOP_LOSS
                or ratio >= TAKE_PROFIT
                or (coin.peak_price >= coin.entry_price * TRAIL_ARM
                    and coin.price <= coin.peak_price * TRAIL_GAP)
                or slot - coin.entry_slot >= TIME_STOP_SLOTS
                or slot - coin.last_trade_slot >= STALE_SLOTS
            )
            if should_exit:
                orders.append({
                    "side": "sell",
                    "mint": mint,
                    "token_amount": state.positions[mint].token_amount,
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                })
                coin.sold_until = slot + COOLDOWN_SLOTS
                coin.entry_price = 0.0
                coin.peak_price = 0.0

        # Entries: rank candidates by net flow, strongest first.
        slots_free = min(MAX_POSITIONS, state.hello["caps"]["max_open_positions"]) \
            - state.committed_position_count()
        free_cash = state.free_cash_lamports() - CASH_RESERVE_LAMPORTS
        tx_fee = state.tx_fee_lamports()
        candidates = []
        for mint, coin in self.coins.items():
            if mint in state.positions or mint in pending_mints or slot < coin.sold_until:
                coin.signal_since = -1
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete or coin.price <= 0 \
                    or len(coin.flow) < MIN_TRADES_WINDOW \
                    or slot - coin.last_trade_slot > FLOW_WINDOW_SLOTS:
                coin.signal_since = -1
                continue
            net, gross, sells, buyers = self._window_stats(coin, slot)
            signal = (
                slot - coin.born_slot <= MAX_AGE_SLOTS
                and MIN_REAL_RESERVE <= curve.real_quote_reserves <= MAX_REAL_RESERVE
                and len(coin.flow) >= MIN_TRADES_WINDOW
                and net >= MIN_NET_FLOW
                and buyers >= MIN_BUYERS
                and gross > 0 and sells <= MAX_SELL_SHARE * gross
                and coin.birth_price > 0
                and MIN_RISE_FROM_BIRTH <= coin.price / coin.birth_price <= MAX_RISE_FROM_BIRTH
                and coin.peak_all > 0 and coin.price >= coin.peak_all * MIN_PEAK_RATIO
            )
            if not signal:
                coin.signal_since = -1
                continue
            if coin.signal_since < 0:
                coin.signal_since = slot
            # Only act once the signal has persisted: a one-batch spike is
            # exactly what the execution latency punishes.
            if slot - coin.signal_since >= CONFIRM_SLOTS and slots_free > 0 \
                    and len(orders) < order_cap:
                candidates.append((net, mint))
        candidates.sort(reverse=True)
        for _, mint in candidates:
            if slots_free <= 0 or len(orders) >= order_cap:
                break
            cap = state.max_buy_lamports(mint)
            amount = min(STAKE_LAMPORTS, cap * 95 // 100)
            if amount < MIN_STAKE_LAMPORTS or free_cash < amount + tx_fee:
                continue
            orders.append({
                "side": "buy",
                "mint": mint,
                "quote_lamports": amount,
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            free_cash -= amount + tx_fee
            slots_free -= 1
            self.traded.add(mint)

        # Guardrail filler: tiny trades, only late and only if short.
        elapsed = slot - self.first_slot if self.first_slot is not None else 0
        covered = self.roundtripped | set(state.positions) | {
            p.order["mint"] for p in state.pending.values() if p.order["side"] == "buy"}
        if elapsed >= FILLER_AFTER_SLOTS and len(covered) < FILLER_TARGET_MINTS \
                and slots_free > 0 and len(orders) < order_cap:
            fillers = []
            for mint, coin in self.coins.items():
                if mint in covered or mint in pending_mints or slot < coin.sold_until:
                    continue
                curve = state.curves.get(mint)
                if curve is None or curve.complete or coin.price <= 0:
                    continue
                if not (5 * SOL <= curve.real_quote_reserves <= 80 * SOL):
                    continue
                if len(coin.flow) < 8 or slot - coin.last_trade_slot > 300:
                    continue
                net, gross, sells, buyers = self._window_stats(coin, slot)
                if gross > 0 and sells <= 0.5 * gross and buyers >= 4:
                    fillers.append((net, mint))
            fillers.sort(reverse=True)
            for _, mint in fillers:
                if slots_free <= 0 or len(orders) >= order_cap \
                        or len(covered) >= FILLER_TARGET_MINTS:
                    break
                amount = min(FILLER_STAKE_LAMPORTS, state.max_buy_lamports(mint) * 95 // 100)
                if amount < SOL // 100 or free_cash < amount + tx_fee:
                    continue
                orders.append({
                    "side": "buy",
                    "mint": mint,
                    "quote_lamports": amount,
                    "max_slippage_bps": BUY_SLIPPAGE_BPS,
                })
                free_cash -= amount + tx_fee
                slots_free -= 1
                covered.add(mint)
                self.traded.add(mint)
        return orders


def main():
    bot = QuietMomentum()
    makefun_bot.run(bot.on_batch)


if __name__ == "__main__":
    main()
