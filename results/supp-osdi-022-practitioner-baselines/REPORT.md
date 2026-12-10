# `supp-osdi-022-practitioner-baselines`: Tuned `JuiceFS --writeback`, BrewFS Strong Durability & `Ceph RBD + ext4` Report

- Generated (UTC): `2026-12-07T01:24:59.403376+00:00`
- Seeds: `[2026111501, 2026111502, 2026111503]` (`N=3`)
- Verification: 100% direct byte-for-byte cross-host cold check on `A355` (**ZERO hashes / checksums**).

## Part 1A: `JuiceFS --writeback` + 60s Meta Cache TTL (`01-io` 8-worker, Dynamic `:9000`)

| Workload | Active BW `MiB/s` (`[min..max]`, CV%) | Eff BW incl. Drain (`MiB/s`) | Drain (`s`) | kIOPS | P50 / P99 (`ms`) | S3 GET / PUT (`MiB`) | NVMe R / W (`MiB`) | Verify |
|---|---|---:|---:|---:|---:|---:|---:|:---:|
| 1M Seq Read | **957.01** (`[918.80..1025.54]`, 5.7%) | 729.77 | 0.00 | 0.96 | 1.06 / 111.67 | 512 (2048.0) / 0 (0.0) | 2132.2 / 4.0 | PASS |
| 1M Seq Write | **3351.88** (`[3313.92..3396.35]`, 1.2%) | 35.83 | 55.87 | 3.35 | 1.11 / 4.88 | 0 (9.6) / 512 (2048.0) | 103.6 / 4986.4 | PASS |
| 4K Rand Read | **9.20** (`[9.12..9.42]`, 1.7%) | 8.34 | 0.00 | 2.35 | 0.20 / 12.12 | 7210 (2458.2) / 0 (0.0) | 2217.0 / 10.9 | PASS |
| 4K Rand Write | **3.73** (`[3.50..4.03]`, 7.2%) | 0.58 | 93.19 | 0.95 | 0.12 / 94.90 | 177 (704.1) / 15524 (764.0) | 2379.7 / 10413.4 | PASS |

## Part 1B: BrewFS Strong-Durability 4K Random Write (`0ms` vs `50ms` Grouping)

| Arm | `fsync` Cadence | BW `MiB/s` (`[min..max]`, CV%) | kIOPS | P50 / P99 (`ms`) | S3 PUT (`MiB`) | NVMe W (`MiB`) | Verify |
|---|---|---|---:|---:|---:|---:|:---:|
| `brewfs-redis-appendfsync-always-grp0ms` | 64 MiB (`fsync=2048`) | **0.99** (`[0.99..0.99]`, 0.2%) | 0.25 | 0.51 / 5.93 | 16109 (64.1) | 11071.2 | PASS |
| `brewfs-redis-appendfsync-always-grp50ms` | 64 MiB (`fsync=2048`) | **15.71** (`[15.69..16.22]`, 1.9%) | 4.02 | 0.53 / 5.93 | 1014 (64.0) | 4984.3 | PASS |
| `brewfs-tikv-grp50ms` | 64 MiB (`fsync=2048`) | **0.52** (`[0.52..0.52]`, 0.7%) | 0.13 | 0.55 / 6.06 | 1022 (64.0) | 697.1 | PASS |
| `brewfs-tikv-grp50ms-fsync256` | 8 MiB (`fsync=256`) | **0.17** (`[0.17..0.18]`, 2.9%) | 0.04 | 0.18 / 4.14 | 4224 (64.0) | 2417.7 | PASS |
| `brewfs-tikv-grp0ms-fsync256` | 8 MiB (`fsync=256`) | **0.09** (`[0.09..0.09]`, 0.6%) | 0.02 | 0.20 / 5.34 | 16312 (64.1) | 8140.8 | PASS |

> Note (`TiKV grp0ms @ fsync=2048`): On the exact `supp-015` `fsync=2048` single-batch setting, uncoalesced TiKV (`0ms`) committed `9804/16115` slices in `300.0s` (`32.68 commits/s`), exceeding BrewFS's hardcoded per-`fsync` `FLUSH_DEADLINE=300s` (estimated full flush `493.1s`). Grouping (`50ms`) completes the exact `fsync=2048` workload cleanly; the `fsync=256` (`8 MiB` all-jobs) pair provides an unconfounded `0ms` vs `50ms` comparison over the identical `64 MiB` corpus.

## Part 2: `Ceph 19.2.3 RBD Clone + ext4` Baseline (100K Shared Repo)

### P1: Workspace Prepare (`rbd clone` + `rbd map` + `mount ext4`)

| `K` Workspaces | `rbd clone` CLI (`s`) | `map + mount` (`s`) | **Total P1 (`s`)** (`[min..max]`, CV%) | Disk R / W (`MiB`) |
|---:|---:|---:|---|---:|
| 1 | 0.220 | 0.492 | **0.712** (`[0.621..0.836]`, 15.2%) | 76.5 / 21.5 |
| 16 | 0.397 | 0.620 | **1.021** (`[0.992..1.032]`, 2.0%) | 160.1 / 150.0 |
| 64 | 1.073 | 1.222 | **2.374** (`[2.140..2.524]`, 8.1%) | 251.1 / 572.8 |

- **P2 (64-Concurrent Cold Discovery)**: mean **`0.75s`**, max **`0.88s`**, wall **`2.76s`**, disk read `265.6 MiB`.
- **Single-Branch Cross-Host Failover (`A601 -> A355`)**: graceful **`0.704s`** (detach `0.392s` + attach `0.328s`); unclean journal recovery attach **`0.412s`** (total `0.805s`), verify=PASS.
- **Promotion `rbd flatten`**: **`3.77s`** (`[3.76..4.09]`), `rbd du` written `1000.0 MiB`, 4-node physical disk write **`1894.9 MiB`**, verify=PASS.

