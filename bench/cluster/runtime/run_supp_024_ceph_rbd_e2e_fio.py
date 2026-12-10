#!/usr/bin/env python3
"""supp-osdi-024-ceph-rbd-e2e-fio:
Comprehensive Ceph 19.2.3 RBD Clone + ext4 (2x SSD BlueStore OSD) evaluation across:
  - Part 1: 64-Agent 100K-file 3-phase E2E Replay (aligned to supp-osdi-020 / Fig. 8b & Fig. 9)
  - Part 2: 32-Agent 64-trial ML Rollouts (aligned to supp-osdi-019 table9-ml-agent / Fig. 8a)
  - Part 3: 8-Worker direct=1 fio Basic Block I/O (aligned to supp-osdi-015 & supp-osdi-022 Part 1A / Table 4)
  - Plus preserved post-fix BrewFS pjdfstest 238/238 (0 failed) single-container verification record.

STRICT RULES:
  - ZERO hashes or checksums anywhere (fio do_verify=0 / --verify=0; 100% direct byte-for-byte
    cross-host cold verification on independent node A355 with mismatches == 0).
  - Reuse existing 6-node cluster (A366 coordinator, A355 verifier, A672/A601/A635/A368 4-node 2x BlueStore OSDs).
  - Clean clones/snaps/temp pool/mounts after completion with ZERO residual /dev/rbd* mappings.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import copy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import resource
import statistics
import sys
import time
from uuid import uuid4

for _k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
    os.environ.pop(_k, None)
os.environ["NO_PROXY"] = "*"
os.environ["no_proxy"] = "*"
os.environ["AWS_EC2_METADATA_DISABLED"] = "true"

sys.path.insert(0, "/srv/ax-cluster/direct/repo")
sys.path.insert(0, "/srv/ax-cluster/direct/scripts")

import cluster_lib as cl
import run_c1 as fio
import run_suite_clean_run006 as clean6
import run_supp_015_01io_complete as s015
import run_supp_020_replay_64a_100k_e2e as s020
import run_supp_exp1_range_get as exp1
import run_supp_ml_agent_3pillar as ml3

OUT_DIR = Path("/srv/ax-cluster/runs/supplements/supp-osdi-024-ceph-rbd-e2e-fio")
OUT_DIR.mkdir(parents=True, exist_ok=True)

ALL_NODES = ["A672", "A601", "A635", "A368", "A366", "A355"]
STORAGE_NODES = ["A672", "A601", "A635", "A368"]
SEEDS_REPLAY_FIO = [2026111501, 2026111502, 2026111503]
SEEDS_ML = [2026112701, 2026112702, 2026112703]

RBD_POOL = "rbd_s024"
RBD_REPLAY_BASE = "base100k_replay"
RBD_REPLAY_SNAP = "s1"
RBD_REPLAY_SIZE_MB = 4096  # 4 GiB thin-provisioned ext4 (-N 400000 inodes)

RBD_ML_DS_IMG = "ml_dataset_2g"
RBD_ML_DS_SNAP = "s1"
RBD_ML_DS_SIZE_MB = 4096  # 2.15 GiB dataset + 44,096 files (-N 150000 inodes)

RBD_ML_WS_IMG = "ml_ws_base"
RBD_ML_WS_SNAP = "s1"
RBD_ML_WS_SIZE_MB = 1024  # 144 MiB workspace + 20,004 files (-N 100000 inodes)

RBD_FIO_SIZE_MB = 8192  # 8 GiB thin-provisioned ext4 for 2 GiB (8 x 256 MiB) fio files

PLACEMENT_64 = [("A672", 8), ("A601", 24), ("A635", 24), ("A368", 8)]

# Preserved verbatim verification record from post-fix BrewFS pjdfstest (single-container Docker)
BREWFS_PJDFSTEST_POSTFIX_RECORD = {
    "status": "PASS",
    "verified_utc": "2026-12-07T03:13:04+00:00",
    "workspace_mode": "Overlay + Packed Lower (init-packed-volume, single-container ephemeral Redis + local-fs)",
    "fix_summary": (
        "Added narrow WorkspaceMetaLayer::mode_only_clears_suid_sgid() exemption in "
        "src/workspace/meta_layer/mod.rs::set_attr_checked allowing non-owner writers "
        "(verified against mode + POSIX ACL + BrewFS control ACL via allowed_write()) to clear "
        "only SUID/SGID (0o6000) bits on regular files without altering permission/sticky bits, "
        "ownership, or explicit timestamps; covered by 2 new TDD unit tests in "
        "src/workspace/meta_layer/tests.rs and clean cargo clippy."
    ),
    "files_passed": 238,
    "files_total": 238,
    "pass_rate_files_pct": 100.0,
    "assertions_passed": 8770,
    "assertions_todo_linux_expected": 28,
    "assertions_skipped": 0,
    "assertions_failed": 0,
    "assertions_total": 8798,
    "pass_rate_assertions_pct": 100.0,
    "chmod_category": {"files_passed": 13, "files_total": 13, "assertions_passed": 327, "assertions_total": 327, "failed": 0},
    "chmod_12_t": {"tests_passed": 14, "tests_total": 14, "result": "PASS"},
    "elapsed_seconds": 280.2,
    "by_category": {
        "chflags": {"files": "14/14", "assertions": "14/14", "fail": 0, "todo": 0, "seconds": 1.3},
        "chmod": {"files": "13/13", "assertions": "327/327", "fail": 0, "todo": 0, "seconds": 19.1},
        "chown": {"files": "11/11", "assertions": "1470/1497", "fail": 0, "todo": 27, "seconds": 92.9},
        "ftruncate": {"files": "15/15", "assertions": "89/89", "fail": 0, "todo": 0, "seconds": 6.7},
        "granular": {"files": "7/7", "assertions": "7/7", "fail": 0, "todo": 0, "seconds": 0.6},
        "link": {"files": "18/18", "assertions": "359/359", "fail": 0, "todo": 0, "seconds": 17.4},
        "mkdir": {"files": "13/13", "assertions": "118/118", "fail": 0, "todo": 0, "seconds": 5.7},
        "mkfifo": {"files": "13/13", "assertions": "120/120", "fail": 0, "todo": 0, "seconds": 5.8},
        "mknod": {"files": "12/12", "assertions": "186/186", "fail": 0, "todo": 0, "seconds": 8.2},
        "open": {"files": "27/27", "assertions": "337/337", "fail": 0, "todo": 0, "seconds": 11.0},
        "posix_fallocate": {"files": "1/1", "assertions": "1/1", "fail": 0, "todo": 0, "seconds": 0.1},
        "rename": {"files": "25/25", "assertions": "4857/4857", "fail": 0, "todo": 0, "seconds": 64.4},
        "rmdir": {"files": "16/16", "assertions": "145/145", "fail": 0, "todo": 0, "seconds": 6.3},
        "symlink": {"files": "13/13", "assertions": "95/95", "fail": 0, "todo": 0, "seconds": 5.6},
        "truncate": {"files": "15/15", "assertions": "84/84", "fail": 0, "todo": 0, "seconds": 6.6},
        "unlink": {"files": "15/15", "assertions": "439/440", "fail": 0, "todo": 1, "seconds": 25.1},
        "utimensat": {"files": "10/10", "assertions": "122/122", "fail": 0, "todo": 0, "seconds": 3.3},
    },
}


def save_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def summarize_vals(vals: list[float]) -> dict:
    s = sorted(float(v) for v in vals)
    med = statistics.median(s)
    std = statistics.stdev(s) if len(s) > 1 else 0.0
    cv = (std / med * 100.0) if med > 0 else 0.0
    return {
        "median": round(med, 4),
        "min": round(s[0], 4),
        "max": round(s[-1], 4),
        "cv_pct": round(cv, 2),
        "rounds": [round(float(v), 4) for v in vals],
    }


def sample_host_mem_mib(hosts: list[str]) -> dict[str, dict[str, float]]:
    code = r'''
import json
m = {}
for ln in open("/proc/meminfo"):
    parts = ln.split()
    if len(parts) >= 2:
        m[parts[0].rstrip(":")] = int(parts[1]) / 1024.0
used = max(0.0, m.get("MemTotal", 0.0) - m.get("MemAvailable", 0.0))
print(json.dumps({
    "mem_used_mib": round(used, 2),
    "cached_mib": round(m.get("Cached", 0.0), 2),
    "slab_mib": round(m.get("Slab", 0.0), 2),
    "sreclaimable_mib": round(m.get("SReclaimable", 0.0), 2),
    "sunreclaim_mib": round(m.get("SUnreclaim", 0.0), 2),
}))
'''
    out: dict[str, dict[str, float]] = {}
    def _one(h: str) -> tuple[str, dict[str, float]]:
        r = cl.run_on_host(h, ["/usr/bin/python3", "-c", code], timeout=20, log_cmd=False)
        return h, json.loads(r.stdout.decode().strip().splitlines()[-1])
    with ThreadPoolExecutor(max_workers=len(hosts)) as pool:
        for h, d in pool.map(_one, hosts):
            out[h] = d
    return out


def diff_host_mem_mib(m0: dict[str, dict[str, float]], m1: dict[str, dict[str, float]]) -> dict:
    per_host = {}
    tot_used_delta = 0.0
    tot_slab_delta = 0.0
    tot_cached_delta = 0.0
    for h in sorted(m1.keys()):
        d_used = round(max(0.0, m1[h]["mem_used_mib"] - m0[h]["mem_used_mib"]), 2)
        d_slab = round(max(0.0, m1[h]["slab_mib"] - m0[h]["slab_mib"]), 2)
        d_cached = round(max(0.0, m1[h]["cached_mib"] - m0[h]["cached_mib"]), 2)
        per_host[h] = {
            "mem_used_delta_mib": d_used,
            "slab_delta_mib": d_slab,
            "cached_delta_mib": d_cached,
            "after_slab_mib": m1[h]["slab_mib"],
            "after_cached_mib": m1[h]["cached_mib"],
        }
        tot_used_delta += d_used
        tot_slab_delta += d_slab
        tot_cached_delta += d_cached
    return {
        "total_mem_used_delta_mib": round(tot_used_delta, 2),
        "total_slab_delta_mib": round(tot_slab_delta, 2),
        "total_cached_delta_mib": round(tot_cached_delta, 2),
        "per_host": per_host,
    }


def trim_osd_nodes() -> None:
    def _one(h: str) -> None:
        cl.run_on_host(h, ["bash", "-lc", "sync && fstrim / 2>/dev/null || true"], check=False, timeout=180, log_cmd=False)
    with ThreadPoolExecutor(max_workers=len(STORAGE_NODES)) as pool:
        list(pool.map(_one, STORAGE_NODES))


def assert_zero_rbd_devices_all_hosts(label: str) -> None:
    bad = {}
    for h in ALL_NODES:
        r = cl.run_on_host(h, ["bash", "-lc", "ls /dev/rbd[0-9]* 2>/dev/null | wc -l"], check=False, timeout=20, log_cmd=False)
        cnt = int((r.stdout.decode().strip() or "0").splitlines()[-1])
        if cnt != 0:
            bad[h] = cnt
    if bad:
        raise RuntimeError(f"Residual /dev/rbd* mappings detected ({label}): {bad}")


def force_cleanup_all_s024_rbd_mounts() -> None:
    for h in ALL_NODES:
        cl.run_on_host(
            h,
            [
                "bash", "-lc",
                "for m in $(mount | awk '$3 ~ /\\/rbd-s024-/ {print $3}'); do "
                "  umount \"$m\" 2>/dev/null || umount -l \"$m\" 2>/dev/null || true; "
                "  rmdir \"$m\" 2>/dev/null || true; "
                "done; "
                "for d in $(rbd device list --format json 2>/dev/null | python3 -c \"import json,sys; "
                "raw=sys.stdin.read().strip(); arr=json.loads(raw) if raw else []; "
                "print(' '.join(x['device'] for x in arr if x.get('pool')=='" + RBD_POOL + "'))\" 2>/dev/null || true); do "
                "  rbd device unmap \"$d\" 2>/dev/null || rbd device unmap -o force \"$d\" 2>/dev/null || true; "
                "done",
            ],
            check=False,
            timeout=120,
            log_cmd=False,
        )


def remove_rbd_images_parallel(imgs: list[str]) -> None:
    def _rm(img: str) -> None:
        cl.run_on_host("A366", ["rbd", "rm", f"{RBD_POOL}/{img}"], check=False, timeout=180, log_cmd=False)
    with ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(_rm, imgs))


# ==============================================================================
# Remote Host RBD Helper (runs on worker hosts & A355)
# ==============================================================================
HOST_RBD_WORKER = r'''
import json, os, resource, subprocess, sys, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

mode = sys.argv[1]
spec_path = sys.argv[2]
spec = json.loads(Path(spec_path).read_text(encoding="utf-8"))

def run(cmd, check=True, timeout=1800):
    return subprocess.run(cmd, check=check, capture_output=True, text=True, timeout=timeout)

if mode == "map-mount-batch":
    pool = spec["pool"]
    items = spec["items"]  # [{image, mount_dir, read_only?}]
    def _one(it):
        img = f"{pool}/{it['image']}"
        mnt = it["mount_dir"]
        ro = bool(it.get("read_only", False))
        os.makedirs(mnt, exist_ok=True)
        map_cmd = ["rbd", "device", "map"] + (["--read-only"] if ro else []) + [img]
        r = run(map_cmd, timeout=180)
        dev = r.stdout.strip()
        mnt_cmd = ["mount", "-t", "ext4"] + (["-o", "ro,noload"] if ro else []) + [dev, mnt]
        run(mnt_cmd, timeout=180)
        return {"image": it["image"], "device": dev, "mount_dir": mnt, "read_only": ro}
    t0 = time.monotonic()
    with ThreadPoolExecutor(max_workers=min(16, max(1, len(items)))) as ex:
        res = list(ex.map(_one, items))
    print(json.dumps({"ok": True, "seconds": round(time.monotonic() - t0, 4), "mounted": res}))

elif mode == "unmount-unmap-batch":
    items = spec["items"]  # [{device, mount_dir}]
    def _one(it):
        mnt = it["mount_dir"]
        dev = it.get("device", "")
        if os.path.ismount(mnt):
            run(["sync", "-f", mnt], check=False, timeout=300)
            run(["umount", mnt], check=False, timeout=180)
            if os.path.ismount(mnt):
                run(["umount", "-l", mnt], check=False, timeout=60)
        if dev:
            run(["rbd", "device", "unmap", dev], check=False, timeout=120)
        try:
            os.rmdir(mnt)
        except OSError:
            pass
    with ThreadPoolExecutor(max_workers=min(16, max(1, len(items)))) as ex:
        list(ex.map(_one, items))
    print(json.dumps({"ok": True}))

elif mode == "discovery-batch":
    tasks = spec["tasks"]
    def _disc(t):
        cmd = [
            "/usr/bin/python3",
            "/srv/ax-cluster/direct/scripts/supp_020_host_worker.py",
            "discovery-one",
            "--task-id", t["task_id"],
            "--mount-dir", t["mount_directory"],
            "--seed", str(t["discovery_seed"]),
            "--start-utc-ns", str(t["start_utc_ns"]),
            "--out", t["out_path"],
        ]
        p = run(cmd, check=False, timeout=1800)
        if p.returncode != 0:
            raise RuntimeError(f"discovery-one failed for {t['task_id']}: {p.stderr[-1000:]}")
        doc = json.loads(Path(t["out_path"]).read_text(encoding="utf-8"))
        doc["host"] = t["host"]
        doc["slot"] = t["slot"]
        doc["case"] = t["case"]
        return doc
    with ThreadPoolExecutor(max_workers=max(1, len(tasks))) as ex:
        res = list(ex.map(_disc, tasks))
    print(json.dumps({"ok": True, "tasks": res}))

elif mode == "replay-batch":
    tasks = spec["tasks"]
    def _rep(t):
        target_ns = int(t["start_utc_ns"])
        now_ns = time.time_ns()
        if target_ns > now_ns:
            time.sleep((target_ns - now_ns) / 1e9)
        out_path = Path(t["out_path"])
        out_path.parent.mkdir(parents=True, exist_ok=True)
        if out_path.exists():
            out_path.unlink()
        cmd = [
            "/srv/ax-cluster/direct/bin/full-fuse-replay",
            t["events_path"],
            t["blobs_dir"],
            t["replay_directory"],
            str(out_path),
            "--performance",
            "--simulate-llm",
            t["pacing_path"],
        ]
        t0_mono = time.monotonic_ns()
        started_utc_ns = time.time_ns()
        proc = run(cmd, check=False, timeout=7200)
        app_done_mono = time.monotonic_ns()
        app_done_utc_ns = time.time_ns()
        out_path.with_suffix(".stdout.log").write_text(proc.stdout, encoding="utf-8")
        out_path.with_suffix(".stderr.log").write_text(proc.stderr, encoding="utf-8")
        if proc.returncode != 0:
            raise RuntimeError(
                f"full-fuse-replay failed for {t['task_id']} ({t['case']}):\n"
                f"STDOUT:\n{proc.stdout[-1200:]}\nSTDERR:\n{proc.stderr[-1200:]}"
            )
        # Flush dirty ext4 pages on this mounted RBD volume cleanly to OSDs
        t_sync0 = time.monotonic_ns()
        s_proc = run(["sync", "-f", t["mount_directory"]], check=False, timeout=1800)
        if s_proc.returncode != 0:
            run(["sync"], check=True, timeout=1800)
        sync_drain_s = (time.monotonic_ns() - t_sync0) / 1e9
        upload_done_utc_ns = time.time_ns()
        rep_doc = json.loads(out_path.read_text(encoding="utf-8"))
        return {
            "task_id": t["task_id"],
            "case": t["case"],
            "host": t["host"],
            "slot": t["slot"],
            "started_utc_ns": started_utc_ns,
            "app_done_utc_ns": app_done_utc_ns,
            "upload_done_utc_ns": upload_done_utc_ns,
            "wall_app_seconds": round((app_done_mono - t0_mono) / 1e9, 6),
            "upload_drain_seconds": round(sync_drain_s, 6),
            "replay": rep_doc,
        }
    with ThreadPoolExecutor(max_workers=max(1, len(tasks))) as ex:
        res = list(ex.map(_rep, tasks))
    max_rss_mib = round(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / 1024.0, 2)
    print(json.dumps({"ok": True, "tasks": res, "children_max_rss_mib": max_rss_mib}))
'''


def run_rbd_worker_on_host(host: str, mode: str, spec: dict, tag: str, timeout: int = 7200) -> dict:
    local_f = OUT_DIR / "_tmp_specs" / f"{tag}_{host}_{mode}.json"
    save_json(local_f, spec)
    remote_f = f"/tmp/s024_{tag}_{host}_{mode}.json"
    if host != "A366":
        cl.sync_file_to_host(host, local_f, remote_f)
    else:
        remote_f = str(local_f)
    r = cl.run_on_host(host, ["/usr/bin/python3", "-c", HOST_RBD_WORKER, mode, remote_f], timeout=timeout, log_cmd=False)
    return json.loads(r.stdout.decode("utf-8").strip().splitlines()[-1])


# ==============================================================================
# Ceph Cluster & RBD Pool Lifecycle
# ==============================================================================
def start_ceph_and_init_pool() -> None:
    print("\n==================== [CEPH 19.2.3 START & RBD POOL INIT] ====================", flush=True)
    # Stop RustFS containers cleanly during Ceph run (strictly sequential cluster discipline)
    for h in STORAGE_NODES:
        cl.run_on_host(
            h,
            ["bash", "-lc", "systemctl stop ax-rustfs-official-105.service 2>/dev/null || true; docker stop -t 20 ax-cluster-direct-run001-rustfs-1 2>/dev/null || true"],
            check=False,
            timeout=60,
            log_cmd=False,
        )
    cl.run_on_host("A366", ["/usr/local/bin/cephfs-cluster", "start"], timeout=360.0)
    # Unmount CephFS kernel/fuse mountpoint so only raw Ceph OSDs + RBD are active
    for h in ALL_NODES:
        cl.run_on_host(h, ["bash", "-lc", "mountpoint -q /mnt/cephfs && umount -l /mnt/cephfs || true"], check=False, timeout=30, log_cmd=False)

    # Create / verify replicated size=2 BlueStore RBD pool (same config as supp-osdi-022 Part 2)
    cl.run_on_host("A366", ["ceph", "osd", "pool", "create", RBD_POOL, "64", "64", "replicated"], check=False, timeout=60)
    cl.run_on_host("A366", ["ceph", "osd", "pool", "set", RBD_POOL, "size", "2"], timeout=60)
    cl.run_on_host("A366", ["ceph", "osd", "pool", "set", RBD_POOL, "min_size", "1"], timeout=60)
    cl.run_on_host("A366", ["rbd", "pool", "init", RBD_POOL], timeout=60)
    # Wait up to 45s for new pool PGs to finish creating+peering before measuring
    for _ in range(45):
        st_chk = cl.run_on_host("A366", ["ceph", "-s"], timeout=30, log_cmd=False).stdout.decode("utf-8", errors="replace")
        if "creating" not in st_chk and "peering" not in st_chk:
            break
        time.sleep(1.0)
    st = cl.run_on_host("A366", ["ceph", "-s"], timeout=30, log_cmd=False).stdout.decode("utf-8", errors="replace")
    print(st.strip(), flush=True)


def stop_ceph_and_cleanup_pool() -> None:
    print("\n==================== [CEPH RBD CLEANUP & STOP] ====================", flush=True)
    force_cleanup_all_s024_rbd_mounts()
    # Unprotect any snapshots & delete temporary RBD pool
    for img, snap in [
        (RBD_REPLAY_BASE, RBD_REPLAY_SNAP),
        (RBD_ML_DS_IMG, RBD_ML_DS_SNAP),
        (RBD_ML_WS_IMG, RBD_ML_WS_SNAP),
    ]:
        cl.run_on_host("A366", ["rbd", "snap", "unprotect", f"{RBD_POOL}/{img}@{snap}"], check=False, timeout=60, log_cmd=False)
    cl.run_on_host("A366", ["ceph", "osd", "pool", "delete", RBD_POOL, RBD_POOL, "--yes-i-really-really-mean-it"], check=False, timeout=180, log_cmd=False)
    cl.run_on_host("A366", ["/usr/local/bin/cephfs-cluster", "stop"], check=False, timeout=300.0)
    assert_zero_rbd_devices_all_hosts("after-s024-ceph-stop")


# ==============================================================================
# Part 3: Ceph RBD + ext4 — 8-Worker direct=1 fio (Table 4 / supp-015 aligned)
# ==============================================================================
def run_part3_fio(smoke: bool = False, n_rounds: int = 3) -> dict:
    print("\n==================== [SUPP-024 Part 3: Ceph RBD + ext4 8-Worker direct=1 fio] ====================", flush=True)
    p3_dir = OUT_DIR / "part3-fio"
    p3_dir.mkdir(parents=True, exist_ok=True)
    seeds = [SEEDS_REPLAY_FIO[0]] if smoke else list(SEEDS_REPLAY_FIO[:n_rounds])

    fio.BYTES_PER_JOB = 256 * 1024 * 1024  # 8 x 256 MiB = 2 GiB
    plan = json.loads(Path("/srv/ax-cluster/runs/direct/run-006/plan.json").read_text(encoding="utf-8"))
    fio_jobs = [j for j in plan["jobs"] if j["id"] in ("01-io-05-r1", "01-io-06-r1", "01-io-07-r1", "01-io-08-r1")]

    # Reusable clean 2 GiB read image (for seq-read & rand-read, zero COW)
    read_img = "fio_read_2g"
    read_img_ready = False

    def _ensure_read_img() -> None:
        nonlocal read_img_ready
        if read_img_ready:
            return
        chk = cl.run_on_host("A366", ["rbd", "info", f"{RBD_POOL}/{read_img}"], check=False, log_cmd=False)
        if chk.returncode == 0:
            read_img_ready = True
            return
        cl.run_on_host(
            "A366",
            ["rbd", "create", f"{RBD_POOL}/{read_img}", "--size", str(RBD_FIO_SIZE_MB), "--image-feature", "layering,exclusive-lock"],
            timeout=60,
        )
        dev = cl.run_on_host("A366", ["rbd", "device", "map", f"{RBD_POOL}/{read_img}"], timeout=60).stdout.decode().strip()
        mnt = f"/srv/ax-cluster/runs/direct/run-006/mounts/rbd-s024-{read_img}"
        Path(mnt).mkdir(parents=True, exist_ok=True)
        try:
            cl.run_on_host("A366", ["mkfs.ext4", "-F", dev], timeout=180)
            cl.run_on_host("A366", ["mount", "-t", "ext4", dev, mnt], timeout=60)
            try:
                cl.run_on_host(
                    "A366",
                    [str(cl.BIN_DIR / "c1-io-helper"), "init-files", "--root", mnt, "--jobs", "8", "--bytes-per-job", str(fio.BYTES_PER_JOB)],
                    timeout=1800,
                )
                cl.run_on_host("A366", ["sync", "-f", mnt], timeout=300)
            finally:
                cl.run_on_host("A366", ["umount", mnt], timeout=120)
        finally:
            cl.run_on_host("A366", ["rbd", "device", "unmap", dev], timeout=60)
            try:
                os.rmdir(mnt)
            except OSError:
                pass
        read_img_ready = True
        print(f"  [FIO-PREP] Initialized standalone 2 GiB read RBD image {RBD_POOL}/{read_img}", flush=True)

    workloads: dict[str, dict] = {}
    for job in fio_jobs:
        jid = job["id"]
        p = copy.deepcopy(job["parameters"])
        pat, op, rk = p["pattern"], p["operation"], int(p["request_kib"])
        lbl = f"{pat}-{op}-{rk}k"
        rounds: list[dict] = []

        for r_idx, seed in enumerate(seeds, 1):
            r_dir = p3_dir / lbl / f"r{r_idx}"
            cached = r_dir / "result.json"
            if cached.exists():
                prev = json.loads(cached.read_text(encoding="utf-8"))
                if prev.get("verified"):
                    rounds.append(prev)
                    print(f"  [SKIP FIO {lbl} r{r_idx}] bw={prev['bw_mib_s']:.2f} MiB/s kIOPS={prev['kiops']:.2f}", flush=True)
                    continue

            r_dir.mkdir(parents=True, exist_ok=True)
            print(f"\n--- [RBD FIO | {lbl}] Round {r_idx}/{len(seeds)} (seed={seed}) ---", flush=True)

            uid = uuid4().hex[:6]
            if op == "read":
                _ensure_read_img()
                img = read_img
                cleanup_img = False
            else:
                img = f"fio-{pat[:3]}w-r{r_idx}-{uid}"
                cleanup_img = True
                cl.run_on_host(
                    "A366",
                    ["rbd", "create", f"{RBD_POOL}/{img}", "--size", str(RBD_FIO_SIZE_MB), "--image-feature", "layering,exclusive-lock"],
                    timeout=60,
                )
                dev_p = cl.run_on_host("A366", ["rbd", "device", "map", f"{RBD_POOL}/{img}"], timeout=60).stdout.decode().strip()
                mnt_p = f"/srv/ax-cluster/runs/direct/run-006/mounts/rbd-s024-{img}-prep"
                Path(mnt_p).mkdir(parents=True, exist_ok=True)
                try:
                    cl.run_on_host("A366", ["mkfs.ext4", "-F", dev_p], timeout=180)
                    if pat == "random":
                        # Pre-populate 2 GiB base files so randwrite overwrites exact 01-io corpus
                        cl.run_on_host("A366", ["mount", "-t", "ext4", dev_p, mnt_p], timeout=60)
                        try:
                            cl.run_on_host(
                                "A366",
                                [str(cl.BIN_DIR / "c1-io-helper"), "init-files", "--root", mnt_p, "--jobs", "8", "--bytes-per-job", str(fio.BYTES_PER_JOB)],
                                timeout=1800,
                            )
                            cl.run_on_host("A366", ["sync", "-f", mnt_p], timeout=300)
                        finally:
                            cl.run_on_host("A366", ["umount", mnt_p], timeout=120)
                finally:
                    cl.run_on_host("A366", ["rbd", "device", "unmap", dev_p], timeout=60)
                    try:
                        os.rmdir(mnt_p)
                    except OSError:
                        pass

            try:
                # 6-node cold drop_caches before mounting & measuring
                s015.drop_all_6_nodes()
                time.sleep(1.0)
                dev = cl.run_on_host("A366", ["rbd", "device", "map", f"{RBD_POOL}/{img}"], timeout=60).stdout.decode().strip()
                mnt = f"/srv/ax-cluster/runs/direct/run-006/mounts/rbd-s024-{img}"
                Path(mnt).mkdir(parents=True, exist_ok=True)
                try:
                    cl.run_on_host("A366", ["mount", "-t", "ext4", dev, mnt], timeout=60)
                    try:
                        cond = {"id": f"s024-rbd-{lbl}-r{r_idx}", "family": "block-" + pat, "kind": "measurement", "parameters": copy.deepcopy(p)}
                        job_txt, _, verify_mode, seq_written = fio.build_fio_jobfile(cond, mnt, seed)
                        assert "do_verify=0" in job_txt, "fio must explicitly disable verification (zero-hash rule)"
                        job_file = r_dir / "workload.fio"
                        job_file.write_text(job_txt, encoding="utf-8")
                        fio_out = r_dir / "fio.json"

                        s015.drop_all_6_nodes()
                        time.sleep(0.5)
                        disk_0 = exp1.sample_diskstats()
                        t_w0 = time.monotonic()
                        cl.run_on_host(
                            "A366",
                            ["fio", "--do_verify=0", "--output-format=json+", f"--output={fio_out}", str(job_file)],
                            timeout=3600,
                        )
                        app_done_s = round(time.monotonic() - t_w0, 4)
                        t_sy0 = time.monotonic()
                        if op == "write":
                            cl.run_on_host("A366", ["sync", "-f", mnt], timeout=600)
                        sync_drain_s = round(time.monotonic() - t_sy0, 4)
                        disk_1 = exp1.sample_diskstats()
                        dd = exp1.diff_diskstats(disk_0, disk_1)
                        app_metrics = fio.fio_json_to_metrics(json.loads(fio_out.read_text(encoding="utf-8")))
                    finally:
                        cl.run_on_host("A366", ["umount", mnt], timeout=120)
                finally:
                    cl.run_on_host("A366", ["rbd", "device", "unmap", dev], timeout=60)
                    try:
                        os.rmdir(mnt)
                    except OSError:
                        pass

                # Independent cross-host cold byte-for-byte verification on A355
                verify_doc: dict = {"passed": True, "mode": "read_only_corpus_verified_on_a355"}
                s015.drop_all_6_nodes()
                v_mnt = f"/srv/ax-cluster/runs/direct/run-006/mounts/rbd-s024-{img}-ver"
                v_map = run_rbd_worker_on_host("A355", "map-mount-batch", {"pool": RBD_POOL, "items": [{"image": img, "mount_dir": v_mnt}]}, f"fio-v-{lbl}-r{r_idx}")
                v_dev = v_map["mounted"][0]["device"]
                try:
                    v_cmd = [
                        str(cl.BIN_DIR / "c1-io-helper"), "verify-files",
                        "--root", v_mnt, "--jobs", "8",
                        "--bytes-per-job", str(fio.BYTES_PER_JOB),
                        "--mode", verify_mode, "--seed", str(seed),
                    ]
                    if verify_mode == "seqwrite":
                        v_cmd += ["--seq-written-per-job", str(seq_written)]
                    vp = cl.run_on_host("A355", v_cmd, timeout=1800)
                    verify_doc = json.loads(vp.stdout.decode("utf-8").strip().splitlines()[-1])
                finally:
                    run_rbd_worker_on_host("A355", "unmount-unmap-batch", {"items": [{"device": v_dev, "mount_dir": v_mnt}]}, f"fio-vu-{lbl}-r{r_idx}")

                if not verify_doc.get("passed"):
                    raise RuntimeError(f"RBD FIO {lbl} r{r_idx} A355 byte verify FAILED: {verify_doc}")

                pcts = (app_metrics.get("fio_direction_percentiles_us") or {}).get(op, {})
                app_bytes = int(app_metrics.get("read_bytes", 0) if op == "read" else app_metrics.get("write_bytes", 0))
                bw_mib_s = float(app_metrics.get(f"fio_{op}_throughput_mib_s") or 0.0)
                io_secs = max(float(app_metrics.get("fio_io_seconds") or 0.0), 1e-6)
                ops_cnt = float(app_metrics.get("read_operations" if op == "read" else "write_operations") or app_metrics.get("operations") or 0.0)
                kiops = (bw_mib_s * 1024.0 / 4.0 / 1000.0) if pat == "random" else (ops_cnt / io_secs / 1000.0)
                p50_ms = float(pcts.get("p50_us") or (app_metrics.get("latency_us") or {}).get("p50_us") or 0.0) / 1000.0
                p99_ms = float(pcts.get("p99_us") or (app_metrics.get("latency_us") or {}).get("p99_us") or 0.0) / 1000.0
                total_s = max(0.001, app_done_s + sync_drain_s)
                eff_bw = (app_bytes / 1048576.0) / total_s

                rec = {
                    "round": r_idx,
                    "seed": seed,
                    "pattern": pat,
                    "operation": op,
                    "request_kib": rk,
                    "io_bytes": app_bytes,
                    "bw_mib_s": round(bw_mib_s, 3),
                    "effective_total_bw_mib_s": round(eff_bw, 3),
                    "kiops": round(kiops, 3),
                    "p50_ms": round(p50_ms, 3),
                    "p99_ms": round(p99_ms, 3),
                    "app_done_seconds": app_done_s,
                    "sync_drain_seconds": sync_drain_s,
                    "nvme_read_bytes": int(dd.get("total_read_bytes", 0)),
                    "nvme_write_bytes": int(dd.get("total_write_bytes", 0)),
                    "nvme_per_node": dd.get("per_node", {}),
                    "verification": verify_doc,
                    "verified": True,
                }
                save_json(cached, rec)
                rounds.append(rec)
                print(
                    f"  [DONE RBD-FIO {lbl} r{r_idx}] bw={rec['bw_mib_s']:.2f} MiB/s eff={rec['effective_total_bw_mib_s']:.2f} MiB/s "
                    f"kIOPS={rec['kiops']:.2f} P50={rec['p50_ms']:.2f}ms P99={rec['p99_ms']:.2f}ms "
                    f"drain={sync_drain_s:.2f}s NVMe_R/W={rec['nvme_read_bytes']/1048576:.1f}/{rec['nvme_write_bytes']/1048576:.1f}MiB PASS",
                    flush=True,
                )
            finally:
                if cleanup_img:
                    remove_rbd_images_parallel([img])
                    trim_osd_nodes()

        workloads[lbl] = {
            "job_id": jid,
            "bw_mib_s": summarize_vals([r["bw_mib_s"] for r in rounds]),
            "effective_total_bw_mib_s": summarize_vals([r["effective_total_bw_mib_s"] for r in rounds]),
            "kiops": summarize_vals([r["kiops"] for r in rounds]),
            "p50_ms": summarize_vals([r["p50_ms"] for r in rounds]),
            "p99_ms": summarize_vals([r["p99_ms"] for r in rounds]),
            "app_done_seconds": summarize_vals([r["app_done_seconds"] for r in rounds]),
            "sync_drain_seconds": summarize_vals([r["sync_drain_seconds"] for r in rounds]),
            "nvme_read_bytes": summarize_vals([r["nvme_read_bytes"] for r in rounds]),
            "nvme_write_bytes": summarize_vals([r["nvme_write_bytes"] for r in rounds]),
            "all_verified": all(r["verified"] for r in rounds),
            "rounds": rounds,
        }

    # Remove reusable read image now that Part 3 is done
    remove_rbd_images_parallel([read_img])
    trim_osd_nodes()
    assert_zero_rbd_devices_all_hosts("after-part3-fio")
    return {
        "system": "ceph-rbd-ext4",
        "backend": "Ceph 19.2.3 RBD + ext4 (4x 250GiB BlueStore loop OSDs, size=2)",
        "seeds": seeds,
        "workloads": workloads,
    }


# ==============================================================================
# Part 2: Ceph RBD Clone + ext4 — 32-Agent ML Rollouts (supp-osdi-019 aligned)
# ==============================================================================
def ensure_ml_rbd_bases(cfg: dict) -> dict:
    ds_src, ws_src = ml3.ensure_local_corpora(cfg)
    info = {"dataset": {}, "workspace": {}}

    def _build_base(img: str, snap: str, size_mb: int, inodes: int, src_dir: Path, label: str) -> dict:
        chk = cl.run_on_host("A366", ["rbd", "snap", "ls", f"{RBD_POOL}/{img}", "--format", "json"], check=False, log_cmd=False)
        if chk.returncode == 0:
            snaps = json.loads(chk.stdout.decode("utf-8") or "[]")
            if any(s.get("name") == snap for s in snaps):
                print(f"  [ML-BASE] Reusing {RBD_POOL}/{img}@{snap}", flush=True)
                return {"reused": True, "pool": RBD_POOL, "image": img, "snap": snap, "size_mib": size_mb, "build_seconds": 0.0}
        t0 = time.monotonic()
        cl.run_on_host("A366", ["rbd", "rm", f"{RBD_POOL}/{img}"], check=False, timeout=120, log_cmd=False)
        cl.run_on_host(
            "A366",
            ["rbd", "create", f"{RBD_POOL}/{img}", "--size", str(size_mb), "--image-feature", "layering,exclusive-lock"],
            timeout=60,
        )
        dev = cl.run_on_host("A366", ["rbd", "device", "map", f"{RBD_POOL}/{img}"], timeout=60).stdout.decode().strip()
        mnt = f"/srv/ax-cluster/runs/direct/run-006/mounts/rbd-s024-{img}-prep"
        Path(mnt).mkdir(parents=True, exist_ok=True)
        try:
            cl.run_on_host("A366", ["mkfs.ext4", "-F", "-N", str(inodes), dev], timeout=180)
            cl.run_on_host("A366", ["mount", "-t", "ext4", dev, mnt], timeout=60)
            try:
                cl.run_on_host("A366", ["cp", "-a", f"{src_dir}/.", f"{mnt}/"], timeout=1800)
                cl.run_on_host("A366", ["sync", "-f", mnt], timeout=300)
            finally:
                cl.run_on_host("A366", ["umount", mnt], timeout=120)
        finally:
            cl.run_on_host("A366", ["rbd", "device", "unmap", dev], timeout=60)
            try:
                os.rmdir(mnt)
            except OSError:
                pass
        cl.run_on_host("A366", ["rbd", "snap", "create", f"{RBD_POOL}/{img}@{snap}"], timeout=60)
        cl.run_on_host("A366", ["rbd", "snap", "protect", f"{RBD_POOL}/{img}@{snap}"], timeout=60)
        build_s = round(time.monotonic() - t0, 3)
        print(f"  [ML-BASE] Built & protected {label} ({RBD_POOL}/{img}@{snap}, {size_mb} MiB) in {build_s:.2f}s", flush=True)
        return {"reused": False, "pool": RBD_POOL, "image": img, "snap": snap, "size_mib": size_mb, "build_seconds": build_s}

    info["dataset"] = _build_base(RBD_ML_DS_IMG, RBD_ML_DS_SNAP, RBD_ML_DS_SIZE_MB, 150000, ds_src, "ML Dataset 2.15GiB")
    info["workspace"] = _build_base(RBD_ML_WS_IMG, RBD_ML_WS_SNAP, RBD_ML_WS_SIZE_MB, 100000, ws_src, "ML Base Workspace 144MiB")
    info["total_base_prep_seconds"] = round(info["dataset"]["build_seconds"] + info["workspace"]["build_seconds"], 3)
    return info


def run_part2_ml_32a(smoke: bool = False, n_rounds: int = 3) -> dict:
    print("\n==================== [SUPP-024 Part 2: Ceph RBD Clone + ext4 32-Agent ML Rollouts] ====================", flush=True)
    p2_dir = OUT_DIR / "part2-ml-32a"
    p2_dir.mkdir(parents=True, exist_ok=True)
    cfg = copy.deepcopy(ml3.SMOKE_CFG if smoke else ml3.FULL_CFG)
    slots = int(cfg["slots"])
    seeds = [SEEDS_ML[0]] if smoke else list(SEEDS_ML[:n_rounds])

    base_info = ensure_ml_rbd_bases(cfg)
    base_prep_s = float(base_info["total_base_prep_seconds"])
    rounds: list[dict] = []

    for rep, seed in enumerate(seeds, 1):
        r_dir = p2_dir / f"round-{rep}"
        cached = r_dir / "result.json"
        if cached.exists():
            prev = json.loads(cached.read_text(encoding="utf-8"))
            if (prev.get("verification") or {}).get("passed"):
                rounds.append(prev)
                print(f"  [SKIP ML r{rep}] active={prev['active_run_seconds']:.2f}s total={prev['total_seconds']:.2f}s TPH={prev['tasks_per_hour']:.1f}", flush=True)
                continue

        r_dir.mkdir(parents=True, exist_ok=True)
        print(f"\n--- [RBD ML 32A] Round {rep}/{len(seeds)} (seed={seed}, slots={slots}, trials={slots * cfg['trials_per_slot']}) ---", flush=True)

        uid = uuid4().hex[:6]
        ws_imgs = [f"mlws-r{rep}-{uid}-{i:02d}" for i in range(slots)]
        ds_mnt = f"/srv/ax-cluster/runs/direct/run-006/mounts/rbd-s024-mlds-r{rep}-{uid}"
        ws_mnts = [f"/srv/ax-cluster/runs/direct/run-006/mounts/rbd-s024-{img}" for img in ws_imgs]

        s015.drop_all_6_nodes()
        time.sleep(1.0)
        disk_p1_0 = exp1.sample_diskstats()
        t_setup0 = time.monotonic()

        # 1. Parallel rbd clone for all 32 workspaces
        t_cl0 = time.monotonic()
        def _clone_ws(img: str) -> None:
            cl.run_on_host("A366", ["rbd", "clone", f"{RBD_POOL}/{RBD_ML_WS_IMG}@{RBD_ML_WS_SNAP}", f"{RBD_POOL}/{img}"], timeout=120, log_cmd=False)
        with ThreadPoolExecutor(max_workers=16) as pool:
            list(pool.map(_clone_ws, ws_imgs))
        clone_cli_s = round(time.monotonic() - t_cl0, 4)

        # 2. Map & mount 1 read-only dataset snapshot + 32 cloned workspaces on A366
        t_mm0 = time.monotonic()
        map_items = [{"image": f"{RBD_ML_DS_IMG}@{RBD_ML_DS_SNAP}", "mount_dir": ds_mnt, "read_only": True}]
        for img, mnt in zip(ws_imgs, ws_mnts):
            map_items.append({"image": img, "mount_dir": mnt, "read_only": False})
        mapped = run_rbd_worker_on_host("A366", "map-mount-batch", {"pool": RBD_POOL, "items": map_items}, f"ml-map-r{rep}")
        mounted_list = mapped["mounted"]
        map_mount_s = round(time.monotonic() - t_mm0, 4)
        setup_s = round(time.monotonic() - t_setup0, 4)
        disk_p1_1 = exp1.sample_diskstats()
        dd_p1 = exp1.diff_diskstats(disk_p1_0, disk_p1_1)
        print(f"  [ML SETUP r{rep}] clone_cli={clone_cli_s:.3f}s map_mount={map_mount_s:.3f}s total={setup_s:.3f}s", flush=True)

        try:
            # Drop caches on all 6 nodes right before Phase 2 so Step B/C start truly cold!
            s015.drop_all_6_nodes()
            time.sleep(1.0)
            mem_0 = sample_host_mem_mib(["A366"])
            disk_run_0 = exp1.sample_diskstats()

            t_run0 = time.monotonic()
            with ThreadPoolExecutor(max_workers=slots) as pool:
                futs = [pool.submit(ml3.run_slot_trials, i, ds_mnt, ws_mnts[i], seed, cfg) for i in range(slots)]
                slot_results = [f.result() for f in futs]
            active_run_s = round(time.monotonic() - t_run0, 4)

            # Flush all 32 mounted ext4 volumes to remote RBD OSDs
            t_dr0 = time.monotonic()
            def _sync_one(mnt: str) -> float:
                ts = time.monotonic()
                cl.run_on_host("A366", ["sync", "-f", mnt], timeout=600, log_cmd=False)
                return time.monotonic() - ts
            with ThreadPoolExecutor(max_workers=16) as pool:
                slot_drains = list(pool.map(_sync_one, ws_mnts))
            upload_drain_s = round(time.monotonic() - t_dr0, 4)
            drain_slot_max_s = round(max(slot_drains), 4)

            disk_run_1 = exp1.sample_diskstats()
            mem_1 = sample_host_mem_mib(["A366"])
            dd_run = exp1.diff_diskstats(disk_run_0, disk_run_1)
            mem_delta = diff_host_mem_mib(mem_0, mem_1)
            proc_rss_mib = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 2)
        finally:
            run_rbd_worker_on_host("A366", "unmount-unmap-batch", {"items": mounted_list}, f"ml-umap-r{rep}")

        # Phase 3: 100% direct byte-for-byte cross-host cold verification on A355 (all 32 workspaces in 4 batches x 8)
        t_v0 = time.monotonic()
        ver_total_bytes = 0
        ver_mismatches = 0
        try:
            for b_start in range(0, slots, 8):
                b_ids = list(range(b_start, min(slots, b_start + 8)))
                s015.drop_all_6_nodes()
                v_items = [
                    {"image": ws_imgs[i], "mount_dir": f"/srv/ax-cluster/runs/direct/run-006/mounts/rbd-s024-mlver-r{rep}-{i:02d}", "read_only": False}
                    for i in b_ids
                ]
                v_mapped = run_rbd_worker_on_host("A355", "map-mount-batch", {"pool": RBD_POOL, "items": v_items}, f"ml-vmap-r{rep}-b{b_start}")
                v_list = v_mapped["mounted"]
                try:
                    def _ver_one(pair: tuple[int, dict]) -> dict:
                        i, vm = pair
                        payload = json.dumps({"ws_root": vm["mount_dir"], "slot": i, "seed": seed, "cfg": cfg})
                        r = cl.run_on_host("A355", ["/usr/bin/python3", "-c", ml3.VERIFY_REMOTE_PY, payload], timeout=600, log_cmd=False)
                        return json.loads(r.stdout.decode("utf-8").strip().splitlines()[-1])
                    with ThreadPoolExecutor(max_workers=8) as pool:
                        vres = list(pool.map(_ver_one, zip(b_ids, v_list)))
                    for vr in vres:
                        ver_total_bytes += int(vr["verified_bytes"])
                        ver_mismatches += int(vr["mismatches"])
                finally:
                    run_rbd_worker_on_host("A355", "unmount-unmap-batch", {"items": v_list}, f"ml-vumap-r{rep}-b{b_start}")
        finally:
            remove_rbd_images_parallel(ws_imgs)
            trim_osd_nodes()

        verify_s = round(time.monotonic() - t_v0, 3)
        if ver_mismatches != 0:
            raise RuntimeError(f"ML RBD A355 byte verify FAILED (r{rep}): mismatches={ver_mismatches}")

        total_trials = slots * int(cfg["trials_per_slot"])
        total_s = round(setup_s + active_run_s + upload_drain_s, 4)
        tph = round(total_trials * 3600.0 / total_s, 2)

        rec = {
            "round": rep,
            "seed": seed,
            "slots": slots,
            "total_trials": total_trials,
            "base_prep_seconds": base_prep_s,
            "clone_cli_seconds": clone_cli_s,
            "map_mount_seconds": map_mount_s,
            "workspace_prepare_seconds": setup_s,
            "active_run_seconds": active_run_s,
            "upload_drain_max_seconds": upload_drain_s,
            "slot_sync_drain_max_seconds": drain_slot_max_s,
            "total_seconds": total_s,
            "tasks_per_hour": tph,
            "step_b_median_s": round(statistics.median(r["step_b_s"] for r in slot_results), 4),
            "step_c_median_s": round(statistics.median(r["step_c_s"] for r in slot_results), 4),
            "step_d_median_s": round(statistics.median(r["step_d_s"] for r in slot_results), 4),
            "step_b_p50_ms": round(statistics.median(r["b_p50_ms"] for r in slot_results), 3),
            "step_b_p99_ms": round(statistics.median(r["b_p99_ms"] for r in slot_results), 3),
            "step_c_p50_ms": round(statistics.median(r["c_p50_ms"] for r in slot_results), 3),
            "step_c_p99_ms": round(statistics.median(r["c_p99_ms"] for r in slot_results), 3),
            "step_d_p50_ms": round(statistics.median(r["d_p50_ms"] for r in slot_results), 3),
            "step_d_p99_ms": round(statistics.median(r["d_p99_ms"] for r in slot_results), 3),
            "p1_disk_read_bytes": int(dd_p1["total_read_bytes"]),
            "p1_disk_write_bytes": int(dd_p1["total_write_bytes"]),
            "run_disk_read_bytes": int(dd_run["total_read_bytes"]),
            "run_disk_write_bytes": int(dd_run["total_write_bytes"]),
            "diskstats_read_bytes": int(dd_p1["total_read_bytes"]) + int(dd_run["total_read_bytes"]),
            "diskstats_write_bytes": int(dd_p1["total_write_bytes"]) + int(dd_run["total_write_bytes"]),
            "nvme_per_node_run": dd_run["per_node"],
            "client_worker_rss_mib": proc_rss_mib,
            "client_mem_delta": mem_delta,
            "verification": {
                "host": "A355",
                "method": "direct_byte_for_byte_zero_hash",
                "verified_bytes": ver_total_bytes,
                "mismatches": ver_mismatches,
                "verify_seconds": verify_s,
                "passed": True,
            },
        }
        save_json(cached, rec)
        rounds.append(rec)
        print(
            f"  [DONE RBD-ML r{rep}] prep={setup_s:.2f}s active={active_run_s:.2f}s "
            f"(B={rec['step_b_median_s']:.2f}s C={rec['step_c_median_s']:.2f}s D={rec['step_d_median_s']:.2f}s) "
            f"drain={upload_drain_s:.2f}s TOTAL={total_s:.2f}s TPH={tph:.1f} "
            f"NVMe_R/W={rec['run_disk_read_bytes']/1048576:.1f}/{rec['run_disk_write_bytes']/1048576:.1f}MiB "
            f"ver={ver_total_bytes/1048576:.1f}MiB PASS",
            flush=True,
        )

    # Clean ML base snaps/images once Part 2 finishes so pool stays spacious for Part 1
    for img, snap in [(RBD_ML_DS_IMG, RBD_ML_DS_SNAP), (RBD_ML_WS_IMG, RBD_ML_WS_SNAP)]:
        cl.run_on_host("A366", ["rbd", "snap", "unprotect", f"{RBD_POOL}/{img}@{snap}"], check=False, timeout=60, log_cmd=False)
        cl.run_on_host("A366", ["rbd", "snap", "rm", f"{RBD_POOL}/{img}@{snap}"], check=False, timeout=60, log_cmd=False)
        cl.run_on_host("A366", ["rbd", "rm", f"{RBD_POOL}/{img}"], check=False, timeout=120, log_cmd=False)
    trim_osd_nodes()
    assert_zero_rbd_devices_all_hosts("after-part2-ml")

    m_keys = (
        "base_prep_seconds", "clone_cli_seconds", "map_mount_seconds", "workspace_prepare_seconds",
        "active_run_seconds", "upload_drain_max_seconds", "total_seconds", "tasks_per_hour",
        "step_b_median_s", "step_c_median_s", "step_d_median_s",
        "step_b_p50_ms", "step_b_p99_ms", "step_c_p50_ms", "step_c_p99_ms", "step_d_p50_ms", "step_d_p99_ms",
        "run_disk_read_bytes", "run_disk_write_bytes", "diskstats_read_bytes", "diskstats_write_bytes",
        "client_worker_rss_mib",
    )
    stats = {k: summarize_vals([r[k] for r in rounds]) for k in m_keys}
    stats["client_mem_used_delta_mib"] = summarize_vals([r["client_mem_delta"]["total_mem_used_delta_mib"] for r in rounds])
    stats["client_slab_delta_mib"] = summarize_vals([r["client_mem_delta"]["total_slab_delta_mib"] for r in rounds])
    return {
        "system": "ceph-rbd-ext4",
        "protocol": "supp-osdi-019 table9-ml-agent aligned (32 slots, 64 trials, 2.15 GiB dataset + 20K files)",
        "config": cfg,
        "seeds": seeds,
        "base_info": base_info,
        "all_verified": all((r.get("verification") or {}).get("passed") for r in rounds),
        "stats": stats,
        "rounds": rounds,
    }


# ==============================================================================
# Part 1: Ceph RBD Clone + ext4 — 64-Agent 100K E2E Replay (supp-osdi-020 aligned)
# ==============================================================================
def ensure_replay_rbd_base() -> dict:
    s020.ensure_local_staging_base()
    s020.sync_worker_to_all_hosts()
    chk = cl.run_on_host("A366", ["rbd", "snap", "ls", f"{RBD_POOL}/{RBD_REPLAY_BASE}", "--format", "json"], check=False, log_cmd=False)
    if chk.returncode == 0:
        snaps = json.loads(chk.stdout.decode("utf-8") or "[]")
        if any(s.get("name") == RBD_REPLAY_SNAP for s in snaps):
            print(f"  [REPLAY-BASE] Reusing {RBD_POOL}/{RBD_REPLAY_BASE}@{RBD_REPLAY_SNAP}", flush=True)
            return {"reused": True, "pool": RBD_POOL, "image": RBD_REPLAY_BASE, "snap": RBD_REPLAY_SNAP, "size_mib": RBD_REPLAY_SIZE_MB, "base_prep_seconds": 0.0}

    t0 = time.monotonic()
    cl.run_on_host("A366", ["rbd", "rm", f"{RBD_POOL}/{RBD_REPLAY_BASE}"], check=False, timeout=120, log_cmd=False)
    cl.run_on_host(
        "A366",
        ["rbd", "create", f"{RBD_POOL}/{RBD_REPLAY_BASE}", "--size", str(RBD_REPLAY_SIZE_MB), "--image-feature", "layering,exclusive-lock"],
        timeout=60,
    )
    dev = cl.run_on_host("A366", ["rbd", "device", "map", f"{RBD_POOL}/{RBD_REPLAY_BASE}"], timeout=60).stdout.decode().strip()
    mnt = f"/srv/ax-cluster/runs/direct/run-006/mounts/rbd-s024-{RBD_REPLAY_BASE}-prep"
    Path(mnt).mkdir(parents=True, exist_ok=True)
    try:
        cl.run_on_host("A366", ["mkfs.ext4", "-F", "-N", "400000", dev], timeout=180)
        cl.run_on_host("A366", ["mount", "-t", "ext4", dev, mnt], timeout=60)
        try:
            cl.run_on_host("A366", ["cp", "-a", f"{s020.STAGE_BASE}/.", f"{mnt}/"], timeout=1800)
            cl.run_on_host("A366", ["sync", "-f", mnt], timeout=300)
        finally:
            cl.run_on_host("A366", ["umount", mnt], timeout=120)
    finally:
        cl.run_on_host("A366", ["rbd", "device", "unmap", dev], timeout=60)
        try:
            os.rmdir(mnt)
        except OSError:
            pass
    cl.run_on_host("A366", ["rbd", "snap", "create", f"{RBD_POOL}/{RBD_REPLAY_BASE}@{RBD_REPLAY_SNAP}"], timeout=60)
    cl.run_on_host("A366", ["rbd", "snap", "protect", f"{RBD_POOL}/{RBD_REPLAY_BASE}@{RBD_REPLAY_SNAP}"], timeout=60)
    build_s = round(time.monotonic() - t0, 3)
    print(f"  [REPLAY-BASE] Built & protected {RBD_POOL}/{RBD_REPLAY_BASE}@{RBD_REPLAY_SNAP} ({RBD_REPLAY_SIZE_MB} MiB, 100K+8 traces) in {build_s:.2f}s", flush=True)
    return {"reused": False, "pool": RBD_POOL, "image": RBD_REPLAY_BASE, "snap": RBD_REPLAY_SNAP, "size_mib": RBD_REPLAY_SIZE_MB, "base_prep_seconds": build_s}


def run_part1_replay_64a(smoke: bool = False, n_rounds: int = 3) -> dict:
    print("\n==================== [SUPP-024 Part 1: Ceph RBD Clone + ext4 64-Agent 100K E2E Replay] ====================", flush=True)
    p1_dir = OUT_DIR / "part1-replay-64a"
    p1_dir.mkdir(parents=True, exist_ok=True)
    seeds = [SEEDS_REPLAY_FIO[0]] if smoke else list(SEEDS_REPLAY_FIO[:n_rounds])

    base_info = ensure_replay_rbd_base()
    base_prep_s = float(base_info["base_prep_seconds"])
    rounds: list[dict] = []

    for rep, seed in enumerate(seeds, 1):
        r_dir = p1_dir / f"round-{rep}"
        cached = r_dir / "result.json"
        if cached.exists():
            prev = json.loads(cached.read_text(encoding="utf-8"))
            if prev.get("verified"):
                rounds.append(prev)
                print(
                    f"  [SKIP REPLAY r{rep}] P1={prev['workspace_prepare_seconds']:.2f}s "
                    f"P2={prev['discovery_mean_seconds']:.2f}s P3_fs={prev['replay_fs_mean_seconds']:.2f}s "
                    f"E2E_FS_TPH={prev['e2e_fs_tph']:.1f}",
                    flush=True,
                )
                continue

        r_dir.mkdir(parents=True, exist_ok=True)
        print(f"\n--- [RBD 64A 100K Replay] Round {rep}/{len(seeds)} (seed={seed}) ---", flush=True)
        tasks = s020.build_tasks(seed, r_dir)
        # Sync generated pacing JSONs to target worker hosts (identical to s020)
        pacing_by_host: dict[str, list[str]] = defaultdict(list)
        for t in tasks:
            pacing_by_host[t["host"]].append(t["pacing_path"])
        for h, pfiles in pacing_by_host.items():
            if h == "A366":
                continue
            remote_pdir = str(r_dir / "pacing")
            cl.run_on_host(h, ["mkdir", "-p", remote_pdir], timeout=30, log_cmd=False)
            for pf in pfiles:
                cl.sync_file_to_host(h, Path(pf), pf)

        uid = uuid4().hex[:6]
        run_tag = f"r{rep}-{uid}"
        items_by_host: dict[str, list[dict]] = defaultdict(list)
        task_img: dict[str, str] = {}
        task_mnt: dict[str, str] = {}
        all_imgs: list[str] = []
        for t in tasks:
            tid = t["task_id"]
            img = f"rep64-{run_tag}-{tid}"
            mnt = f"/srv/ax-cluster/runs/direct/run-006/mounts/rbd-s024-{img}"
            task_img[tid] = img
            task_mnt[tid] = mnt
            all_imgs.append(img)
            items_by_host[t["host"]].append({"image": img, "mount_dir": mnt, "read_only": False})

        # 6-node cold drop_caches before P1
        s015.drop_all_6_nodes()
        time.sleep(1.0)
        mem_p1_0 = sample_host_mem_mib(STORAGE_NODES)
        disk_p1_0 = exp1.sample_diskstats()
        t_p1_0 = time.monotonic()

        # ---- P1: 64x rbd clone + target-host rbd map + mount ext4 ----
        t_cl0 = time.monotonic()
        def _clone_one(img: str) -> None:
            cl.run_on_host("A366", ["rbd", "clone", f"{RBD_POOL}/{RBD_REPLAY_BASE}@{RBD_REPLAY_SNAP}", f"{RBD_POOL}/{img}"], timeout=120, log_cmd=False)
        with ThreadPoolExecutor(max_workers=16) as pool:
            list(pool.map(_clone_one, all_imgs))
        clone_cli_s = round(time.monotonic() - t_cl0, 4)

        t_mm0 = time.monotonic()
        mounted_by_host: dict[str, list[dict]] = {}
        def _map_host(pair: tuple[str, list[dict]]) -> tuple[str, list[dict]]:
            hname, its = pair
            doc = run_rbd_worker_on_host(hname, "map-mount-batch", {"pool": RBD_POOL, "items": its}, f"p1-map-{run_tag}", timeout=600)
            return hname, doc["mounted"]

        try:
            with ThreadPoolExecutor(max_workers=len(items_by_host)) as pool:
                for hname, mlist in pool.map(_map_host, sorted(items_by_host.items())):
                    mounted_by_host[hname] = mlist
            map_mount_s = round(time.monotonic() - t_mm0, 4)
            ws_prep_s = round(time.monotonic() - t_p1_0, 4)
            disk_p1_1 = exp1.sample_diskstats()
            dd_p1 = exp1.diff_diskstats(disk_p1_0, disk_p1_1)
            print(
                f"  [P1 r{rep}] clone_cli={clone_cli_s:.3f}s map_mount={map_mount_s:.3f}s "
                f"ws_prep={ws_prep_s:.3f}s NVMe_R/W={dd_p1['total_read_bytes']/1048576:.1f}/{dd_p1['total_write_bytes']/1048576:.1f}MiB",
                flush=True,
            )

            # ---- P2: 64-Concurrent Cold Repo Discovery (exact supp-osdi-020 P2) ----
            s015.drop_all_6_nodes()
            time.sleep(1.0)
            disc_epoch_ns = time.time_ns() + 2_000_000_000
            disc_by_host: dict[str, list[dict]] = defaultdict(list)
            for t in tasks:
                tid = t["task_id"]
                disc_by_host[t["host"]].append({
                    "task_id": tid,
                    "case": t["case"],
                    "host": t["host"],
                    "slot": int(t["slot"]),
                    "mount_directory": task_mnt[tid],
                    "discovery_seed": int(t["discovery_seed"]),
                    "start_utc_ns": disc_epoch_ns,
                    "out_path": f"{cl.RUN_ROOT}/hosts/{t['host']}/s024/{run_tag}/{tid}-disc.json",
                })
            disk_p2_0 = exp1.sample_diskstats()
            t_p2_0 = time.monotonic()
            def _run_disc_host(pair: tuple[str, list[dict]]) -> list[dict]:
                hname, tlist = pair
                doc = run_rbd_worker_on_host(hname, "discovery-batch", {"tasks": tlist}, f"p2-disc-{run_tag}", timeout=1800)
                return doc["tasks"]
            with ThreadPoolExecutor(max_workers=len(disc_by_host)) as pool:
                nested = list(pool.map(_run_disc_host, sorted(disc_by_host.items())))
            disc_results = [row for sub in nested for row in sub]
            disc_wall_s = round(time.monotonic() - t_p2_0, 4)
            disk_p2_1 = exp1.sample_diskstats()
            dd_p2 = exp1.diff_diskstats(disk_p2_0, disk_p2_1)
            save_json(r_dir / "phase2-discovery.json", disc_results)

            disc_secs = [float(r["discovery_seconds"]) for r in disc_results]
            disc_mean_s = round(statistics.mean(disc_secs), 4)
            disc_max_s = round(max(disc_secs), 4)
            disc_p95_s = round(sorted(disc_secs)[min(len(disc_secs) - 1, int(0.95 * len(disc_secs)))], 4)
            total_stated = sum(int(r["files_stated"]) for r in disc_results)
            total_read = sum(int(r["files_read"]) for r in disc_results)
            print(
                f"  [P2 r{rep}] disc_mean={disc_mean_s:.2f}s disc_p95={disc_p95_s:.2f}s disc_max={disc_max_s:.2f}s "
                f"wall={disc_wall_s:.2f}s (stated={total_stated:,} read={total_read:,}) "
                f"NVMe_R/W={dd_p2['total_read_bytes']/1048576:.1f}/{dd_p2['total_write_bytes']/1048576:.1f}MiB",
                flush=True,
            )

            # ---- P3: 64-Concurrent Full Trace Replay (pacing=short, --simulate-llm) + sync ----
            rep_epoch_ns = time.time_ns() + 2_000_000_000
            rep_by_host: dict[str, list[dict]] = defaultdict(list)
            for t in tasks:
                tid = t["task_id"]
                case = t["case"]
                rep_by_host[t["host"]].append({
                    "task_id": tid,
                    "case": case,
                    "host": t["host"],
                    "slot": int(t["slot"]),
                    "mount_directory": task_mnt[tid],
                    "replay_directory": str(Path(task_mnt[tid]) / "traces" / case),
                    "events_path": f"/srv/ax-cluster/input/traces/{case}/capture/events.jsonl",
                    "blobs_dir": f"/srv/ax-cluster/input/traces/{case}/capture/blobs",
                    "pacing_path": t["pacing_path"],
                    "start_utc_ns": rep_epoch_ns,
                    "out_path": f"{cl.RUN_ROOT}/hosts/{t['host']}/s024/{run_tag}/{tid}-replay.json",
                })
            disk_p3_0 = exp1.sample_diskstats()
            t_p3_0 = time.monotonic()
            children_rss_by_host: dict[str, float] = {}
            def _run_rep_host(pair: tuple[str, list[dict]]) -> tuple[str, list[dict], float]:
                hname, tlist = pair
                doc = run_rbd_worker_on_host(hname, "replay-batch", {"tasks": tlist}, f"p3-rep-{run_tag}", timeout=7200)
                return hname, doc["tasks"], float(doc.get("children_max_rss_mib", 0.0))
            rep_results: list[dict] = []
            with ThreadPoolExecutor(max_workers=len(rep_by_host)) as pool:
                for hname, trows, hrss in pool.map(_run_rep_host, sorted(rep_by_host.items())):
                    rep_results.extend(trows)
                    children_rss_by_host[hname] = hrss
            p3_wall_s = round(time.monotonic() - t_p3_0, 4)
            disk_p3_1 = exp1.sample_diskstats()
            dd_p3 = exp1.diff_diskstats(disk_p3_0, disk_p3_1)
            mem_p3_1 = sample_host_mem_mib(STORAGE_NODES)
            mem_delta = diff_host_mem_mib(mem_p1_0, mem_p3_1)
            save_json(r_dir / "phase3-replay.json", rep_results)

            max_app_done_ns = max(int(r["app_done_utc_ns"]) for r in rep_results)
            max_upload_done_ns = max(int(r["upload_done_utc_ns"]) for r in rep_results)
            min_start_ns = min(int(r["started_utc_ns"]) for r in rep_results)
            replay_app_done_s = round(max(0.001, (max_app_done_ns - min_start_ns) / 1e9), 4)
            replay_remote_ready_s = round(max(0.001, (max_upload_done_ns - min_start_ns) / 1e9), 4)
            replay_fs_secs = [float(r["replay"]["fs_operation_seconds"]) for r in rep_results]
            replay_active_secs = [float(r["replay"]["active_replay_seconds"]) for r in rep_results]
            drain_secs = [float(r["upload_drain_seconds"]) for r in rep_results]

            replay_fs_mean_s = round(statistics.mean(replay_fs_secs), 4)
            replay_active_mean_s = round(statistics.mean(replay_active_secs), 4)
            drain_max_s = round(max(drain_secs), 4)
            drain_mean_s = round(statistics.mean(drain_secs), 4)
            app_done_seconds = round(disc_max_s + replay_app_done_s, 4)

            print(
                f"  [P3 r{rep}] replay_app={replay_app_done_s:.2f}s replay_fs_mean={replay_fs_mean_s:.2f}s "
                f"drain_max={drain_max_s:.2f}s p3_wall={p3_wall_s:.2f}s "
                f"NVMe_R/W={dd_p3['total_read_bytes']/1048576:.1f}/{dd_p3['total_write_bytes']/1048576:.1f}MiB",
                flush=True,
            )
        finally:
            def _umap_host(pair: tuple[str, list[dict]]) -> None:
                hname, mlist = pair
                run_rbd_worker_on_host(hname, "unmount-unmap-batch", {"items": mlist}, f"p3-umap-{run_tag}", timeout=600)
            if mounted_by_host:
                with ThreadPoolExecutor(max_workers=len(mounted_by_host)) as pool:
                    list(pool.map(_umap_host, sorted(mounted_by_host.items())))

        # ---- Cross-Host Cold Verification on A355 (ALL 64 clones, 4 batches x 16) ----
        # 100% direct byte-for-byte trace paths + 50 bg files/ws = 3,200 bg files/round (ZERO hashes)
        t_v0 = time.monotonic()
        verified_all: list[dict] = []
        try:
            for b_idx in range(0, len(tasks), 16):
                chunk = tasks[b_idx : b_idx + 16]
                s015.drop_all_6_nodes()
                v_items = [
                    {"image": task_img[t["task_id"]], "mount_dir": f"/srv/ax-cluster/runs/direct/run-006/mounts/rbd-s024-ver-{run_tag}-{t['task_id']}", "read_only": False}
                    for t in chunk
                ]
                v_mapped = run_rbd_worker_on_host("A355", "map-mount-batch", {"pool": RBD_POOL, "items": v_items}, f"vmap-{run_tag}-b{b_idx}", timeout=600)
                v_list = v_mapped["mounted"]
                v_by_img = {vm["image"]: vm["mount_dir"] for vm in v_list}
                try:
                    ver_tasks = []
                    for t in chunk:
                        tid = t["task_id"]
                        case = t["case"]
                        vmnt = v_by_img[task_img[tid]]
                        ver_tasks.append({
                            "task_id": tid,
                            "case": case,
                            "verify_host": "A355",
                            "mount_directory": vmnt,
                            "replay_directory": str(Path(vmnt) / "traces" / case),
                            "final_tree_path": f"/srv/ax-cluster/input/traces/{case}/final-tree.json",
                            "replayed_dir": f"/srv/ax-cluster/input/traces/{case}/replayed",
                            "verify_bg_seed": int(t["verify_bg_seed"]),
                            "out_path": f"{cl.RUN_ROOT}/hosts/A355/s024/{run_tag}/{tid}-verify.json",
                        })
                    local_vf = r_dir / f"verify-batch-{b_idx}.json"
                    save_json(local_vf, ver_tasks)
                    remote_vf = f"/tmp/s024_{run_tag}_ver_b{b_idx}.json"
                    cl.sync_file_to_host("A355", local_vf, remote_vf)
                    vp = cl.run_on_host(
                        "A355",
                        ["/usr/bin/python3", "/srv/ax-cluster/direct/scripts/supp_020_host_worker.py", "verify-batch", "--tasks", remote_vf],
                        timeout=3600,
                        log_cmd=False,
                    )
                    vdoc = json.loads(vp.stdout.decode("utf-8").strip().splitlines()[-1])
                    verified_all.extend(vdoc["verified"])
                finally:
                    run_rbd_worker_on_host("A355", "unmount-unmap-batch", {"items": v_list}, f"vumap-{run_tag}-b{b_idx}", timeout=600)
        finally:
            remove_rbd_images_parallel(all_imgs)
            trim_osd_nodes()

        verify_wall_s = round(time.monotonic() - t_v0, 3)
        total_trace_mm = sum(int(v["trace_mismatches"]) for v in verified_all)
        total_bg_checked = sum(int(v["bg_checked"]) for v in verified_all)
        total_bg_mm = sum(int(v["bg_mismatches"]) for v in verified_all)
        verified_ok = len(verified_all) == 64 and total_trace_mm == 0 and total_bg_mm == 0
        if not verified_ok:
            raise RuntimeError(f"RBD 64A Replay A355 verification FAILED (r{rep}): n={len(verified_all)} trace_mm={total_trace_mm} bg_mm={total_bg_mm}")

        # Per-trace breakdown for all 8 traces
        disc_by_tid = {r["task_id"]: float(r["discovery_seconds"]) for r in disc_results}
        per_trace: dict[str, dict] = {}
        for case in sorted(s020.CASES):
            c_rows = [r for r in rep_results if r["case"] == case]
            c_fs = [float(r["replay"]["fs_operation_seconds"]) for r in c_rows]
            c_wall = [float(r["wall_app_seconds"]) for r in c_rows]
            c_dr = [float(r["upload_drain_seconds"]) for r in c_rows]
            c_disc = [disc_by_tid[r["task_id"]] for r in c_rows]
            c_fs_mean = round(statistics.mean(c_fs), 4)
            c_disc_mean = round(statistics.mean(c_disc), 4)
            c_dr_max = round(max(c_dr), 4)
            per_trace[case] = {
                "slots": len(c_rows),
                "p2_disc_mean_seconds": c_disc_mean,
                "p3_replay_fs_mean_seconds": c_fs_mean,
                "p3_replay_fs_median_seconds": round(statistics.median(c_fs), 4),
                "p3_wall_app_mean_seconds": round(statistics.mean(c_wall), 4),
                "p3_drain_max_seconds": c_dr_max,
                "p1_p2_p3_merged_active_seconds": round(ws_prep_s + c_disc_mean + c_fs_mean + c_dr_max, 4),
            }

        # Exact supp-osdi-020 E2E formulas
        e2e_fs_active_s = round(ws_prep_s + disc_mean_s + replay_fs_mean_s + drain_max_s, 4)
        e2e_fs_tph = round(3600.0 * 64 / e2e_fs_active_s, 3)
        e2e_wall_s = round(ws_prep_s + app_done_seconds + drain_max_s, 4)
        wall_tph = round(3600.0 * 64 / e2e_wall_s, 3)

        tot_disk_r = int(dd_p1["total_read_bytes"]) + int(dd_p2["total_read_bytes"]) + int(dd_p3["total_read_bytes"])
        tot_disk_w = int(dd_p1["total_write_bytes"]) + int(dd_p2["total_write_bytes"]) + int(dd_p3["total_write_bytes"])

        rec = {
            "round": rep,
            "seed": seed,
            "agents": 64,
            "base_prep_seconds": base_prep_s,
            "clone_cli_seconds": clone_cli_s,
            "map_mount_seconds": map_mount_s,
            "workspace_prepare_seconds": ws_prep_s,
            "discovery_mean_seconds": disc_mean_s,
            "discovery_p95_seconds": disc_p95_s,
            "discovery_max_seconds": disc_max_s,
            "discovery_wall_seconds": disc_wall_s,
            "replay_app_done_seconds": replay_app_done_s,
            "replay_remote_ready_seconds": replay_remote_ready_s,
            "replay_fs_mean_seconds": replay_fs_mean_s,
            "replay_active_mean_seconds": replay_active_mean_s,
            "drain_max_seconds": drain_max_s,
            "drain_mean_seconds": drain_mean_s,
            "e2e_fs_active_seconds": e2e_fs_active_s,
            "e2e_fs_tph": e2e_fs_tph,
            "e2e_wall_seconds": e2e_wall_s,
            "wall_tph": wall_tph,
            "per_trace": per_trace,
            "diskstats": {
                "p1_read_bytes": int(dd_p1["total_read_bytes"]),
                "p1_write_bytes": int(dd_p1["total_write_bytes"]),
                "p2_read_bytes": int(dd_p2["total_read_bytes"]),
                "p2_write_bytes": int(dd_p2["total_write_bytes"]),
                "p3_read_bytes": int(dd_p3["total_read_bytes"]),
                "p3_write_bytes": int(dd_p3["total_write_bytes"]),
                "total_read_bytes": tot_disk_r,
                "total_write_bytes": tot_disk_w,
                "p3_per_node": dd_p3["per_node"],
            },
            "client_memory": {
                "worker_children_max_rss_by_host_mib": children_rss_by_host,
                "worker_children_max_rss_sum_mib": round(sum(children_rss_by_host.values()), 2),
                "host_mem_delta": mem_delta,
            },
            "verify_a355": {
                "passed": True,
                "workspaces_verified": len(verified_all),
                "trace_mismatches": total_trace_mm,
                "bg_files_checked": total_bg_checked,
                "bg_mismatches": total_bg_mm,
                "verify_wall_seconds": verify_wall_s,
                "hash_free": True,
            },
            "verified": True,
        }
        save_json(cached, rec)
        rounds.append(rec)
        print(
            f"  [DONE RBD-REPLAY r{rep}] P1={ws_prep_s:.2f}s (clone={clone_cli_s:.2f}s map={map_mount_s:.2f}s) "
            f"P2_mean={disc_mean_s:.2f}s P3_fs={replay_fs_mean_s:.2f}s drain_max={drain_max_s:.2f}s "
            f"E2E_FS={e2e_fs_active_s:.2f}s ({e2e_fs_tph:.1f} TPH) WALL={e2e_wall_s:.1f}s ({wall_tph:.1f} TPH) "
            f"NVMe_R/W={tot_disk_r/1073741824:.2f}/{tot_disk_w/1073741824:.2f}GiB "
            f"A355=PASS (64/64, bg={total_bg_checked}, mm=0)",
            flush=True,
        )

    assert_zero_rbd_devices_all_hosts("after-part1-replay")

    m_keys = (
        "base_prep_seconds", "clone_cli_seconds", "map_mount_seconds", "workspace_prepare_seconds",
        "discovery_mean_seconds", "discovery_p95_seconds", "discovery_max_seconds", "discovery_wall_seconds",
        "replay_app_done_seconds", "replay_fs_mean_seconds", "drain_max_seconds",
        "e2e_fs_active_seconds", "e2e_fs_tph", "e2e_wall_seconds", "wall_tph",
    )
    stats = {k: summarize_vals([r[k] for r in rounds]) for k in m_keys}
    for dk in ("p1_read_bytes", "p1_write_bytes", "p2_read_bytes", "p2_write_bytes", "p3_read_bytes", "p3_write_bytes", "total_read_bytes", "total_write_bytes"):
        stats[f"disk_{dk}"] = summarize_vals([r["diskstats"][dk] for r in rounds])
    stats["client_mem_used_delta_mib"] = summarize_vals([r["client_memory"]["host_mem_delta"]["total_mem_used_delta_mib"] for r in rounds])
    stats["client_slab_delta_mib"] = summarize_vals([r["client_memory"]["host_mem_delta"]["total_slab_delta_mib"] for r in rounds])

    per_trace_summary: dict[str, dict] = {}
    for case in sorted(s020.CASES):
        per_trace_summary[case] = {
            "p2_disc_mean_seconds": summarize_vals([r["per_trace"][case]["p2_disc_mean_seconds"] for r in rounds]),
            "p3_replay_fs_mean_seconds": summarize_vals([r["per_trace"][case]["p3_replay_fs_mean_seconds"] for r in rounds]),
            "p3_wall_app_mean_seconds": summarize_vals([r["per_trace"][case]["p3_wall_app_mean_seconds"] for r in rounds]),
            "p3_drain_max_seconds": summarize_vals([r["per_trace"][case]["p3_drain_max_seconds"] for r in rounds]),
            "p1_p2_p3_merged_active_seconds": summarize_vals([r["per_trace"][case]["p1_p2_p3_merged_active_seconds"] for r in rounds]),
        }

    return {
        "system": "ceph-rbd-ext4",
        "protocol": "supp-osdi-020 aligned (64A 100K-file 3-phase E2E replay, pacing=short, --simulate-llm 1000..7000ms)",
        "placement": PLACEMENT_64,
        "seeds": seeds,
        "base_info": base_info,
        "all_verified": all(r["verified"] for r in rounds),
        "stats": stats,
        "per_trace_summary": per_trace_summary,
        "rounds": rounds,
    }


# ==============================================================================
# Markdown Report Generator (pure ASCII safe)
# ==============================================================================
def build_report_md(summary: dict) -> str:
    md = [
        "# `supp-osdi-024-ceph-rbd-e2e-fio`: Ceph 19.2.3 RBD Clone + ext4 End-to-End & fio Evaluation Report\n",
        f"- Generated (UTC): `{summary['timestamp_utc']}`",
        "- Backend: `Ceph 19.2.3 RBD + ext4` (4x 250 GiB BlueStore loop OSDs on `A672/A601/A635/A368`, replicated `size=2`, `eth0` direct)",
        "- Verification: 100% direct byte-for-byte cross-host cold check on independent node `A355` (**ZERO hashes / checksums**; `fio --verify=0`).\n",
    ]

    p1 = summary.get("part1_replay_64a_100k") or {}
    if p1.get("stats"):
        s = p1["stats"]
        p1_n = len(p1.get("rounds") or [])
        p1_ver = f"PASS ({p1_n * 64}/{p1_n * 64})" if p1.get("all_verified") else "FAIL"
        md += [
            "## Part 1: Ceph RBD Clone + ext4 -- 64-Agent 100K-File E2E Replay (aligned to `supp-osdi-020` / Fig. 8b & Fig. 9)\n",
            f"- Placement: `A672:8 / A601:24 / A635:24 / A368:8`, Seeds: `{p1['seeds']}` (`N={len(p1['seeds'])}`)",
            f"- Base RBD image (`4096 MiB`, `-N 400000` inodes, `/_bg_repo_100k/` + 8 traces): `base_prep_seconds = {s['base_prep_seconds']['median']:.2f}s`\n",
            "| Metric | Median (`[min..max]`, CV%) |",
            "|---|---:|",
            f"| P1 `clone_cli_seconds` (64 clones) | **{s['clone_cli_seconds']['median']:.3f}s** (`[{s['clone_cli_seconds']['min']:.3f}..{s['clone_cli_seconds']['max']:.3f}]`, {s['clone_cli_seconds']['cv_pct']:.1f}%) |",
            f"| P1 `map_mount_seconds` (64 mounts) | **{s['map_mount_seconds']['median']:.3f}s** (`[{s['map_mount_seconds']['min']:.3f}..{s['map_mount_seconds']['max']:.3f}]`, {s['map_mount_seconds']['cv_pct']:.1f}%) |",
            f"| P1 `workspace_prepare_seconds` | **{s['workspace_prepare_seconds']['median']:.3f}s** (`[{s['workspace_prepare_seconds']['min']:.3f}..{s['workspace_prepare_seconds']['max']:.3f}]`, {s['workspace_prepare_seconds']['cv_pct']:.1f}%) |",
            f"| P2 `discovery_mean / p95 / max / wall` | **{s['discovery_mean_seconds']['median']:.2f}s** / {s['discovery_p95_seconds']['median']:.2f}s / {s['discovery_max_seconds']['median']:.2f}s / {s['discovery_wall_seconds']['median']:.2f}s |",
            f"| P3 `replay_fs_mean_seconds` | **{s['replay_fs_mean_seconds']['median']:.2f}s** (`[{s['replay_fs_mean_seconds']['min']:.2f}..{s['replay_fs_mean_seconds']['max']:.2f}]`, {s['replay_fs_mean_seconds']['cv_pct']:.1f}%) |",
            f"| P3 `drain_max_seconds` (`sync -f`) | **{s['drain_max_seconds']['median']:.2f}s** (`[{s['drain_max_seconds']['min']:.2f}..{s['drain_max_seconds']['max']:.2f}]`, {s['drain_max_seconds']['cv_pct']:.1f}%) |",
            f"| **`e2e_fs_active_seconds` (`e2e_fs_tph`)** | **{s['e2e_fs_active_seconds']['median']:.2f}s** (**{s['e2e_fs_tph']['median']:.1f} TPH**, `[{s['e2e_fs_tph']['min']:.1f}..{s['e2e_fs_tph']['max']:.1f}]`, {s['e2e_fs_tph']['cv_pct']:.1f}%) |",
            f"| **`e2e_wall_seconds` (`wall_tph`)** | **{s['e2e_wall_seconds']['median']:.1f}s** (**{s['wall_tph']['median']:.1f} TPH**, `[{s['wall_tph']['min']:.1f}..{s['wall_tph']['max']:.1f}]`, {s['wall_tph']['cv_pct']:.1f}%) |",
            f"| 4-Node NVMe Disk R / W Total (`GiB`) | **{s['disk_total_read_bytes']['median']/1073741824:.2f}** / **{s['disk_total_write_bytes']['median']/1073741824:.2f}** (P1: {s['disk_p1_read_bytes']['median']/1048576:.1f}/{s['disk_p1_write_bytes']['median']/1048576:.1f} MiB, P2: {s['disk_p2_read_bytes']['median']/1048576:.1f}/{s['disk_p2_write_bytes']['median']/1048576:.1f} MiB, P3: {s['disk_p3_read_bytes']['median']/1073741824:.2f}/{s['disk_p3_write_bytes']['median']/1073741824:.2f} GiB) |",
            f"| Client Mem Used Delta / Slab Delta (`MiB`) | {s['client_mem_used_delta_mib']['median']:.1f} / {s['client_slab_delta_mib']['median']:.1f} |",
            f"| `A355` Cross-Host Verify (64 ws + 3,200 bg/round) | **{p1_ver}** |\n",
            f"### Per-Trace Breakdown (All 8 Traces, `N={p1_n}` Medians)\n",
            "| Trace Case | P2 `disc_mean` (`s`) | P3 `replay_fs_mean` (`s`) | P3 `wall_app_mean` (`s`) | P3 `drain_max` (`s`) | **Merged P1+P2+P3 Active (`s`)** |",
            "|---|---:|---:|---:|---:|---:|",
        ]
        for case, ct in p1["per_trace_summary"].items():
            md.append(
                f"| `{case}` | {ct['p2_disc_mean_seconds']['median']:.2f} | **{ct['p3_replay_fs_mean_seconds']['median']:.2f}** "
                f"| {ct['p3_wall_app_mean_seconds']['median']:.1f} | {ct['p3_drain_max_seconds']['median']:.2f} "
                f"| **{ct['p1_p2_p3_merged_active_seconds']['median']:.2f}** |"
            )
        md.append("")

    p2 = summary.get("part2_ml_32a") or {}
    if p2.get("stats"):
        s = p2["stats"]
        p2_n = len(p2.get("rounds") or [])
        p2_ver = f"PASS ({p2_n}/{p2_n})" if p2.get("all_verified") else "FAIL"
        md += [
            "## Part 2: Ceph RBD Clone + ext4 -- 32-Agent ML Rollouts (aligned to `supp-osdi-019` `table9-ml-agent` / Fig. 8a)\n",
            f"- Scale: `32` concurrent slots, `64` trials/round, `2.15 GiB` dataset + `20K` files, Seeds: `{p2['seeds']}` (`N={len(p2['seeds'])}`)",
            f"- Base RBD Prep (`dataset@s1` + `ws_base@s1`): `base_prep_seconds = {s['base_prep_seconds']['median']:.2f}s`\n",
            "| Metric | Median (`[min..max]`, CV%) |",
            "|---|---:|",
            f"| `workspace_prepare_seconds` (`clone_cli` + `map_mount`) | **{s['workspace_prepare_seconds']['median']:.3f}s** ({s['clone_cli_seconds']['median']:.3f}s + {s['map_mount_seconds']['median']:.3f}s, CV={s['workspace_prepare_seconds']['cv_pct']:.1f}%) |",
            f"| `step_b_median_s` (P50 / P99 `ms`) | **{s['step_b_median_s']['median']:.2f}s** ({s['step_b_p50_ms']['median']:.3f} / {s['step_b_p99_ms']['median']:.3f} ms) |",
            f"| `step_c_median_s` (P50 / P99 `ms`) | **{s['step_c_median_s']['median']:.2f}s** ({s['step_c_p50_ms']['median']:.3f} / {s['step_c_p99_ms']['median']:.3f} ms) |",
            f"| `step_d_median_s` (P50 / P99 `ms`) | **{s['step_d_median_s']['median']:.2f}s** ({s['step_d_p50_ms']['median']:.3f} / {s['step_d_p99_ms']['median']:.3f} ms) |",
            f"| `active_run_seconds` | **{s['active_run_seconds']['median']:.2f}s** (`[{s['active_run_seconds']['min']:.2f}..{s['active_run_seconds']['max']:.2f}]`, {s['active_run_seconds']['cv_pct']:.1f}%) |",
            f"| `upload_drain_max_seconds` (`sync -f`) | **{s['upload_drain_max_seconds']['median']:.3f}s** |",
            f"| **`total_seconds` (`tasks_per_hour`)** | **{s['total_seconds']['median']:.2f}s** (**{s['tasks_per_hour']['median']:.1f} TPH**, `[{s['tasks_per_hour']['min']:.1f}..{s['tasks_per_hour']['max']:.1f}]`, {s['tasks_per_hour']['cv_pct']:.1f}%) |",
            f"| 4-Node NVMe Disk R / W (`MiB`, run / total) | **{s['run_disk_read_bytes']['median']/1048576:.1f} / {s['run_disk_write_bytes']['median']/1048576:.1f}** (total {s['diskstats_read_bytes']['median']/1048576:.1f} / {s['diskstats_write_bytes']['median']/1048576:.1f}) |",
            f"| Client Worker RSS / Host Mem Used Delta / Slab Delta (`MiB`) | {s['client_worker_rss_mib']['median']:.1f} / {s['client_mem_used_delta_mib']['median']:.1f} / {s['client_slab_delta_mib']['median']:.1f} |",
            f"| `A355` Cross-Host Verify (all 32 workspaces) | **{p2_ver}** |\n",
        ]

    p3 = summary.get("part3_fio_01io") or {}
    if p3.get("workloads"):
        md += [
            "## Part 3: Ceph RBD + ext4 -- 8-Worker `direct=1` `fio` Basic Block I/O (aligned to `supp-osdi-015` / Table 4)\n",
            "| Workload | BW `MiB/s` (`[min..max]`, CV%) | Eff BW incl. `sync` (`MiB/s`) | kIOPS | P50 / P99 (`ms`) | `sync` Drain (`s`) | NVMe R / W (`MiB`) | Verify |",
            "|---|---|---:|---:|---:|---:|---:|:---:|",
        ]
        for lbl, nice in [
            ("sequential-read-1024k", "1M Seq Read"),
            ("sequential-write-1024k", "1M Seq Write"),
            ("random-read-4k", "4K Rand Read"),
            ("random-write-4k", "4K Rand Write"),
        ]:
            w = p3["workloads"].get(lbl)
            if not w:
                continue
            md.append(
                f"| {nice} | **{w['bw_mib_s']['median']:.2f}** (`[{w['bw_mib_s']['min']:.2f}..{w['bw_mib_s']['max']:.2f}]`, {w['bw_mib_s']['cv_pct']:.1f}%) "
                f"| {w['effective_total_bw_mib_s']['median']:.2f} | {w['kiops']['median']:.2f} "
                f"| {w['p50_ms']['median']:.2f} / {w['p99_ms']['median']:.2f} "
                f"| {w['sync_drain_seconds']['median']:.3f} "
                f"| {w['nvme_read_bytes']['median']/1048576:.1f} / {w['nvme_write_bytes']['median']/1048576:.1f} "
                f"| {'PASS' if w['all_verified'] else 'FAIL'} |"
            )
        md.append("")

    pj = summary.get("brewfs_pjdfstest_postfix_record") or {}
    if pj:
        md += [
            "## Appendix: Post-Fix BrewFS `pjdfstest` Verification Record (`238/238`, `0` Failed)\n",
            f"- Verified (UTC): `{pj['verified_utc']}`",
            f"- Mode: {pj['workspace_mode']}",
            f"- Result: **`{pj['files_passed']}/{pj['files_total']}` files (`{pj['pass_rate_files_pct']:.1f}%`)**, "
            f"**`{pj['assertions_passed']}` PASS + `{pj['assertions_todo_linux_expected']}` Linux-expected TODO / `{pj['assertions_total']}` assertions (`fail = {pj['assertions_failed']}`)**, "
            f"`chmod`: `{pj['chmod_category']['files_passed']}/{pj['chmod_category']['files_total']}` (`{pj['chmod_category']['assertions_passed']}/{pj['chmod_category']['assertions_total']}`), "
            f"`chmod/12.t`: `{pj['chmod_12_t']['tests_passed']}/{pj['chmod_12_t']['tests_total']} PASS`, elapsed `{pj['elapsed_seconds']}s`.",
            f"- Fix: {pj['fix_summary']}\n",
        ]
    return "\n".join(md) + "\n"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--part", choices=["fio", "ml", "replay", "all"], default="all")
    ap.add_argument("--rounds", type=int, choices=[1, 2, 3], default=3)
    ap.add_argument("--smoke", action="store_true")
    args = ap.parse_args()

    t0 = time.monotonic()
    sum_path = OUT_DIR / "summary.json"
    summary = (
        json.loads(sum_path.read_text(encoding="utf-8"))
        if sum_path.exists()
        else {
            "experiment": "supp-osdi-024-ceph-rbd-e2e-fio",
            "zero_hash_direct_byte_verify": True,
            "brewfs_pjdfstest_postfix_record": BREWFS_PJDFSTEST_POSTFIX_RECORD,
        }
    )
    summary["brewfs_pjdfstest_postfix_record"] = BREWFS_PJDFSTEST_POSTFIX_RECORD

    start_ceph_and_init_pool()
    try:
        # Execute fast -> slow: Part 3 (fio) -> Part 2 (32A ML) -> Part 1 (64A Replay)
        if args.part in ("fio", "all"):
            summary["part3_fio_01io"] = run_part3_fio(smoke=args.smoke, n_rounds=args.rounds)
            summary["timestamp_utc"] = datetime.now(timezone.utc).isoformat()
            save_json(sum_path, summary)
            (OUT_DIR / "REPORT.md").write_text(build_report_md(summary), encoding="utf-8")

        if args.part in ("ml", "all"):
            summary["part2_ml_32a"] = run_part2_ml_32a(smoke=args.smoke, n_rounds=args.rounds)
            summary["timestamp_utc"] = datetime.now(timezone.utc).isoformat()
            save_json(sum_path, summary)
            (OUT_DIR / "REPORT.md").write_text(build_report_md(summary), encoding="utf-8")

        if args.part in ("replay", "all"):
            summary["part1_replay_64a_100k"] = run_part1_replay_64a(smoke=args.smoke, n_rounds=args.rounds)
            summary["timestamp_utc"] = datetime.now(timezone.utc).isoformat()
            save_json(sum_path, summary)
            (OUT_DIR / "REPORT.md").write_text(build_report_md(summary), encoding="utf-8")
    finally:
        stop_ceph_and_cleanup_pool()
        print("\n[FINAL-RESTORE] Restoring clean Dynamic RustFS :9000...", flush=True)
        try:
            clean6.wipe_both_rustfs_and_start("dynamic", "s024-final-restore")
            exp1.set_dynamic_rustfs_layout_gates(block_hint_enable=True, quantum_enable=True)
            s015.drop_all_6_nodes()
        except Exception as exc:
            print(f"[WARN] Final restore error: {exc}", flush=True)

    summary["elapsed_seconds"] = round(time.monotonic() - t0, 2)
    summary["timestamp_utc"] = datetime.now(timezone.utc).isoformat()
    save_json(sum_path, summary)
    (OUT_DIR / "REPORT.md").write_text(build_report_md(summary), encoding="utf-8")
    print(f"\n=== SUPP-024 COMPLETE ({summary['elapsed_seconds']}s) -> {sum_path} ===", flush=True)


if __name__ == "__main__":
    main()
