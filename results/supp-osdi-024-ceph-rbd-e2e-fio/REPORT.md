# `supp-osdi-024-ceph-rbd-e2e-fio`: Ceph 19.2.3 RBD Clone + ext4 End-to-End & fio Evaluation Report

- Generated (UTC): `2026-12-07T04:58:39.826016+00:00`
- Backend: `Ceph 19.2.3 RBD + ext4` (4x 250 GiB BlueStore loop OSDs on `A672/A601/A635/A368`, replicated `size=2`, `eth0` direct)
- Verification: 100% direct byte-for-byte cross-host cold check on independent node `A355` (**ZERO hashes / checksums**; `fio --verify=0`).

## Part 1: Ceph RBD Clone + ext4 -- 64-Agent 100K-File E2E Replay (aligned to `supp-osdi-020` / Fig. 8b & Fig. 9)

- Placement: `A672:8 / A601:24 / A635:24 / A368:8`, Seeds: `[2026111501]` (`N=1`)
- Base RBD image (`4096 MiB`, `-N 400000` inodes, `/_bg_repo_100k/` + 8 traces): `base_prep_seconds = 47.68s`

| Metric | Median (`[min..max]`, CV%) |
|---|---:|
| P1 `clone_cli_seconds` (64 clones) | **1.060s** (`[1.060..1.060]`, 0.0%) |
| P1 `map_mount_seconds` (64 mounts) | **1.221s** (`[1.221..1.221]`, 0.0%) |
| P1 `workspace_prepare_seconds` | **2.281s** (`[2.281..2.281]`, 0.0%) |
| P2 `discovery_mean / p95 / max / wall` | **0.76s** / 0.96s / 0.97s / 2.84s |
| P3 `replay_fs_mean_seconds` | **12.63s** (`[12.63..12.63]`, 0.0%) |
| P3 `drain_max_seconds` (`sync -f`) | **0.23s** (`[0.23..0.23]`, 0.0%) |
| **`e2e_fs_active_seconds` (`e2e_fs_tph`)** | **15.90s** (**14488.7 TPH**, `[14488.7..14488.7]`, 0.0%) |
| **`e2e_wall_seconds` (`wall_tph`)** | **834.7s** (**276.0 TPH**, `[276.0..276.0]`, 0.0%) |
| 4-Node NVMe Disk R / W Total (`GiB`) | **61.78** / **35.23** (P1: 264.7/582.1 MiB, P2: 287.3/57.0 MiB, P3: 61.24/34.61 GiB) |
| Client Mem Used Delta / Slab Delta (`MiB`) | 3863.5 / 2448.3 |
| `A355` Cross-Host Verify (64 ws + 3,200 bg/round) | **PASS (64/64)** |

### Per-Trace Breakdown (All 8 Traces, `N=1` Medians)

| Trace Case | P2 `disc_mean` (`s`) | P3 `replay_fs_mean` (`s`) | P3 `wall_app_mean` (`s`) | P3 `drain_max` (`s`) | **Merged P1+P2+P3 Active (`s`)** |
|---|---:|---:|---:|---:|---:|
| `appworld-export-01` | 0.75 | **10.21** | 171.9 | 0.10 | **13.34** |
| `bfcl-travel-01` | 0.77 | **10.22** | 91.7 | 0.23 | **13.50** |
| `dabench-39-01` | 0.76 | **11.02** | 169.1 | 0.15 | **14.21** |
| `ml-vectorization-01` | 0.76 | **10.60** | 103.1 | 0.16 | **13.81** |
| `office-excel-01` | 0.79 | **10.79** | 65.0 | 0.21 | **14.08** |
| `pytest-full-02` | 0.73 | **8.11** | 281.4 | 0.08 | **11.20** |
| `sklearn` | 0.81 | **28.15** | 760.4 | 0.09 | **31.32** |
| `tb-access-logs-01` | 0.71 | **11.95** | 56.5 | 0.20 | **15.13** |

## Part 2: Ceph RBD Clone + ext4 -- 32-Agent ML Rollouts (aligned to `supp-osdi-019` `table9-ml-agent` / Fig. 8a)

- Scale: `32` concurrent slots, `64` trials/round, `2.15 GiB` dataset + `20K` files, Seeds: `[2026112701]` (`N=1`)
- Base RBD Prep (`dataset@s1` + `ws_base@s1`): `base_prep_seconds = 47.09s`

| Metric | Median (`[min..max]`, CV%) |
|---|---:|
| `workspace_prepare_seconds` (`clone_cli` + `map_mount`) | **1.584s** (0.741s + 0.843s, CV=0.0%) |
| `step_b_median_s` (P50 / P99 `ms`) | **31.64s** (3.938 / 19.218 ms) |
| `step_c_median_s` (P50 / P99 `ms`) | **15.52s** (2.759 / 63.711 ms) |
| `step_d_median_s` (P50 / P99 `ms`) | **3.26s** (0.670 / 9.463 ms) |
| `active_run_seconds` | **53.09s** (`[53.09..53.09]`, 0.0%) |
| `upload_drain_max_seconds` (`sync -f`) | **0.324s** |
| **`total_seconds` (`tasks_per_hour`)** | **54.99s** (**4189.6 TPH**, `[4189.6..4189.6]`, 0.0%) |
| 4-Node NVMe Disk R / W (`MiB`, run / total) | **5705.3 / 8205.3** (total 5839.4 / 8522.5) |
| Client Worker RSS / Host Mem Used Delta / Slab Delta (`MiB`) | 94.0 / 438.4 / 74.8 |
| `A355` Cross-Host Verify (all 32 workspaces) | **PASS (1/1)** |

## Part 3: Ceph RBD + ext4 -- 8-Worker `direct=1` `fio` Basic Block I/O (aligned to `supp-osdi-015` / Table 4)

| Workload | BW `MiB/s` (`[min..max]`, CV%) | Eff BW incl. `sync` (`MiB/s`) | kIOPS | P50 / P99 (`ms`) | `sync` Drain (`s`) | NVMe R / W (`MiB`) | Verify |
|---|---|---:|---:|---:|---:|---:|:---:|
| 1M Seq Read | **767.04** (`[767.04..767.04]`, 0.0%) | 669.15 | 0.77 | 8.72 / 22.15 | 0.000 | 2132.7 / 44.8 | PASS |
| 1M Seq Write | **222.54** (`[222.54..222.54]`, 0.0%) | 212.99 | 0.22 | 27.13 / 65.80 | 0.007 | 295.2 / 4395.6 | PASS |
| 4K Rand Read | **57.50** (`[57.50..57.50]`, 0.0%) | 42.40 | 14.72 | 0.48 / 1.55 | 0.000 | 162.1 / 39.2 | PASS |
| 4K Rand Write | **2.87** (`[2.87..2.87]`, 0.0%) | 2.81 | 0.73 | 3.98 / 30.80 | 0.006 | 1016.2 / 1210.1 | PASS |

## Appendix: Post-Fix BrewFS `pjdfstest` Verification Record (`238/238`, `0` Failed)

- Verified (UTC): `2026-12-07T03:13:04+00:00`
- Mode: Overlay + Packed Lower (init-packed-volume, single-container ephemeral Redis + local-fs)
- Result: **`238/238` files (`100.0%`)**, **`8770` PASS + `28` Linux-expected TODO / `8798` assertions (`fail = 0`)**, `chmod`: `13/13` (`327/327`), `chmod/12.t`: `14/14 PASS`, elapsed `280.2s`.
- Fix: Added narrow WorkspaceMetaLayer::mode_only_clears_suid_sgid() exemption in src/workspace/meta_layer/mod.rs::set_attr_checked allowing non-owner writers (verified against mode + POSIX ACL + BrewFS control ACL via allowed_write()) to clear only SUID/SGID (0o6000) bits on regular files without altering permission/sticky bits, ownership, or explicit timestamps; covered by 2 new TDD unit tests in src/workspace/meta_layer/tests.rs and clean cargo clippy.

