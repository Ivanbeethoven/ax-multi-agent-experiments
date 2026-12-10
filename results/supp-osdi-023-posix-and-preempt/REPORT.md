# `supp-osdi-023-posix-and-preempt`: `pjdfstest` POSIX Compatibility & Sudden `kill -9` Preemption TTL Report

- Generated (UTC): `2026-12-07T02:01:56.121966+00:00`
- Verification: 100% direct byte-for-byte cross-host cold check on `A355` (**ZERO hashes / checksums**).

## Part 1: Standard `pjdfstest` on BrewFS Writable Workspace (Overlay + Packed Lower)

- **Overall**: Files **`237/238`** (`99.58%`), Assertions **`8764/8798`** (failed=`6`, todo=`28`, skipped=`0`), elapsed `250.03s`, A355 cross-host lower+upper verify: **PASS**.

| Category | Files Passed / Total | Assertions Passed / Total | Failed | TODO / Skipped | Time (`s`) |
|---|---:|---:|---:|---:|---:|
| `chflags` | 14/14 | 14/14 | 0 | 0 / 0 | 1.3 |
| `chmod` | 12/13 | 321/327 | 6 | 0 / 0 | 17.51 |
| `chown` | 11/11 | 1470/1497 | 0 | 27 / 0 | 88.98 |
| `ftruncate` | 15/15 | 89/89 | 0 | 0 / 0 | 5.86 |
| `granular` | 7/7 | 7/7 | 0 | 0 / 0 | 0.6 |
| `link` | 18/18 | 359/359 | 0 | 0 / 0 | 15.97 |
| `mkdir` | 13/13 | 118/118 | 0 | 0 / 0 | 4.83 |
| `mkfifo` | 13/13 | 120/120 | 0 | 0 / 0 | 4.84 |
| `mknod` | 12/12 | 186/186 | 0 | 0 / 0 | 7.14 |
| `open` | 27/27 | 337/337 | 0 | 0 / 0 | 9.62 |
| `posix_fallocate` | 1/1 | 1/1 | 0 | 0 / 0 | 0.09 |
| `rename` | 25/25 | 4857/4857 | 0 | 0 / 0 | 51.08 |
| `rmdir` | 16/16 | 145/145 | 0 | 0 / 0 | 5.33 |
| `symlink` | 13/13 | 95/95 | 0 | 0 / 0 | 4.67 |
| `truncate` | 15/15 | 84/84 | 0 | 0 / 0 | 5.78 |
| `unlink` | 15/15 | 439/440 | 0 | 1 / 0 | 23.39 |
| `utimensat` | 10/10 | 122/122 | 0 | 0 / 0 | 2.97 |

### Divergences / Failures & Root Cause

- `chmod/12.t` (rc=1, failed=6/14): `["not ok 3 - tried '-u 65534 -g 65534 open pjdfstest_e7fcce9e9e8e852669da9edf07bc28eb O_WRONLY : write 0 x : fstat 0 mode', expected 0777, got EACCES", "not ok 4 - tried 'stat pjdfstest_e7fcce9e9e8e852669da9edf07bc28eb mode', expected 0777, got 04777", "not ok 7 - tried '-u 65534 -g 65534 open pjdfstest_e7fcce9e9e8e852669da9edf07bc28eb O_RDWR : write 0 x : fstat 0 mode', expected 0777, got EACCES"]`
- **Root Cause (`chmod/12.t`)**: When non-owner `uid=65534` writes to a `04777`/`02777`/`06777` file, Linux FUSE issues `FUSE_SETATTR(mode=0777)` to strip SUID/SGID (`file_remove_privs`). While standalone BrewFS FUSE (`src/fuse/mod.rs:3052`) permits non-owner SUID/SGID-only clearing via `mode_setattr_only_clears_suid_sgid()`, `WorkspaceMetaLayer::set_attr_checked` (`src/workspace/meta_layer/mod.rs:2725`, used in ACL-enabled overlay workspaces) rejects any non-owner `req.mode.is_some()` with `EPERM`, causing the kernel write to fail with `EACCES` and leaving the SUID/SGID bit intact. All other 237/238 test files across 17 POSIX syscall categories (8,764 pass + 28 Linux-expected TODO) pass 100%.

## Part 2: Sudden `kill -9` Preemption Recovery & Lease TTL Trade-off (`64` Concurrent Mounts, `N=3`)

| Lease TTL | Heartbeat (`TTL/3`) | Steady Heartbeat Redis (`ops/s`) | Per-Mount (`ops/s`) | Fenced Retries | `kill -9` -> Mount (`s`) | **`kill -9` -> Writable (`s`)** (`[min..max]`, CV%) | `kill -9` -> Byte-Verified (`s`) | Verify |
|---:|---:|---:|---:|---:|---:|---|---:|:---:|
| `5s` | `1667 ms` | **3086.01** (`[3062.56..3186.71]`) | 48.2190 | 24.0 | 5.79 | **5.84** (`[5.80..5.85]`, 0.4%) | 6.23 | PASS |
| `15s` | `5000 ms` | **1073.16** (`[1070.93..1140.16]`) | 16.7680 | 71.0 | 14.87 | **14.91** (`[14.87..14.92]`, 0.2%) | 15.27 | PASS |
| `60s` | `20000 ms` | **263.62** (`[256.92..265.85]`) | 4.1190 | 213.0 | 42.37 | **42.42** (`[42.36..42.44]`, 0.1%) | 42.80 | PASS |

