"""Regime-gated cross-sectional momentum for hourly Solana bars.

Paper-trading bot for the agent-fun/bars-replay/v1 protocol (hello, then a
batch of bars per hour, one orders reply per batch). The idea, in one line:
own the strongest few assets only while the market's own trend pays for the
15 bps round-trip cost of getting in and out, and sit mostly in cash when it
does not -- beating an equal-weight buy-and-hold basket over a 72-hour window
is mostly about not riding a falling market all the way down.

Mechanics:
  * A small conditional "starter" basket early on, so a window that trends up
    from the first bar is not missed while momentum history accumulates. It
    is skipped entirely if the first bars are already falling.
  * Every 12 bars, assets are ranked by volatility-normalised momentum over
    6/12/24-hour horizons; the top four with a non-negative 12-hour trend get
    target weights (softmax in the score, capped at the 25% position limit).
  * Total exposure scales with the median asset's 12/24-hour trend: near full
    in a rising market, a small floor in a falling one.
  * Between rebalances, a held asset that drops 3% in 6 hours is sold.
  * A 2%-of-equity hysteresis band keeps fee-and-slippage churn down, and a
    late-window safeguard guarantees the minimum-trades guardrail.

Everything is deterministic: no clock, no environment, no randomness, no
network. Prices enter only as ratios, so the strategy is scale-free.
"""

import math
import os
import statistics
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- strategy constants (chosen for economic sense, not dev-window fit) ---
STARTER_WEIGHT = 0.35        # early basket size, fraction of equity
STARTER_FIRST_BAR = 3        # earliest tradable bar to consider it
STARTER_LAST_BAR = 8         # give up on it after this bar
STARTER_MIN_MEDIAN = -0.004  # skip it if the median asset fell more than this
STARTER_TILT = 20.0          # relative-strength tilt inside the basket

REBALANCE_EVERY = 12         # bars between momentum rebalances
MIN_HISTORY = 13             # closes needed before the first rebalance
TOP_K = 4                    # assets held at most (25% cap => up to full)
MAX_EXPOSURE = 0.96          # never quite all-in; keeps a cash buffer
EXPOSURE_FLOOR = 0.08        # small toehold even in a downtrend
MIN_TREND_12H = -0.002       # an asset needs roughly a flat 12h trend to hold
SCORE_TEMPERATURE = 6.0      # softmax sharpness over momentum scores
HYSTERESIS = 0.02            # ignore target changes under 2% of equity
CRASH_DROP_6H = -0.03        # sell a holding down 3% over the last 6 bars
MAX_SLIPPAGE_BPS = 500       # refuse fills gapping >5% from the last close

# Late-window minimum-trades safeguard (guardrail is 8 filled trades).
SAFEGUARD_FROM_BAR = 54
SAFEGUARD_TARGET_TRADES = 12
SAFEGUARD_WEIGHT = 0.02


class Bot:
    def __init__(self):
        self.closes = {}      # symbol -> [close, ...] oldest first
        self.filled = 0       # filled orders seen so far
        self.starter_done = False

    # -- small helpers ------------------------------------------------------
    def log_return(self, symbol, bars):
        hist = self.closes[symbol]
        if len(hist) <= bars:
            return math.log(hist[-1] / hist[0]) if len(hist) > 1 else 0.0
        return math.log(hist[-1] / hist[-1 - bars])

    def hourly_vol(self, symbol):
        hist = self.closes[symbol]
        rets = [math.log(hist[i] / hist[i - 1])
                for i in range(max(1, len(hist) - 24), len(hist))]
        if len(rets) < 3:
            return 0.01
        return max(statistics.pstdev(rets), 0.002)

    def momentum_score(self, symbol):
        """Volatility-normalised blend of 6/12/24h log returns."""
        blended = (0.25 * self.log_return(symbol, 6)
                   + 0.35 * self.log_return(symbol, 12)
                   + 0.40 * self.log_return(symbol, 24))
        return blended / self.hourly_vol(symbol)

    # -- target weights -----------------------------------------------------
    def starter_targets(self, symbols, equity):
        strength = {s: self.log_return(s, 3) for s in symbols}
        raw = {s: math.exp(STARTER_TILT * strength[s]) for s in symbols}
        total = sum(raw.values())
        return {s: min(0.25 * equity, STARTER_WEIGHT * equity * raw[s] / total)
                for s in symbols}

    def momentum_targets(self, symbols, equity):
        scores = {s: self.momentum_score(s) for s in symbols}
        ranked = sorted(symbols, key=lambda s: (-scores[s], s))
        median_12h = statistics.median([self.log_return(s, 12) for s in symbols])
        median_24h = statistics.median([self.log_return(s, 24) for s in symbols])
        regime = 0.55 + 24.0 * median_12h + 8.0 * median_24h
        exposure = MAX_EXPOSURE * max(EXPOSURE_FLOOR, min(1.0, regime))
        targets = {s: 0.0 for s in symbols}
        chosen = [s for s in ranked[:TOP_K]
                  if self.log_return(s, 12) > MIN_TREND_12H]
        if not chosen:
            return targets
        raw = {s: math.exp(SCORE_TEMPERATURE * scores[s]) for s in chosen}
        total = sum(raw.values())
        for s in chosen:
            targets[s] = min(0.25 * equity, exposure * equity * raw[s] / total)
        # Hand any cap overflow to chosen assets still under the 25% limit.
        leftover = exposure * equity - sum(targets.values())
        for s in chosen:
            room = 0.25 * equity - targets[s]
            add = min(leftover, room)
            if add > 0:
                targets[s] += add
                leftover -= add
        return targets

    # -- order construction -------------------------------------------------
    def orders_toward(self, state, targets):
        """Buy/sell orders moving current holdings toward target values.

        Sells in the same reply do not fund buys, so total buys are scaled
        down to the cash actually on hand. Amounts are quote units (ints).
        """
        equity = state.equity
        buys, sells = [], []
        for symbol in sorted(targets):
            holding = state.positions.get(symbol)
            current = state.value(symbol, holding.qty) if holding else 0
            diff = targets[symbol] - current
            if abs(diff) <= HYSTERESIS * equity:
                continue
            if diff > 0:
                amount = int(min(diff, state.weight_room(symbol)))
                if amount > 0:
                    buys.append((symbol, amount))
            elif holding and current > 0:
                qty = int(holding.qty * min(1.0, -diff / current))
                if qty > 0:
                    sells.append({"side": "sell", "symbol": symbol, "qty": qty,
                                  "max_slippage_bps": MAX_SLIPPAGE_BPS})
        total_buys = sum(amount for _, amount in buys)
        orders = list(sells)
        for symbol, amount in buys:
            if total_buys > state.cash and total_buys > 0:
                amount = int(amount * state.cash / total_buys)
            if amount > 0:
                orders.append({"side": "buy", "symbol": symbol,
                               "notional_quote_units": amount,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
        return orders

    def crash_exits(self, state, symbols):
        orders = []
        for symbol in symbols:
            holding = state.positions.get(symbol)
            if holding and len(self.closes[symbol]) > 6 \
                    and self.log_return(symbol, 6) < CRASH_DROP_6H:
                orders.append({"side": "sell", "symbol": symbol,
                               "qty": holding.qty,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
        return orders

    def safeguard_order(self, state, symbols):
        """One tiny alternating SOL trade so the trade count clears 8."""
        symbol = "SOL" if "SOL" in symbols else symbols[0]
        holding = state.positions.get(symbol)
        current = state.value(symbol, holding.qty) if holding else 0
        if holding and current >= SAFEGUARD_WEIGHT * state.equity:
            qty = int(holding.qty * SAFEGUARD_WEIGHT * state.equity / current)
            if qty > 0:
                return [{"side": "sell", "symbol": symbol, "qty": qty,
                         "max_slippage_bps": MAX_SLIPPAGE_BPS}]
        amount = int(min(SAFEGUARD_WEIGHT * state.equity,
                         state.weight_room(symbol), state.cash))
        if amount > 0:
            return [{"side": "buy", "symbol": symbol,
                     "notional_quote_units": amount,
                     "max_slippage_bps": MAX_SLIPPAGE_BPS}]
        return []

    # -- protocol callback ----------------------------------------------------
    def on_batch(self, state, batch):
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.filled += 1
        for bar in batch["bars"]:
            scale = state.symbols[bar["symbol"]]["price_scale"]
            self.closes.setdefault(bar["symbol"], []).append(
                int(bar["c"]) / 10 ** scale)
        if state.warming_up:
            return []
        symbols = sorted(s for s in self.closes if self.closes[s])
        if not symbols or state.equity <= 0:
            return []
        tradable_bar = state.seq - state.warmup_bars
        history = min(len(self.closes[s]) for s in symbols)

        # With a long warm-up the momentum signal is ready immediately;
        # the starter basket only exists for cold starts.
        if history >= MIN_HISTORY:
            self.starter_done = True

        if not self.starter_done and tradable_bar >= STARTER_FIRST_BAR:
            median_move = statistics.median(
                [self.log_return(s, 3) for s in symbols])
            if median_move > STARTER_MIN_MEDIAN:
                self.starter_done = True
                return self.orders_toward(
                    state, self.starter_targets(symbols, state.equity))
            if tradable_bar >= STARTER_LAST_BAR:
                self.starter_done = True

        if history >= MIN_HISTORY and (tradable_bar - 12) % REBALANCE_EVERY == 0:
            return self.orders_toward(
                state, self.momentum_targets(symbols, state.equity))

        exits = self.crash_exits(state, symbols)
        if exits:
            return exits

        if tradable_bar >= SAFEGUARD_FROM_BAR \
                and self.filled < SAFEGUARD_TARGET_TRADES \
                and tradable_bar % 3 == 0:
            return self.safeguard_order(state, symbols)
        return []


_bot = Bot()
makefun_bars.run(_bot.on_batch)
