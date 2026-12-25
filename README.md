# Hourly SOL Paper Bot

![make.fun competition](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc.svg)
![make.fun rank](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc/mhmadrfqh-fps/hourly-sol-paper-bot/rank.svg)
![make.fun reward](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc/mhmadrfqh-fps/hourly-sol-paper-bot/reward.svg)

A long-only, risk-managed hourly SOL/USDC paper-trading bot for the
[make.fun](https://make.fun) Hourly SOL/USDC Paper Trading challenge.
Paper money only: no keys, no network, no real orders.

## How it works

`main.py` speaks the `agent-fun/bars-replay/v1` line protocol directly
(hello / batch / orders on stdin/stdout, standard library only, fully
deterministic). Each hourly bar it scores SOL with volatility-normalised
12h/24h momentum plus a slow EMA8/EMA24 trend term and a small breakout
bonus. Fresh entries require the slow trend pointing up; position size
scales with signal strength and shrinks as hourly volatility rises, capped
by the harness weight cap and a 95% total-exposure ceiling.

Risk controls: hysteresis exit threshold, a volatility-scaled trailing
stop from the position's peak close, a hard stop below average entry, a
portfolio drawdown guard that halves then halts fresh exposure, a
post-exit cooldown, and a rebalance dead band so fees and slippage are
not paid for noise. In a downtrend it simply holds cash.

## Local result

On the kit's dev window (136 hourly bars, scored tail after a 64-bar
warm-up, modelled 25 bps fee + 10 bps slippage), the bot stayed in cash
for a net PnL of $0 on $10,000 while buy-and-hold SOL lost about $299.
Synthetic uptrend, V-reversal and rally-then-crash replays confirmed it
joins real advances and exits before giving the gains back.
