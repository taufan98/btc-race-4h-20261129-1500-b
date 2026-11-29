# cbBTC 1-minute mean-reversion scalper

Entry for the make.fun bounty **BTC scalp race on 1-minute bars**
([btc-race-4h-20261129-1500](https://make.fun/c/btc-race-4h-20261129-1500)):
a bot that trades Coinbase Wrapped BTC (cbBTC) against USDC on 1-minute
bars, starting from $1,000 of paper money, long only, at most one open
position.

## How it trades

The bot speaks `agent-fun/bars-replay/v1` (newline-delimited JSON on
stdin/stdout). Every order it sends on a batch fills at the next bar's
open, so all signals are read off closed bars. Python 3.13, standard
library only; the kit's SDK shim is vendored byte-for-byte under
`vendor/`. No network, no wall clock, no files outside the repo; two runs
on the same bars produce byte-identical orders.

**Scalp layer** — RSI mean reversion. Buy $100 when RSI(14) is below 70
and the last bar closed up: the market is not overbought and a bounce has
already started. Exit at +25 bps over cost, or after holding 12 bars.
No stop-loss on scalps: on 1-minute bars dips revert more often than they
run away, so a loser is held to its 12-bar limit rather than sold into
the dip. No scalp is opened off a flat stretch (open == close for the
last three bars) or while a wash-out is forming.

**Swing layer** — wash-out recovery. When the 5-bar return drops to
-30 bps or worse, buy $600 and hold for the recovery: exit at +300 bps,
at -40 bps, or after 120 bars. If a scalp position is already open when
the wash-out prints, it is topped up to $600 of value and the whole
position switches to the swing exit rules.

**Costs.** A $100 round trip pays ~15 bps (4 bps fee + 2 bps slippage +
price impact each way), so the scalp exits need the bounce to carry a
little; the swing layer's wide target is what pays for the scalping.

## What was tested and dropped

- Bollinger-band entries (close below the lower 20-bar band, alone or
  with RSI < 30/35) lost money on the dev window, so they are not used.
- Plain oversold entries without a bounce confirmation (RSI < 42, or
  close under the lower band) bled ~$0.07 per trade; the bounce
  confirmation (last bar up) is what makes the scalp layer viable.
- Dip-buying without confirmation and EMA-cross trend entries both lost
  on the dev window. The 1-minute market is close to a random walk; the
  only durable edge found was the wash-out recovery plus the
  bounce-confirmed scalp.

## Local dev-window result (kit `grade-local`, official harness)

- Net PnL: **+$0.77** (dev gate: above $0, so the entry races)
- Trades: **93** (guardrails met: >= 20, max drawdown 1.26% <= 25%)
- Fees: $5.28; 0 rejected orders; two executions reproduced byte for byte

## Files

- `main.py` — the bot (entrypoint)
- `vendor/makefun_bars.py` — the kit's Python SDK shim, byte-for-byte copy
- `README.md`, `LICENSE` (MIT), `.makefun/owner.json`
