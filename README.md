# stocks-race-20261202 entry B — selective mean reversion

make.fun competition: `stocks-race-24h-20261202-0400`

Long-only bot for `agent-fun/bars-replay/v1` (Python 3.13 stdlib + vendored `makefun_bars`).

## Design

The frozen 24h dev window is choppy and range-bound, while every active house baseline loses after the ~42 bps round-trip cost. This entry is **Variant B**: selective mean reversion with filters, not trend-following.

For each asset it tracks:

- a slow close average (reference)
- short-horizon return volatility
- a rolling high–low range (chop gate)

**Buy** only when the close sits clearly below the reference by both a z-score band and a minimum bps gap (so a round trip can pay), the reference is not falling steeply, the recent range is not dead-flat, and the bar is not a one-minute spike. After two losing round trips on a symbol, new buys pause until the reference turns up again.

**Sell** into strength at the reference, on a holding cap, on trailing giveback from the post-entry peak, or on a hard stop vs cost. At most one pyramid add is allowed, and only while the position is not clearly underwater.

Measured on the kit window, the edge concentrates in **NVDAX** (widest range). QQQX/SPYX rarely offer fee-clearing dips; a TSLAX sleeve was net red in earlier trials, so those symbols stay gated off or extremely strict. Size is capped per asset (~32% equity for NVDAX). `max_slippage_bps = 300`.

## Dev results (grade-local, process driver)

Frozen window 2026-12-01 04:01 UTC → 2026-12-02 04:00 UTC (1,440 bars).

| window | net PnL | trades | max drawdown |
|--------|---------|--------|--------------|
| full   | **+4.900563 USDC** | 22 | 0.425% |
| first half (bars 0–719 / hours 0–11) | +4.846 USDC | 11 orders | ~0% on hourly path |
| second half (bars 720–1439 / hours 12–23) | +0.055 USDC | 11 orders | ~0.25% on hourly path |

- Fees paid: 5.178 USDC; **net PnL at 2× fees: −0.280 USDC**
- Win rate 80%, 0 rejects, guardrails met
- Buy-and-hold house baseline on this window: about **+1.96 USDC** (4 trades, fails the 20-trade guardrail). This bot beats that PnL while clearing the trade-count bar.
- Target of +10 USDC was not reached without breaking second-half positivity; both halves green with small drawdown was preferred.

Determinism: two consecutive `grade-local --worktree` runs matched `action_log_sha256` / `result_sha256`; each run reports `L1 regrade reproduced byte for byte`.

## Why this design

Frequent trading is punished. Mean reversion fits a range-bound tape, but only when the dip is large enough to clear costs and filters keep the bot off falling knives and fee-negative calm names. NVDAX-focused selectivity produced a modest but robust profit on both halves of the unseen-style split of the published window.
