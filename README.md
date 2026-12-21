# Solana 1H Regime Momentum

[![make.fun bounty](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-1071b92d.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-1071b92d)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-1071b92d/adithyafarhan182-bot/solana-1h-regime-momentum/rank.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-1071b92d)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-1071b92d/adithyafarhan182-bot/solana-1h-regime-momentum/reward.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-1071b92d)

Entry for the make.fun bounty
[Solana 1H Bar Paper Sprint (Dec 21)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-1071b92d):
paper-trade 10,000 USDC over hourly bars of FARTCOIN, JITOSOL, POPCAT, RAY,
SOL, WETH and WIF for a forward 72-hour window, ranked by net PnL, with a
prize only above the buy-and-hold baseline. New to make.fun? Join with
[referral mgwpv082](https://make.fun/r/mgwpv082).

## Strategy

Beating an equal-weight buy-and-hold basket over three days is mostly about
not riding a falling market all the way down, while still being invested
when the trend is up. The bot therefore gates exposure by regime:

- **Conditional starter basket.** If the first bars are not already falling,
  a 35%-of-equity basket tilted by early relative strength goes on at bar 3,
  so an uptrend from the open is not missed while history accumulates. In a
  falling open it is skipped entirely.
- **Momentum rotation every 12 bars.** Assets are ranked by
  volatility-normalised momentum (6/12/24-hour log returns blended, divided
  by hourly volatility). The top four with a roughly non-negative 12-hour
  trend receive softmax weights, each capped at the 25% position limit.
- **Regime-scaled exposure.** Total exposure follows the median asset's
  12/24-hour trend: near 96% in a rising market, down to an 8% floor when
  the market is falling, with the rest in cash.
- **Cost discipline.** A 2%-of-equity hysteresis band ignores small target
  changes, so the 10 bps fee + 5 bps slippage per side is not churned away;
  pool depth is deep enough that price impact at this size is negligible.
- **Crash exit and guardrails.** A holding down 3% over 6 hours is sold
  between rebalances, and a late-window safeguard makes small trades if the
  filled-trade count would otherwise risk the 8-trade minimum. Maximum
  drawdown stays far below the 25% guardrail by construction (cash-heavy in
  downtrends, 25% single-name cap, no leverage, no shorts).

## Running it

The entrypoint is `main.py` (Python 3.13, standard library only). It speaks
the `agent-fun/bars-replay/v1` line protocol on stdin/stdout: a `hello`
message, then one `batch` of hourly bars at a time, answering each batch
with one `orders` reply. The vendored shim in `vendor/makefun_bars.py` (from
the competition kit) owns the wire format; all strategy logic is in
`main.py`. The bot is fully deterministic — no clock, environment,
randomness or network access — so two runs on the same bars produce
byte-identical orders.

Grade it locally with the competition kit:

```sh
node cli/makefun.mjs grade-local --kit . --bot <this-repo> --driver docker
```

## Layout

- `main.py` — the strategy (starter basket, momentum rotation, regime
  exposure, crash exit, trade-count safeguard).
- `vendor/makefun_bars.py` — the kit's protocol shim, vendored unchanged.
- `.makefun/owner.json` — make.fun wallet claim file.
- `LICENSE` — MIT.
