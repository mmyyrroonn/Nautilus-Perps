# HIP-3 Growth Mode Peer Address Watchlist

On-chain research snapshot taken on `2026-12-04` (~`13:35 UTC` / `21:35 CST`) from Hyperliquid `/info` (`portfolio`, `userFills`, `userFillsByTime`, `frontendOpenOrders`, `recentTrades`, `metaAndAssetCtxs`). Kept for ongoing benchmarking and parameter/symbol research.

## 1. Pure-`io` Market Making Peers

### Original Small-Cap Benchmark
- **Address**: `0x0c99a49d4ec7b4572826667b4bf07c2e836aa3a7`
- **Equity / PnL**: `$1,675.1` | 1d `+$135.99` | 7d `+$964.46` | 30d `+$1,323.89` | All `+$1,377.32`
- **Volume**: 1d `$4,381,538` | 7d `$20,242,252` | All `$40,770,086`
- **Recent 2,000 fills (4.9h window)**: `99.8%` Maker, avg fill `$475`, net `-$28.21` (`-0.30 bp`), `100%` `io:*` (`io:ANTH` 822, `io:SNDK` 790, `io:NVDA` 388).
- **Behavior**: Stopped and Taker-flattened all positions (`io:NVDA`, `io:SNDK`, `io:ANTH`) at `11:59:50–11:59:52 UTC` (`19:59:50–19:59:52 CST`), leaving `0` open orders/positions beforehand as pre-US volatility rose; earlier 6h drew down `-$46.37` (heavily on `io:ANTH` `-$42.86`).

### Closest Capital Tier (`$2.9k`, 100% Maker)
- **Address**: `0x094db20d366786e76deaec5ce70bcf88bca4d022`
- **Equity / PnL**: `$2,922.5` | 1d `-$9.88` | 7d `+$230.36` | 30d/All `-$65.92`
- **Volume**: 1d `$2,753,731` | 7d `$8,381,579` | All `$9,511,142`
- **Recent 2,000 fills (10.8h)**: `100.0%` Maker, avg fill `$501`, net `-$46.28` (`-0.46 bp`), `100%` `io:*`.
- **Per-coin & observed live spread (from mid)**:
  - `io:OAI`: 30 fills, `$28,479`, **`+$37.25` (`+13.08 bp`)**, ask observed at `15.2 bp`
  - `io:AAPL`: 10 fills, `$4,847`, **`+$11.18` (`+23.07 bp`)**, `bid=5.5 bp / ask=6.6 bp`
  - `io:NVDA`: 388 fills, `$242,819`, **`+$18.91` (`+0.78 bp`)**, `bid=2.1 bp / ask=3.5 bp`
  - `io:DRAM`: 38 fills, `$16,601`, **`+$4.13` (`+2.49 bp`)**, `bid=7.9 bp / ask=2.5 bp`
  - `io:SNDK`: 1,199 fills, `$376,955`, `-$35.55` (`-0.94 bp`)
  - `io:ANTH`: 329 fills, `$332,211`, **`-$65.45` (`-1.97 bp`)**, `bid=4.8 bp / ask=7.2 bp` (too tight during spikes)
  - Also quoting `io:SKHX` at `13.5 / 12.0 bp`.

### Mid-Cap Profitable Pure-`io` (`$43.6k`, `+$182k` All-Time)
- **Address**: `0xbe1f79b4ca0a09fdd71e0055b8e062ea82ad315d`
- **Equity / PnL**: `$43,622.0` | 1d `+$222.73` | 7d `+$1,559.93` | 30d `+$16,155.73` | All `+$181,981.07`
- **Volume**: 1d `$4,053,267` | 7d `$28,339,399` | All `$3,835,236,027`
- **Recent 2,000 fills (6.0h)**: `59.5%` Maker, avg fill `$267`, net `+$15.92` (`+0.30 bp`), `100%` `io:*`.
- **Snapshot coins & spread structure**: Multi-level (`4–10` orders/coin) passive+signal quotes across `io:ANTH` (asks `8.6–17.2 bp`), `io:SNDK` (`+$8.36`, `+1.30 bp`), `io:NVDA` (`+$4.33`, `+1.30 bp`), `io:NBIS` (`+$5.73`, `+5.67 bp`, asks `17.2–34.0 bp`), `io:DRAM`.

### Large-Cap Profitable Pure-`io` (`$403k`, `+$1k+/day`)
- **Address**: `0x38b673218cc5dcd845f8b8014ed4cf93cc03319b`
- **Equity / PnL**: `$403,184.4` | 1d `+$1,026.11` | 7d `+$4,888.37` | 30d `+$62,163.98` | All `+$42,637.45`
- **Volume**: 1d `$24,380,719` | 7d `$103,518,515` | All `$542,458,521`
- **Recent 2,000 fills (2.7h)**: `87.3%` Maker, avg fill `$555`, net `+$160.34` (`+1.44 bp`), `100%` `io:*`.
- **Snapshot highlights**: Asymmetric multi-level grid (`~3–25+ bp` tiers) on `io:NVDA` (`+$47.65`), `io:SNDK` (`+$192.52`), `io:ANTH`, `io:NBIS`, `io:SKHX`, `io:EWY`, `io:AAPL`.

## 2. Cross-DEX / `xyz` Growth Mode Reference Addresses

- **`0xe284a7f6bb1b157f9df589a0a7709d22f82e762b`** — Equity `$51,418.7`, 1d `+$898.05`, 7d `+$1,919.67`, All `+$1,418.93`; recent 2,000 fills (22.6h): `58.1%` Maker, **`+$1,400.81` (`+27.90 bp`)**. Cross-DEX `io` (`1,287` fills) + `xyz` (`713` fills): `io:SKHX`, `io:NBIS`, `io:DRAM`, `xyz:CRCL`, `xyz:DRAM`, `xyz:SKHY`.
- **`0xaf2ac71f62f341e5823d6985492409e92c940447`** — Equity `$340,723.8`, 1d `+$29,207.71`, 7d `+$76,417.81`, 30d `+$270,055.98`, All `+$916,957.59`; `95.0%` Maker; heavily active in `xyz:*` Growth Mode (`xyz:SOXL`, `xyz:SILVER`, `xyz:SMSN`, `xyz:MU`, `xyz:CRCL`, `xyz:TSLA`) + main perps + `io:NVDA`.
- **`0x1a8972c01760c49fb6d552b5698a2232191a57b7`** — Equity `$150,928.5`, 1d `+$6,953.23`, 7d `+$9,557.52`, All `+$12,090.60`; `99.2%` Maker; `main` + `xyz:*` (`xyz:ANT`, `xyz:SKHX`, `xyz:SP500`, `xyz:NVDA`, `xyz:SPCX`).
- **`0x9d81a3adf84bd66528b62f2bda03e2e24bed3416`** — Equity `$95,131.2`, 1d `+$2,376.18`, 7d `-$1,252.39`, 30d `+$27,579.05`, All `+$314,168.97`; `52.5%` Maker across `main`, `xyz:*`, and `io:SKHX`.

## 3. Candidate `io` Expansion Pool (Verified `growthMode = "enabled"` on `2026-12-04`)

Markets with `xyz:*` twins already active on Hyperliquid and high daily `io` volume:
- `io:NBIS` (`$3.38M/d`, paired with `xyz:NBIS` `$52.8M/d`)
- `io:DRAM` (`$2.17M/d`, paired with `xyz:DRAM` `$90.7M/d`)
- `io:AAPL` (`$788k/d`, paired with `xyz:AAPL` `$50.4M/d`)
- `io:SKHX` (`$7.04M/d`, paired with `xyz:SKHX` `$513.7M/d`)

## 4. Entropy (`io` Deployer) Public Infrastructure Reference

- **Deployer**: `0xd5d18d5f4026a33ca6c8fce75551b24cbb5452ea`
- **Oracle Updater**: `0x94757f8dCB4Bf73b850195660E959D1105CFeDd5`
