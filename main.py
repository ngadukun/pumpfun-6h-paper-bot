#!/usr/bin/env python3
"""Selective breakout rider for the pump.fun 6H paper-trading replay.

Protocol: agent-fun/replay/v2 over stdio. The harness sends one JSON object
per line (hello, then batch messages with a seq, then done). The bot answers
every batch with exactly one reply line echoing the batch seq and carrying
its orders for that batch.

Strategy, in prose: only buy a coin that is showing real early momentum --
its price has climbed strongly over its last few trades, the buying is
spread across many distinct wallets with no single wallet dominating, real
SOL reserves are rising and above a floor, and the coin is still close to
its first sighting. Size is small relative to the coin's real reserves.
Exits are mechanical: take-profit, stop-loss, a trailing giveback exit, a
time exit, and an immediate exit when the bonding curve completes. While a
buy or sell for a coin is still in flight (a fill has not come back) no
second order for that coin is sent. A drawdown halt stops new buys after a
deep equity drawdown, and a coin that was just exited cannot be re-entered
until a cooldown has passed.

Everything here is deterministic: no randomness, no wall clock, no network,
stdlib only. Decisions use only events already seen -- no look-ahead.
"""

import json
import sys

LAMPORTS_PER_SOL = 1_000_000_000

# --- Tunable thresholds (v13: best of 13 variants on the dev window) -----
BUY_SIZE_LAMPORTS = 50_000_000        # 0.05 SOL per entry
MIN_BUY_LAMPORTS = 10_000_000         # 0.01 SOL: guardrail round-trip floor
MAX_ORDER_BPS_OF_RESERVE = 80         # 0.8% of real SOL reserves (cap is 1%)
MIN_TRADES = 8                        # trades seen before a coin may be bought
WINDOW_TRADES = 10                    # recent-trade window for the entry test
MIN_WINDOW_GAIN = 1.15                # price now vs price WINDOW_TRADES ago
MIN_BUY_SHARE = 0.75                  # buy share of window SOL volume
MIN_DISTINCT_BUYERS = 8               # distinct buyers in the window
MAX_TOP_BUYER_SHARE = 0.35            # largest single buyer share of buys
MIN_REAL_SOL = 2_000_000_000          # 2 SOL of real reserves, minimum
MIN_RESERVE_GROWTH = 1.15             # real reserves now vs at first sight
MAX_PRICE_FROM_FIRST = 1.8            # price now vs price at first sight
MAX_AGE_SLOTS = 20000                 # coin must still be young to enter
TAKE_PROFIT = 1.20                    # sell at +20%
STOP_LOSS = 0.90                      # sell at -10%
TRAIL_TRIGGER = 1.10                  # trailing exit arms once peak hits +10%
TRAIL_GIVEBACK = 0.93                 # ... then sell if price falls to 93% of peak
MAX_HOLD_SLOTS = 8000                 # time exit
REENTRY_COOLDOWN_SLOTS = 3000         # no rebuy of an exited coin this soon
DRAWDOWN_HALT = 0.80                  # stop new buys below 80% of peak equity
MAX_SLIPPAGE_BPS = 500                # 5% max slippage on every order


class Coin:
    """Per-mint rolling state, built only from events already seen."""

    __slots__ = (
        "first_slot", "first_price", "first_real_sol", "last_slot",
        "last_price", "last_real_sol", "trades", "completed",
        "buy_vol", "sell_vol", "buyers",
    )

    def __init__(self, slot, price, real_sol):
        self.first_slot = slot
        self.first_price = price
        self.first_real_sol = real_sol
        self.last_slot = slot
        self.last_price = price
        self.last_real_sol = real_sol
        # Recent trades, oldest first, capped at WINDOW_TRADES entries:
        # each is (price, is_buy, sol_lamports, user).
        self.trades = []
        self.completed = False
        # Window aggregates, recomputed from self.trades when needed.
        self.buy_vol = 0
        self.sell_vol = 0
        self.buyers = {}  # user -> buy lamports inside the window

    def add_trade(self, slot, price, is_buy, sol, user, real_sol):
        self.last_slot = slot
        self.last_price = price
        self.last_real_sol = real_sol
        self.trades.append((price, is_buy, sol, user))
        if len(self.trades) > WINDOW_TRADES:
            old_price, old_buy, old_sol, old_user = self.trades.pop(0)
            if old_buy:
                self.buy_vol -= old_sol
                left = self.buyers.get(old_user, 0) - old_sol
                if left > 0:
                    self.buyers[old_user] = left
                else:
                    self.buyers.pop(old_user, None)
            else:
                self.sell_vol -= old_sol
        if is_buy:
            self.buy_vol += sol
            self.buyers[user] = self.buyers.get(user, 0) + sol
        else:
            self.sell_vol += sol

    def entry_signal(self, slot):
        """True when the coin passes every entry filter right now."""
        if self.completed:
            return False
        if len(self.trades) < MIN_TRADES:
            return False
        if slot - self.first_slot > MAX_AGE_SLOTS:
            return False
        if self.first_price <= 0.0 or self.last_price <= 0.0:
            return False
        if self.last_price < self.first_price * 1.0:
            return False
        if self.last_price > self.first_price * MAX_PRICE_FROM_FIRST:
            return False
        first_window_price = self.trades[0][0]
        if first_window_price <= 0.0:
            return False
        if self.last_price < first_window_price * MIN_WINDOW_GAIN:
            return False
        total_vol = self.buy_vol + self.sell_vol
        if total_vol <= 0:
            return False
        if self.buy_vol < total_vol * MIN_BUY_SHARE:
            return False
        if len(self.buyers) < MIN_DISTINCT_BUYERS:
            return False
        if self.buy_vol <= 0:
            return False
        top_buyer = 0
        for amount in self.buyers.values():
            if amount > top_buyer:
                top_buyer = amount
        if top_buyer > self.buy_vol * MAX_TOP_BUYER_SHARE:
            return False
        if self.last_real_sol < MIN_REAL_SOL:
            return False
        if self.first_real_sol > 0 and self.last_real_sol < self.first_real_sol * MIN_RESERVE_GROWTH:
            return False
        return True


class Position:
    """Bookkeeping for one open position, from our own fills and marks."""

    __slots__ = ("entry_price", "peak_price", "entry_slot")

    def __init__(self, entry_price, slot):
        self.entry_price = entry_price
        self.peak_price = entry_price
        self.entry_slot = slot


def price_of(virtual_sol, virtual_token):
    """Price in lamports per token unit from bonding-curve reserves."""
    if virtual_token <= 0:
        return 0.0
    return virtual_sol / virtual_token


def main():
    coins = {}          # mint -> Coin
    positions = {}      # mint -> Position (mirrors the account's positions)
    pending = {}        # client_id -> (mint, side)
    pending_by_mint = {}  # mint -> set of sides in flight
    cooldown_until = {}   # mint -> slot before which no rebuy
    cash = 0
    max_open = 5
    max_order_bps = 100
    max_orders = 16
    peak_equity = 0.0
    halted = False
    order_counter = 0
    batch_count = 0

    out = sys.stdout
    read_line = sys.stdin.readline

    while True:
        line = read_line()
        if not line:
            break
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        mtype = msg.get("type")

        if mtype == "hello":
            caps = msg.get("caps", {}) or {}
            try:
                max_open = int(caps.get("max_open_positions", max_open))
            except Exception:
                pass
            try:
                max_order_bps = int(caps.get("max_order_bps_of_real_reserve", max_order_bps))
            except Exception:
                pass
            try:
                max_orders = int(caps.get("max_orders_per_batch", max_orders))
            except Exception:
                pass
            try:
                cash = int(msg.get("capital", {}).get("lamports", "0"))
            except Exception:
                cash = 0
            peak_equity = float(cash)
            continue

        if mtype == "done":
            break

        if mtype != "batch":
            continue

        seq = msg.get("seq", 0)
        slot = msg.get("slot", 0)
        batch_count += 1
        orders = []

        try:
            # -- 1. Apply fills: clear pending orders, learn what filled. --
            for fill in msg.get("fills", []) or []:
                cid = fill.get("client_id")
                if cid in pending:
                    mint, side = pending.pop(cid)
                    sides = pending_by_mint.get(mint)
                    if sides is not None:
                        sides.discard(side)
                        if not sides:
                            pending_by_mint.pop(mint, None)

            # -- 2. Reconcile the account: cash and open positions. -------
            account = msg.get("account", {}) or {}
            try:
                cash = int(account.get("cash_lamports", cash))
            except Exception:
                pass
            live_mints = set()
            for pos in account.get("positions", []) or []:
                mint = pos.get("mint")
                if not mint:
                    continue
                live_mints.add(mint)
                try:
                    tokens = int(pos.get("token_amount", "0"))
                    cost = int(pos.get("cost_lamports", "0"))
                except Exception:
                    continue
                if tokens <= 0:
                    continue
                entry_price = cost / tokens if tokens else 0.0
                held = positions.get(mint)
                if held is None:
                    positions[mint] = Position(entry_price, slot)
                elif entry_price > 0.0:
                    # Keep the earliest entry price; refresh only if the
                    # position was rebuilt from zero (should not happen
                    # while the mint stays live).
                    pass
            for mint in list(positions.keys()):
                if mint not in live_mints:
                    positions.pop(mint, None)
                    cooldown_until[mint] = slot + REENTRY_COOLDOWN_SLOTS

            # -- 3. Fold the batch's events into per-coin state. ----------
            for ev in msg.get("events", []) or []:
                kind = ev.get("event")
                mint = ev.get("mint")
                if not mint:
                    continue
                try:
                    ev_slot = int(ev.get("slot", slot))
                except Exception:
                    ev_slot = slot
                if kind == "CreateEvent":
                    try:
                        vsol = int(ev.get("virtual_sol_reserves", "0"))
                        vtok = int(ev.get("virtual_token_reserves", "0"))
                    except Exception:
                        vsol, vtok = 0, 0
                    price = price_of(vsol, vtok)
                    if mint not in coins:
                        coins[mint] = Coin(ev_slot, price, 0)
                    else:
                        coin = coins[mint]
                        coin.first_slot = ev_slot
                        coin.first_price = price
                elif kind == "TradeEvent":
                    try:
                        sol = int(ev.get("sol_amount", "0"))
                        vsol = int(ev.get("virtual_sol_reserves", "0"))
                        vtok = int(ev.get("virtual_token_reserves", "0"))
                        rsol = int(ev.get("real_sol_reserves", "0"))
                    except Exception:
                        continue
                    price = price_of(vsol, vtok)
                    coin = coins.get(mint)
                    if coin is None:
                        coin = Coin(ev_slot, price, rsol)
                        coins[mint] = coin
                    coin.add_trade(ev_slot, price, bool(ev.get("is_buy")),
                                   sol, ev.get("user", ""), rsol)
                    # Keep the trailing-exit peak fresh from trades too,
                    # in case the batch's marks do not cover this mint.
                    held = positions.get(mint)
                    if held is not None and price > held.peak_price:
                        held.peak_price = price
                elif kind == "CompleteEvent":
                    coin = coins.get(mint)
                    if coin is None:
                        coin = Coin(ev_slot, 0.0, 0)
                        coins[mint] = coin
                    coin.completed = True

            # -- 4. Marks give the current price/reserves per mint. -------
            for mark in msg.get("marks", []) or []:
                mint = mark.get("mint")
                if not mint:
                    continue
                coin = coins.get(mint)
                if coin is None:
                    continue
                try:
                    vsol = int(mark.get("virtual_quote_reserves", "0"))
                    vtok = int(mark.get("virtual_token_reserves", "0"))
                    rsol = int(mark.get("real_quote_reserves", "0"))
                except Exception:
                    continue
                price = price_of(vsol, vtok)
                if price > 0.0:
                    coin.last_price = price
                if rsol > 0:
                    coin.last_real_sol = rsol
                held = positions.get(mint)
                if held is not None and price > 0.0 and price > held.peak_price:
                    held.peak_price = price

            # -- 5. Equity, peak, drawdown halt. --------------------------
            equity = float(cash)
            for mint, held in positions.items():
                coin = coins.get(mint)
                price = coin.last_price if coin is not None else 0.0
                if price <= 0.0:
                    price = held.entry_price
                tokens = 0
                for pos in account.get("positions", []) or []:
                    if pos.get("mint") == mint:
                        try:
                            tokens = int(pos.get("token_amount", "0"))
                        except Exception:
                            tokens = 0
                        break
                equity += tokens * price
            if equity > peak_equity:
                peak_equity = equity
            halted = peak_equity > 0.0 and equity < peak_equity * DRAWDOWN_HALT

            # -- 6. Exits first: sells for every position that must go. ---
            sells = []
            for mint in sorted(positions.keys()):
                held = positions[mint]
                coin = coins.get(mint)
                price = coin.last_price if coin is not None else 0.0
                if price <= 0.0:
                    price = held.entry_price
                tokens = 0
                for pos in account.get("positions", []) or []:
                    if pos.get("mint") == mint:
                        try:
                            tokens = int(pos.get("token_amount", "0"))
                        except Exception:
                            tokens = 0
                        break
                if tokens <= 0:
                    continue
                sides = pending_by_mint.get(mint)
                if sides and "sell" in sides:
                    continue
                reason = None
                if coin is not None and coin.completed:
                    reason = "complete"
                elif price <= held.entry_price * STOP_LOSS:
                    reason = "stop"
                elif price >= held.entry_price * TAKE_PROFIT:
                    reason = "take_profit"
                elif (held.peak_price >= held.entry_price * TRAIL_TRIGGER
                        and price <= held.peak_price * TRAIL_GIVEBACK):
                    reason = "trailing"
                elif slot - held.entry_slot > MAX_HOLD_SLOTS:
                    reason = "time"
                if reason is not None:
                    order_counter += 1
                    cid = "s%d-%d" % (seq, order_counter)
                    sells.append({
                        "side": "sell",
                        "client_id": cid,
                        "mint": mint,
                        "token_amount": str(tokens),
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    })
                    pending[cid] = (mint, "sell")
                    pending_by_mint.setdefault(mint, set()).add("sell")
            orders.extend(sells)

            # -- 7. Entries: selective breakout buys, within the caps. ----
            open_count = len(positions)
            pending_buys = 0
            for sides in pending_by_mint.values():
                if "buy" in sides:
                    pending_buys += 1
            if not halted and open_count + pending_buys < max_open:
                # Deterministic order: strongest window gain first.
                candidates = []
                for mint, coin in coins.items():
                    if mint in positions:
                        continue
                    sides = pending_by_mint.get(mint)
                    if sides and "buy" in sides:
                        continue
                    if cooldown_until.get(mint, 0) > slot:
                        continue
                    if coin.entry_signal(slot):
                        first_window_price = coin.trades[0][0]
                        gain = (coin.last_price / first_window_price
                                if first_window_price > 0 else 0.0)
                        candidates.append((-gain, mint))
                candidates.sort()
                for _neg_gain, mint in candidates:
                    if open_count + pending_buys >= max_open:
                        break
                    if len(orders) >= max_orders:
                        break
                    coin = coins[mint]
                    reserve_cap = (coin.last_real_sol * min(max_order_bps, MAX_ORDER_BPS_OF_RESERVE)) // 10000
                    quote = min(BUY_SIZE_LAMPORTS, reserve_cap)
                    if quote < MIN_BUY_LAMPORTS:
                        continue
                    if quote > cash - 200_000:
                        continue
                    order_counter += 1
                    cid = "b%d-%d" % (seq, order_counter)
                    orders.append({
                        "side": "buy",
                        "client_id": cid,
                        "mint": mint,
                        "quote_lamports": str(quote),
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    })
                    pending[cid] = (mint, "buy")
                    pending_by_mint.setdefault(mint, set()).add("buy")
                    pending_buys += 1
                    cash -= quote
        except Exception:
            # Never die mid-stream: answer the batch with whatever orders
            # were already decided (possibly none) and keep going.
            pass

        # -- 8. One reply per batch, echoing its seq. ---------------------
        reply = {"type": "reply", "seq": seq, "orders": orders[:max_orders]}
        try:
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        except Exception:
            break

        # -- 9. Occasional prune of long-dead coins, to bound memory. ----
        if batch_count % 1000 == 0 and len(coins) > 5000:
            stale = [m for m, c in coins.items()
                     if m not in positions and slot - c.last_slot > 50000]
            for m in stale:
                coins.pop(m, None)
                cooldown_until.pop(m, None)

    return 0


if __name__ == "__main__":
    sys.exit(main())
