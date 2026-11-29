"""cbBTC 1-minute mean-reversion scalper for the make.fun BTC scalp race.

Protocol: agent-fun/bars-replay/v1. The harness sends a hello once, then one
batch per closed 1-minute bar, and the bot answers every batch with exactly
one reply carrying its orders. Orders decided on a batch fill at the next
bar's open, so every signal here is read off a closed bar and can only be
acted on one bar later. Standard library only; deterministic: the same bars
always produce the same orders (no clock, no network, no randomness).

Strategy (long only, at most one open position, start $1,000 paper USDC):
  * Scalp layer (the workhorse): an RSI mean-reversion entry. Buy $100
    when RSI(14) is below 70 and the last bar closed up -- the market is
    not overbought and a bounce has already started. Exit at +25 bps over
    cost, or after holding 12 bars, whichever comes first. No stop-loss on
    scalps: 1-minute dips revert more often than they run away, so a loser
    is held to its 12-bar limit instead of being sold into the dip (the
    sale itself would cost ~8 bps). Flat stretches (open == close for the
    last three bars) carry no signal, so no scalp is opened off them.
    (Bollinger-band entries were tested during development -- close below
    the lower 20-bar band, alone or with RSI -- and lost money on the dev
    window, so they are not used; the RSI bounce won instead.)
  * Swing layer (the kicker): when the 5-bar return drops to -30 bps or
    worse the market has had a real wash-out, so buy $600 and hold for the
    recovery: exit at +300 bps, at -40 bps, or after 120 bars. If a scalp
    position is already open when the wash-out prints, top it up to $600 of
    value and switch the whole position to the swing exit rules.
  * A scalp entry is never taken while a wash-out is forming (5-bar return
    at or below -20 bps): that bar belongs to the swing layer.

Costs: a $100 round trip pays ~15 bps (4 bps fee + 2 bps slippage + price
impact each way), so scalp exits need the bounce to carry a little; the
swing layer's wide target is what pays for the scalping. Sizing stays
small on scalps so a losing streak cannot draw the account down much.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"

# --- tuned parameters (dev window: 1,440 frozen 1-minute bars) ---
RSI_PERIOD = 14
RSI_BOUNCE_BELOW = 70      # RSI under this, with the last bar up, is a bounce
SCALP_SIZE_USDC = 100
SCALP_TP_BPS = 25
SCALP_MAX_HOLD_BARS = 12
FLAT_SKIP_BARS = 3          # no scalp off a flat stretch this long
DEEP_DIP_BPS = -30          # 5-bar return at or below this is a wash-out
DEEP_BLOCK_BPS = -20        # no scalp entry while the 5-bar return is here
DEEP_SIZE_USDC = 600
DEEP_TP_BPS = 300
DEEP_SL_BPS = 40
DEEP_MAX_HOLD_BARS = 120
MAX_SLIPPAGE_BPS = 100
USDC_UNIT = 1_000_000


class Bot:
    def __init__(self):
        self.closes = []          # closes, oldest first
        self.opens = []           # opens, oldest first (for the flat skip)
        self.rsi = None           # latest RSI(14), None until warmed up
        self._avg_gain = None     # Wilder's RSI averages
        self._avg_loss = None
        self._first_changes = []
        self.mode = None          # None | "scalp" | "swing"
        self.entry_seq = -1       # seq of the bar the position filled on
        self.cur_tp = 0
        self.cur_sl = 0
        self.cur_hold = 0
        self._topup_qty = None    # qty held when a top-up buy was sent

    # -- indicators, updated once per bar --
    def _push(self, open_price, close):
        if self.closes:
            change = close - self.closes[-1]
            if self._avg_gain is None:
                self._first_changes.append(change)
                if len(self._first_changes) == RSI_PERIOD:
                    ups = [c for c in self._first_changes if c > 0]
                    dns = [-c for c in self._first_changes if c < 0]
                    self._avg_gain = sum(ups) / RSI_PERIOD
                    self._avg_loss = sum(dns) / RSI_PERIOD
            else:
                up = change if change > 0 else 0
                dn = -change if change < 0 else 0
                self._avg_gain = (self._avg_gain * (RSI_PERIOD - 1) + up) / RSI_PERIOD
                self._avg_loss = (self._avg_loss * (RSI_PERIOD - 1) + dn) / RSI_PERIOD
            if self._avg_gain is not None:
                total = self._avg_gain + self._avg_loss
                self.rsi = 50.0 if total == 0 else 100.0 * self._avg_gain / total
        self.closes.append(close)
        self.opens.append(open_price)

    def _ret_bps(self, n):
        """Return over the last n bars in integer bps (floor division)."""
        if len(self.closes) <= n:
            return None
        now = self.closes[-1]
        then = self.closes[-1 - n]
        return (now - then) * 10000 // then

    def _flat_stretch(self):
        """True when the last FLAT_SKIP_BARS bars were all flat."""
        if len(self.closes) < FLAT_SKIP_BARS:
            return False
        return all(o == c for o, c in zip(
            self.opens[-FLAT_SKIP_BARS:], self.closes[-FLAT_SKIP_BARS:]))

    # -- one batch: read the bar, answer with orders --
    def on_batch(self, state, batch):
        for bar in batch["bars"]:
            if bar["symbol"] == SYMBOL:
                self._push(int(bar["o"]), int(bar["c"]))
        held = state.positions.get(SYMBOL)
        if held is None or held.qty == 0:
            self.mode = None
            self._topup_qty = None

        # A top-up sent on the previous batch fills at this bar's open: if
        # the position grew, the swing rules take over from this bar.
        if self._topup_qty is not None and held is not None:
            if held.qty > self._topup_qty:
                self.mode = "swing"
                self.cur_tp, self.cur_sl, self.cur_hold = (
                    DEEP_TP_BPS, DEEP_SL_BPS, DEEP_MAX_HOLD_BARS)
                self.entry_seq = state.seq
            self._topup_qty = None

        if held is not None and held.qty > 0:
            return self._maybe_exit(state, held)
        return self._maybe_enter(state)

    def _maybe_exit(self, state, held):
        value = state.value(SYMBOL, held.qty)
        pnl_bps = (value - held.cost) * 10000 // held.cost if held.cost else 0
        held_bars = state.seq - self.entry_seq
        if pnl_bps >= self.cur_tp or pnl_bps <= -self.cur_sl or held_bars >= self.cur_hold:
            return [{"side": "sell", "symbol": SYMBOL, "qty": held.qty,
                     "max_slippage_bps": MAX_SLIPPAGE_BPS}]
        # Wash-out while a scalp is open: top the position up to swing size
        # and let the swing rules run it from the next bar.
        if self.mode == "scalp":
            ret5 = self._ret_bps(5)
            if ret5 is not None and ret5 <= DEEP_DIP_BPS:
                add = DEEP_SIZE_USDC * USDC_UNIT - value
                if add >= 100 * USDC_UNIT and state.cash >= add:
                    self._topup_qty = held.qty
                    return [{"side": "buy", "symbol": SYMBOL,
                             "notional_quote_units": add,
                             "max_slippage_bps": MAX_SLIPPAGE_BPS}]
        return []

    def _maybe_enter(self, state):
        ret5 = self._ret_bps(5)
        if ret5 is None:
            return []
        # Wash-out: swing entry, full size.
        if ret5 <= DEEP_DIP_BPS and state.cash >= DEEP_SIZE_USDC * USDC_UNIT:
            self.mode = "swing"
            self.cur_tp, self.cur_sl, self.cur_hold = (
                DEEP_TP_BPS, DEEP_SL_BPS, DEEP_MAX_HOLD_BARS)
            self.entry_seq = state.seq + 1
            return [{"side": "buy", "symbol": SYMBOL,
                     "notional_quote_units": DEEP_SIZE_USDC * USDC_UNIT,
                     "max_slippage_bps": MAX_SLIPPAGE_BPS}]
        # No scalp while a wash-out is forming, off a flat stretch, or
        # without the cash for the minimum $100 buy.
        if ret5 <= DEEP_BLOCK_BPS:
            return []
        if self._flat_stretch():
            return []
        if state.cash < SCALP_SIZE_USDC * USDC_UNIT:
            return []
        # The scalp: RSI under 70 (not overbought) with the last bar up.
        ret1 = self._ret_bps(1)
        bounce = (self.rsi is not None and self.rsi < RSI_BOUNCE_BELOW
                  and ret1 is not None and ret1 > 0)
        if bounce:
            self.mode = "scalp"
            self.cur_tp, self.cur_sl, self.cur_hold = (
                SCALP_TP_BPS, 10 ** 9, SCALP_MAX_HOLD_BARS)
            self.entry_seq = state.seq + 1
            return [{"side": "buy", "symbol": SYMBOL,
                     "notional_quote_units": SCALP_SIZE_USDC * USDC_UNIT,
                     "max_slippage_bps": MAX_SLIPPAGE_BPS}]
        return []


def main():
    bot = Bot()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()
