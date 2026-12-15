#!/usr/bin/env python3
"""Pump.fun 6H paper sprint bot (agent-fun/replay/v2).

Protocol (line-delimited JSON on stdin/stdout):
  in : {"type": "hello", ...}                      -> {"type": "ready", "orders": []}
  in : {"type": "batch", "slot": N, "events": [...], ...portfolio...}
  out: {"type": "orders", "slot": N, "orders": [{"mint": ..., "side": "buy",
        "lamports": int}, {"mint": ..., "side": "sell", "fraction": 1.0}]}

The parser is deliberately tolerant of field-name variants in events and
portfolio snapshots, because the replay feed mirrors raw pump.fun logs
(TradeEvent / CreateEvent / CompleteEvent) whose naming varies by exporter.

Strategy summary
----------------
Bonding-curve coins mostly die; the only repeatable edge in a 6h window is
short-horizon flow: many distinct buyers, buy volume dominating sell volume,
and price rising without having already multiplied.  So this bot:

* tracks per-mint flow (buy/sell SOL, distinct buyers, trade count, price
  path from virtual reserves or trade prints, real SOL reserve);
* enters only coins with broad, accelerating buy flow and enough real
  reserve that the 1%-of-reserve order cap still allows a >=0.01 SOL ticket;
* sizes 0.12-0.45 SOL by signal strength, at most 5 open positions and at
  most ~1.6 SOL total exposure out of the 10 SOL paper bankroll;
* exits on take-profit, stop-loss, a trailing stop once in profit, flow
  reversal, or a time stop -- always selling the whole position so every
  entry becomes a completed round trip;
* guarantees the guardrail (>=20 distinct coins round-tripped at >=0.01 SOL)
  by progressively loosening entry thresholds as the window ages, and
  liquidates everything near the end of the 6h window.

Deterministic, stdlib only, no network, no randomness, no wall clock:
decisions depend only on slot numbers and event contents, so two runs over
the same replay produce byte-identical order logs.
"""

import json
import sys

LAMPORTS = 1_000_000_000
MIN_TICKET = 11_000_000            # 0.011 SOL: safely above the 0.01 round-trip bar
BASE_TICKET = 220_000_000          # 0.22 SOL base position
MAX_TICKET = 450_000_000           # 0.45 SOL strongest signal
MAX_POSITIONS = 5                  # harness cap
MAX_EXPOSURE = 1_600_000_000       # 1.6 SOL total at risk (16% of bankroll)
RESERVE_CAP_BPS = 90               # stay under the 100 bps-of-real-reserve cap
TAKE_PROFIT = 1.38                 # +38% vs entry price
STOP_LOSS = 0.80                   # -20% vs entry price
TRAIL_ARM = 1.18                   # trailing stop arms at +18%
TRAIL_GIVEBACK = 0.88              # exit if price falls 12% from peak
MAX_HOLD_SLOTS = 2400              # ~16 min at 400ms/slot
WINDOW_SLOTS = 54_000              # 6h at 400ms/slot
LIQUIDATE_AT = 50_500              # flatten before the window closes
COOLDOWN_SLOTS = 600               # no re-entry into a mint just exited
TARGET_MINTS = 24                  # guardrail is 20; aim a little past it


def _num(value, default=0.0):
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _first(d, names, default=None):
    for name in names:
        if isinstance(d, dict) and d.get(name) is not None:
            return d[name]
    return default


class Coin:
    __slots__ = ("mint", "first_slot", "last_slot", "price", "first_price",
                 "peak_price", "buy_sol", "sell_sol", "trades", "buyers",
                 "sellers", "real_reserve", "recent", "completed", "creator",
                 "creator_sold", "biggest_buy", "last_price_slot")

    def __init__(self, mint, slot):
        self.mint = mint
        self.first_slot = slot
        self.last_slot = slot
        self.price = 0.0
        self.first_price = 0.0
        self.peak_price = 0.0
        self.buy_sol = 0.0
        self.sell_sol = 0.0
        self.trades = 0
        self.buyers = set()
        self.sellers = set()
        self.real_reserve = 0.0
        self.recent = []           # (slot, signed_sol, price)
        self.completed = False
        self.creator = None
        self.creator_sold = False
        self.biggest_buy = 0.0
        self.last_price_slot = slot


class Bot:
    def __init__(self):
        self.coins = {}
        self.positions = {}        # mint -> {entry_price, peak, slot, lamports}
        self.pending = {}          # mint -> slot order sent (latency guard)
        self.exited_at = {}        # mint -> slot of last exit
        self.round_tripped = set()
        self.cash = 10 * LAMPORTS
        self.start_slot = None
        self.slot = 0
        self.end_slot = None

    # -- feed ingestion ----------------------------------------------------
    def _coin(self, mint, slot):
        coin = self.coins.get(mint)
        if coin is None:
            coin = Coin(mint, slot)
            self.coins[mint] = coin
        return coin

    def ingest(self, event, batch_slot):
        if not isinstance(event, dict):
            return
        mint = _first(event, ("mint", "mint_address", "token", "token_mint",
                              "coin", "address"))
        if not mint:
            return
        slot = int(_num(_first(event, ("slot", "block_slot"), batch_slot),
                        batch_slot))
        kind = str(_first(event, ("type", "kind", "event", "name"), "")).lower()
        coin = self._coin(str(mint), slot)
        coin.last_slot = max(coin.last_slot, slot)

        if "complete" in kind or event.get("complete") is True:
            coin.completed = True
            return
        if "create" in kind:
            coin.creator = _first(event, ("creator", "user", "trader"))
            coin.first_slot = min(coin.first_slot, slot)

        # Price from virtual reserves when present (SOL per token, scaled).
        v_sol = _num(_first(event, ("virtual_sol_reserves", "virtualSolReserves",
                                    "v_sol_reserves")))
        v_tok = _num(_first(event, ("virtual_token_reserves",
                                    "virtualTokenReserves", "v_token_reserves")))
        price = 0.0
        if v_sol > 0 and v_tok > 0:
            price = v_sol / v_tok
        else:
            price = _num(_first(event, ("price", "price_sol", "sol_per_token")))

        real = _num(_first(event, ("real_sol_reserves", "realSolReserves",
                                   "real_reserve", "sol_reserve")))
        if real > 0:
            # Reserves may arrive in lamports or SOL; normalise to lamports.
            coin.real_reserve = real if real > 1000 else real * LAMPORTS

        is_buy = _first(event, ("is_buy", "isBuy", "buy"))
        if is_buy is None:
            side = str(_first(event, ("side", "direction"), "")).lower()
            if side in ("buy", "sell"):
                is_buy = side == "buy"
            elif "buy" in kind:
                is_buy = True
            elif "sell" in kind:
                is_buy = False
        sol = _num(_first(event, ("sol_amount", "solAmount", "sol", "amount_sol",
                                  "lamports", "sol_lamports")))
        if sol > 1000:             # lamports -> SOL
            sol /= LAMPORTS
        tok = _num(_first(event, ("token_amount", "tokenAmount", "tokens",
                                  "amount")))
        if price <= 0 and sol > 0 and tok > 0:
            price = sol / tok
        if price > 0:
            coin.price = price
            coin.last_price_slot = slot
            if coin.first_price <= 0:
                coin.first_price = price
            coin.peak_price = max(coin.peak_price, price)

        if is_buy is None or sol <= 0:
            return
        user = _first(event, ("user", "trader", "buyer", "seller", "wallet"))
        coin.trades += 1
        if is_buy:
            coin.buy_sol += sol
            coin.biggest_buy = max(coin.biggest_buy, sol)
            if user:
                coin.buyers.add(str(user))
            coin.recent.append((slot, sol, price))
        else:
            coin.sell_sol += sol
            if user:
                coin.sellers.add(str(user))
                if coin.creator and str(user) == str(coin.creator):
                    coin.creator_sold = True
            coin.recent.append((slot, -sol, price))
        if len(coin.recent) > 240:
            coin.recent = coin.recent[-240:]

    def sync_portfolio(self, msg):
        cash = _first(msg, ("cash_lamports", "cash", "balance_lamports",
                            "sol_lamports", "available_lamports"))
        if cash is not None:
            value = _num(cash)
            self.cash = value if value > 1000 else value * LAMPORTS
        raw = _first(msg, ("positions", "holdings", "portfolio"))
        if isinstance(raw, dict):
            raw = [{"mint": k, **(v if isinstance(v, dict) else {})}
                   for k, v in raw.items()]
        if isinstance(raw, list):
            held = set()
            for item in raw:
                if not isinstance(item, dict):
                    continue
                mint = _first(item, ("mint", "token", "token_mint", "address"))
                if not mint:
                    continue
                mint = str(mint)
                held.add(mint)
                if mint not in self.positions:
                    coin = self.coins.get(mint)
                    self.positions[mint] = {
                        "entry_price": (coin.price if coin else 0.0),
                        "peak": (coin.price if coin else 0.0),
                        "slot": self.slot,
                        "lamports": int(_num(_first(
                            item, ("lamports", "cost_lamports", "sol_lamports"),
                            BASE_TICKET))),
                    }
            # A position the harness no longer reports was sold/settled.
            for mint in list(self.positions):
                if mint not in held and mint not in self.pending:
                    self.round_tripped.add(mint)
                    del self.positions[mint]

    # -- signal --------------------------------------------------------------
    def flow(self, coin, window_slots):
        """(buy_sol, sell_sol, trades) over the trailing window."""
        cutoff = self.slot - window_slots
        buy = sell = 0.0
        n = 0
        for slot, signed, _ in reversed(coin.recent):
            if slot < cutoff:
                break
            n += 1
            if signed > 0:
                buy += signed
            else:
                sell -= signed
        return buy, sell, n

    def score(self, coin, urgency):
        """Signal strength 0..~2, or None if the coin is not enterable.

        urgency 0..1 rises as the window ages with the 20-coin guardrail
        still unmet; it loosens breadth/flow thresholds, never risk caps.
        """
        if coin.completed or coin.creator_sold or coin.price <= 0:
            return None
        if coin.mint in self.positions or coin.mint in self.pending:
            return None
        if self.slot - self.exited_at.get(coin.mint, -10 ** 9) < COOLDOWN_SLOTS:
            return None
        age = self.slot - coin.first_slot
        if age < 3:                       # let a few prints land first
            return None
        # Reserve cap: ticket must fit under 1% of real reserve.
        if coin.real_reserve > 0:
            cap = coin.real_reserve * RESERVE_CAP_BPS / 10_000
            if cap < MIN_TICKET:
                return None
        else:
            cap = BASE_TICKET             # unknown reserve: base ticket only

        buy_recent, sell_recent, n_recent = self.flow(coin, 450)   # ~3 min
        min_buyers = 6 if urgency < 0.5 else 4
        min_trades = 8 if urgency < 0.5 else 5
        if len(coin.buyers) < min_buyers or coin.trades < min_trades:
            return None
        if n_recent < 3 or buy_recent <= 0:
            return None
        # Flow must dominate: recent buys at least ~2x recent sells.
        ratio_floor = 2.0 - 0.9 * urgency
        if buy_recent < ratio_floor * max(sell_recent, 0.01):
            return None
        if buy_recent < 0.35 - 0.2 * urgency:      # meaningful SOL inflow
            return None
        # One whale is not breadth.
        if coin.buy_sol > 0 and coin.biggest_buy > 0.55 * coin.buy_sol:
            return None
        # Do not chase a coin that already multiplied from first print,
        # unless urgency forces breadth for the guardrail.
        if coin.first_price > 0:
            run = coin.price / coin.first_price
            if run > 3.2 - 1.2 * urgency:
                return None
            if run < 0.75:                # still bleeding from launch
                return None
        # Price must be rising over the recent window, not just churned.
        prices = [p for s, _, p in coin.recent
                  if p > 0 and s >= self.slot - 450]
        if len(prices) >= 3 and prices[-1] < 0.97 * prices[0]:
            return None

        breadth = min(len(coin.buyers), 40) / 40.0
        imbalance = buy_recent / (buy_recent + sell_recent + 0.01)
        velocity = min(buy_recent / 2.0, 1.0)
        momentum = 0.0
        if len(prices) >= 3 and prices[0] > 0:
            momentum = max(0.0, min(prices[-1] / prices[0] - 1.0, 0.6)) / 0.6
        strength = (0.35 * breadth + 0.30 * imbalance
                    + 0.20 * velocity + 0.15 * momentum)
        return strength, cap

    # -- decisions -----------------------------------------------------------
    def decide(self):
        orders = []
        elapsed = 0 if self.start_slot is None else self.slot - self.start_slot
        liquidate = elapsed >= LIQUIDATE_AT or (
            self.end_slot is not None and self.slot >= self.end_slot - 600)

        # Exits first: frees slots and banks round trips.
        for mint in sorted(self.positions):
            pos = self.positions[mint]
            coin = self.coins.get(mint)
            if coin is None or coin.price <= 0 or pos["entry_price"] <= 0:
                if liquidate and mint not in self.pending:
                    orders.append({"mint": mint, "side": "sell",
                                   "fraction": 1.0})
                    self.pending[mint] = self.slot
                    self.round_tripped.add(mint)
                    del self.positions[mint]
                continue
            pos["peak"] = max(pos["peak"], coin.price)
            rel = coin.price / pos["entry_price"]
            held = self.slot - pos["slot"]
            buy_recent, sell_recent, _ = self.flow(coin, 300)
            reversal = sell_recent > 1.6 * max(buy_recent, 0.01) \
                and sell_recent > 0.15
            reason = (
                liquidate
                or coin.completed
                or rel >= TAKE_PROFIT
                or rel <= STOP_LOSS
                or (pos["peak"] >= TRAIL_ARM * pos["entry_price"]
                    and coin.price <= TRAIL_GIVEBACK * pos["peak"])
                or (reversal and rel < 1.05)
                or held >= MAX_HOLD_SLOTS
                or (held >= 900 and rel < 0.94)   # dead money: cut early
            )
            if reason and mint not in self.pending:
                orders.append({"mint": mint, "side": "sell", "fraction": 1.0})
                self.pending[mint] = self.slot
                self.exited_at[mint] = self.slot
                self.round_tripped.add(mint)
                # Credit proceeds back (net of ~1.25% fees) so the cash
                # guard does not drain away when the harness sends no
                # portfolio snapshot; a snapshot overwrites this anyway.
                self.cash += pos["lamports"] * rel * 0.987
                del self.positions[mint]

        if liquidate:
            return orders[:16]

        # Entries.
        done = len(self.round_tripped) + len(self.positions)
        progress = elapsed / WINDOW_SLOTS if WINDOW_SLOTS else 0.0
        # Urgency: behind pace for the 20-coin guardrail -> loosen.
        pace_needed = TARGET_MINTS * min(progress * 1.6, 1.0)
        urgency = 0.0
        if done < pace_needed:
            urgency = min(1.0, (pace_needed - done) / 8.0 + progress * 0.4)
        if elapsed > WINDOW_SLOTS * 0.55 and done < TARGET_MINTS:
            urgency = max(urgency, 0.8)

        # Prune long-stale, unheld coins so a 6h tape of dead launches
        # cannot grow memory or slow the per-batch candidate scan.
        if len(self.coins) > 4000:
            self.coins = {m: c for m, c in self.coins.items()
                          if m in self.positions
                          or self.slot - c.last_slot <= 3000}
        exposure = sum(p["lamports"] for p in self.positions.values())
        candidates = []
        for coin in self.coins.values():
            if self.slot - coin.last_slot > 900:   # stale tape
                continue
            scored = self.score(coin, urgency)
            if scored is not None:
                candidates.append((scored[0], coin.mint, scored[1]))
        candidates.sort(key=lambda item: (-item[0], item[1]))

        for strength, mint, cap in candidates:
            if len(self.positions) >= MAX_POSITIONS:
                break
            if len(orders) >= 16:
                break
            ticket = BASE_TICKET * (0.55 + strength)
            ticket = int(max(MIN_TICKET, min(ticket, MAX_TICKET, cap)))
            if exposure + ticket > MAX_EXPOSURE:
                ticket = int(MAX_EXPOSURE - exposure)
            if ticket < MIN_TICKET or ticket > self.cash * 0.5:
                continue
            coin = self.coins[mint]
            orders.append({"mint": mint, "side": "buy", "lamports": ticket})
            self.positions[mint] = {"entry_price": coin.price,
                                    "peak": coin.price,
                                    "slot": self.slot,
                                    "lamports": ticket}
            self.pending[mint] = self.slot
            exposure += ticket
            self.cash -= ticket
        return orders[:16]

    # -- protocol --------------------------------------------------------------
    def handle(self, msg):
        if not isinstance(msg, dict):
            return {"type": "orders", "orders": []}
        kind = str(msg.get("type", "")).lower()
        slot = _first(msg, ("slot", "current_slot", "block_slot"))
        if slot is not None:
            self.slot = int(_num(slot, self.slot))
            if self.start_slot is None:
                self.start_slot = self.slot
        end = _first(msg, ("end_slot", "final_slot", "window_end_slot"))
        if end is not None:
            self.end_slot = int(_num(end))
        # Pending orders clear after the 2-slot latency plus margin.
        self.pending = {m: s for m, s in self.pending.items()
                        if self.slot - s < 6}
        if kind == "hello":
            self.sync_portfolio(msg)
            return {"type": "ready", "orders": []}
        events = _first(msg, ("events", "trades", "batch_events"), [])
        if isinstance(events, list):
            for event in events:
                self.ingest(event, self.slot)
        self.sync_portfolio(msg)
        orders = self.decide() if kind in ("batch", "tick", "step", "") else []
        return {"type": "orders", "slot": self.slot, "orders": orders}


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
        try:
            reply = bot.handle(msg)
        except Exception:            # never crash the replay: pass the batch
            reply = {"type": "orders", "slot": bot.slot, "orders": []}
        out.write(json.dumps(reply, separators=(",", ":")) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
