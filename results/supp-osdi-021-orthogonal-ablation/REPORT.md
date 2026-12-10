# `supp-osdi-021-orthogonal-ablation`: 2x2 Orthogonal Ablation & Sync-Engine vs. Stripe-Geometry Report

- Generated (UTC): `2026-12-06T22:00:49.791882+00:00`
- Seeds: `[2026111501, 2026111502, 2026111503]` (`N=3`)
- Verification: 100% direct byte-for-byte cross-host cold check on `A355` (**ZERO hashes / checksums**).

## Part 1: 32-Agent ML Rollouts (aligned to `supp-osdi-019` `table9_ml`)

| Arm | `pack_build_s` | `prep_s` | `active_run_s` (`[min..max]`, CV%) | `total_s` | `TPH` | Redis Cmds | S3 GET / PUT | Shard Read (`MiB`) | Disk R / W (`MiB`) | Verify |
|---|---:|---:|---|---:|---:|---:|---:|---:|---:|:---:|
| `step1b-delta-layout-9000` | 0.00 | 0.164 | **89.17** (`[88.56..90.16]`, 0.9%) | 90.55 | **2544.5** | 5,126,412 | 120,803 / 7,301 | 6190.7 | 4370.9 / 3793.1 | PASS |
| `step3b-full-packed-sync1m-9000` | 233.33 | 0.180 | **78.21** (`[76.20..79.13]`, 1.9%) | 79.67 | **2892.0** | 799,258 | 3,622 / 7,301 | 4989.8 | 2450.8 / 3501.0 | PASS |
| `step3-full-graftfs` | 240.28 | 0.165 | **78.97** (`[78.21..80.00]`, 1.1%) | 80.41 | **2865.4** | 796,526 | 3,203 / 7,301 | 2386.5 | 2450.6 / 3475.8 | PASS |

## Part 2: 64-Agent 100K-File Replay (aligned to `supp-osdi-020`)

| Arm | `base_prep_s` | `ws_prep_s` (`fork_s`) | P2 `disc_mean_s` | P3 `replay_fs_s` | `E2E_FS_TPH` (`[min..max]`, CV%) | `E2E_WALL_s` (`TPH`) | Redis Total (P2) | S3 GET / PUT | Shard Read (`GiB`) | Disk R / W (`GiB`) | Verify |
|---|---:|---:|---:|---:|---|---:|---:|---:|---:|---:|:---:|
| `graftfs-delta-packed-stock-19000` | 533.8 | 3.31 (0.55) | 3.15 | 537.33 | **424.0** (`[397.5..431.4]`, 4.2%) | 1649.8 (139.7) | 31,722,365 (10,500) | 11,545 / 198,467 | 1.88 | 29.67 / 103.65 | PASS |
| `graftfs-delta-sync1m-9000` | 789.1 | 2.97 (0.36) | 17.10 | 457.52 | **482.2** (`[473.8..495.6]`, 2.3%) | 1606.0 (143.5) | 53,619,927 (5,858,975) | 48,737 / 196,782 | 5.30 | 30.05 / 116.42 | PASS |

