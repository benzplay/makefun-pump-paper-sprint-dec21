#!/usr/bin/env python3
"""Deterministic pump.fun paper-trading bot (make.fun replay v2).

Protocol: newline-delimited JSON on stdin (hello, batch..., done);
one reply per batch on stdout, echoing its seq.

Strategy, in plain terms:
- Watch every fresh mint's trade flow. Price is virtual quote reserves
  divided by virtual token reserves from each TradeEvent.
- Enter only broad momentum: several distinct buyers, buy volume well
  above sell volume, price already rising from first sight, and real
  quote reserves deep enough that a small order is a minor share.
- Size each buy as a small fixed slice of starting capital, never
  chasing a mint twice, with a hard cap on open positions.
- Exit on take-profit, stop-loss, a trailing stop once in profit, or
  a timeout, whichever comes first. Everything is deterministic: the
  same event stream always produces the same orders.
Paper money only; no real funds are traded.
"""
import json
import sys

LAMPORTS_PER_SOL = 1_000_000_000
BUY_SLICE_BPS = 250            # 2.5% of starting capital per entry, small on purpose
MAX_POSITIONS = 6
MIN_DISTINCT_BUYERS = 6
MIN_BUY_TO_SELL = 2.5          # buy SOL volume vs sell SOL volume
MIN_PRICE_RISE = 1.25          # price vs first-seen price
MAX_PRICE_RISE = 4.0           # do not chase a vertical candle
MIN_REAL_QUOTE_SOL = 3.0       # real reserves must show real demand
MAX_MINT_AGE_SLOTS = 6000      # only enter reasonably fresh mints
TAKE_PROFIT = 1.6              # +60% from entry price
STOP_LOSS = 0.72               # -28% from entry price
TRAIL_ARM = 1.25               # trailing stop arms at +25%
TRAIL_GIVEBACK = 0.82         # exit if price falls 18% from its peak
TIMEOUT_SLOTS = 4500           # about 30 minutes of slots
SLIPPAGE_BPS = 1500


def as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class Mint:
    __slots__ = ("first_slot", "first_price", "price", "buyers",
                 "buy_sol", "sell_sol", "real_quote", "trades")

    def __init__(self, slot, price, real_quote):
        self.first_slot = slot
        self.first_price = price
        self.price = price
        self.buyers = set()
        self.buy_sol = 0
        self.sell_sol = 0
        self.real_quote = real_quote
        self.trades = 0


class Bot:
    def __init__(self):
        self.capital = 0
        self.max_orders = 10
        self.mints = {}
        self.entered = set()
        self.positions = {}   # mint -> dict(entry_price, peak, slot, tokens)
        self.counter = 0

    def client_id(self, side):
        self.counter += 1
        return "%s-%d" % (side, self.counter)

    def on_hello(self, msg):
        capital = msg.get("capital") or {}
        self.capital = as_int(capital.get("lamports"))
        caps = msg.get("caps") or {}
        self.max_orders = max(1, as_int(caps.get("max_orders_per_batch"), 10))

    def observe(self, event, slot):
        mint = event.get("mint")
        if not mint:
            return
        vq = as_int(event.get("virtual_quote_reserves"))
        vt = as_int(event.get("virtual_token_reserves"))
        if vq <= 0 or vt <= 0:
            return
        price = vq / vt
        real_quote = as_int(event.get("real_quote_reserves"))
        state = self.mints.get(mint)
        if state is None:
            state = Mint(slot, price, real_quote)
            self.mints[mint] = state
        state.price = price
        state.real_quote = real_quote
        state.trades += 1
        sol = as_int(event.get("sol_amount"))
        if event.get("is_buy"):
            state.buy_sol += sol
            user = event.get("user")
            if user:
                state.buyers.add(user)
        else:
            state.sell_sol += sol

    def sync_positions(self, account, slot):
        seen = {}
        for pos in (account or {}).get("positions") or []:
            mint = pos.get("mint")
            tokens = as_int(pos.get("token_amount"))
            if mint and tokens > 0:
                seen[mint] = tokens
        for mint in list(self.positions):
            if mint not in seen:
                del self.positions[mint]
            else:
                self.positions[mint]["tokens"] = seen[mint]
        for mint, tokens in seen.items():
            if mint not in self.positions:
                state = self.mints.get(mint)
                price = state.price if state else 0.0
                self.positions[mint] = {"entry_price": price, "peak": price,
                                        "slot": slot, "tokens": tokens}

    def exit_orders(self, slot):
        orders = []
        for mint, pos in list(self.positions.items()):
            state = self.mints.get(mint)
            if state is None or pos["entry_price"] <= 0:
                continue
            price = state.price
            pos["peak"] = max(pos["peak"], price)
            ratio = price / pos["entry_price"]
            reason = None
            if ratio >= TAKE_PROFIT:
                reason = "take_profit"
            elif ratio <= STOP_LOSS:
                reason = "stop_loss"
            elif (pos["peak"] / pos["entry_price"] >= TRAIL_ARM
                  and price <= pos["peak"] * TRAIL_GIVEBACK):
                reason = "trailing_stop"
            elif slot - pos["slot"] >= TIMEOUT_SLOTS:
                reason = "timeout"
            if reason and pos["tokens"] > 0:
                orders.append({
                    "side": "sell",
                    "client_id": self.client_id("sell"),
                    "mint": mint,
                    "token_amount": str(pos["tokens"]),
                    "max_slippage_bps": SLIPPAGE_BPS,
                })
                del self.positions[mint]
        return orders

    def entry_orders(self, slot, cash, room):
        if room <= 0 or self.capital <= 0:
            return []
        size = self.capital * BUY_SLICE_BPS // 10000
        size = min(size, cash // 2) if cash > 0 else 0
        if size <= 0:
            return []
        candidates = []
        for mint, state in self.mints.items():
            if mint in self.entered or mint in self.positions:
                continue
            if slot - state.first_slot > MAX_MINT_AGE_SLOTS:
                continue
            if len(state.buyers) < MIN_DISTINCT_BUYERS:
                continue
            if state.buy_sol < MIN_BUY_TO_SELL * max(1, state.sell_sol):
                continue
            if state.real_quote < MIN_REAL_QUOTE_SOL * LAMPORTS_PER_SOL:
                continue
            if state.first_price <= 0:
                continue
            rise = state.price / state.first_price
            if rise < MIN_PRICE_RISE or rise > MAX_PRICE_RISE:
                continue
            score = state.buy_sol / max(1, state.sell_sol) * len(state.buyers)
            candidates.append((score, mint, state))
        candidates.sort(key=lambda item: (-item[0], item[1]))
        orders = []
        open_slots = MAX_POSITIONS - len(self.positions)
        for _score, mint, state in candidates[:max(0, min(room, open_slots))]:
            orders.append({
                "side": "buy",
                "client_id": self.client_id("buy"),
                "mint": mint,
                "quote_lamports": str(size),
                "max_slippage_bps": SLIPPAGE_BPS,
            })
            self.entered.add(mint)
            self.positions[mint] = {"entry_price": state.price,
                                    "peak": state.price,
                                    "slot": slot, "tokens": 0}
        return orders

    def on_batch(self, msg):
        slot = as_int(msg.get("slot"))
        for event in msg.get("events") or []:
            if event.get("event") == "TradeEvent":
                self.observe(event, as_int(event.get("slot"), slot))
        account = msg.get("account") or {}
        self.sync_positions(account, slot)
        orders = self.exit_orders(slot)
        room = self.max_orders - len(orders)
        cash = as_int(account.get("cash_lamports"))
        orders.extend(self.entry_orders(slot, cash, room))
        return {"type": "reply", "seq": msg.get("seq"), "orders": orders[:self.max_orders]}


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot.on_hello(msg)
        elif kind == "batch":
            reply = bot.on_batch(msg)
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
