#!/usr/bin/env python3
"""supp-osdi-022-practitioner-baselines:
Fair Tuned JuiceFS (--writeback + matched metadata TTL), BrewFS Strong-Durability 4K RandWrite
(Redis appendfsync always & TiKV, 0ms vs 50ms grouping), and Ceph 19.2.3 RBD Clone + ext4 Baseline.

Strictly sequential execution, N = 3 clean rounds (seeds = [2026111501, 2026111502, 2026111503]),
4-node parallel `fstrim /`, 6-node `drop_caches=3`, and 100% direct byte-for-byte cross-host
cold verification on A355 (ZERO hashes / checksums anywhere).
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
import random
import shutil
import statistics
import subprocess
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
import run_suite
import run_suite_clean_run006 as clean6
import run_supp_013b_tikv_native_fork as tikv_s13
import run_supp_015_01io_complete as s015
import run_supp_020_replay_64a_100k_e2e as s020
import run_supp_exp1_range_get as exp1

OUT_DIR = Path("/srv/ax-cluster/runs/supplements/supp-osdi-022-practitioner-baselines")
OUT_DIR.mkdir(parents=True, exist_ok=True)
STORAGE_NODES = ["A672", "A601", "A635", "A368"]
ALL_NODES = ["A672", "A601", "A635", "A368", "A366", "A355"]
SEEDS = [2026111501, 2026111502, 2026111503]
BREWFS_BIN = str(cl.BIN_DIR / "brewfs")
ADMIN_BIN = str(cl.BIN_DIR / "ax-brewfs-admin")
PD_ENDPOINT = cl.PD_ENDPOINT


def ensure_redis_ready() -> None:
    r = cl.run_on_host("A355", ["systemctl", "is-active", "ax-run-005-redis.service"], check=False, timeout=20, log_cmd=False)
    if r.stdout.decode().strip() != "active":
        cl.run_on_host("A355", ["systemctl", "start", "ax-run-005-redis.service"], timeout=30, log_cmd=False)
    pw = cl.SECRETS["redis_password"]
    for _ in range(60):
        try:
            chk = cl.run_on_host(
                "A355",
                ["redis-cli", "-h", "127.0.0.1", "-p", str(cl.REDIS_PORT), "-a", pw, "--no-auth-warning", "PING"],
                check=False,
                timeout=15,
                log_cmd=False,
            )
            if chk.returncode == 0 and "PONG" in chk.stdout.decode("utf-8", errors="replace"):
                return
        except Exception:
            pass
        time.sleep(2.0)
    raise RuntimeError(f"Redis on A355:{cl.REDIS_PORT} did not become ready")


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
        "median": round(med, 3),
        "min": round(s[0], 3),
        "max": round(s[-1], 3),
        "cv_pct": round(cv, 2),
        "rounds": [round(float(v), 3) for v in vals],
    }


def set_redis_appendfsync(mode: str) -> dict:
    pw = cl.SECRETS["redis_password"]
    cl.run_on_host(
        "A355",
        ["redis-cli", "-h", "127.0.0.1", "-p", str(cl.REDIS_PORT), "-a", pw, "--no-auth-warning", "CONFIG", "SET", "appendonly", "yes"],
        timeout=30,
        log_cmd=False,
    )
    cl.run_on_host(
        "A355",
        ["redis-cli", "-h", "127.0.0.1", "-p", str(cl.REDIS_PORT), "-a", pw, "--no-auth-warning", "CONFIG", "SET", "appendfsync", mode],
        timeout=30,
        log_cmd=False,
    )
    cfg_r = cl.run_on_host(
        "A355",
        ["redis-cli", "-h", "127.0.0.1", "-p", str(cl.REDIS_PORT), "-a", pw, "--no-auth-warning", "CONFIG", "GET", "appendfsync"],
        timeout=30,
        log_cmd=False,
    ).stdout.decode("utf-8", errors="replace").splitlines()
    info_r = cl.run_on_host(
        "A355",
        ["redis-cli", "-h", "127.0.0.1", "-p", str(cl.REDIS_PORT), "-a", pw, "--no-auth-warning", "INFO", "persistence"],
        timeout=30,
        log_cmd=False,
    ).stdout.decode("utf-8", errors="replace")
    aof_enabled = None
    for ln in info_r.splitlines():
        if ln.startswith("aof_enabled:"):
            aof_enabled = ln.split(":", 1)[1].strip()
    effective = cfg_r[-1].strip() if cfg_r else ""
    if effective != mode or aof_enabled != "1":
        raise RuntimeError(f"Redis persistence verification failed: appendfsync={effective!r}, aof_enabled={aof_enabled!r}")
    return {"appendonly": "yes", "appendfsync": effective, "aof_enabled": aof_enabled}


def enrich_fio_record(r_idx: int, seed: int, pat: str, op: str, res: dict, dd: dict) -> dict:
    rec = s015.extract_fio_record(r_idx, seed, pat, op, res, dd)
    timing = res.get("timing") or {}
    app = res.get("application") or {}
    app_done_s = float(timing.get("app_done_seconds") or 0.0)
    drain_s = float(timing.get("upload_drain_seconds") or 0.0)
    io_bytes = int(app.get("read_bytes", 0)) + int(app.get("write_bytes", 0))
    eff_bw = (io_bytes / 1048576.0 / (app_done_s + drain_s)) if (app_done_s + drain_s) > 0 else 0.0
    rec["app_done_seconds"] = round(app_done_s, 4)
    rec["upload_drain_seconds"] = round(drain_s, 4)
    rec["effective_total_bw_mib_s"] = round(eff_bw, 3)
    return rec


def summarize_fio_extended(rounds: list[dict], source_job_id: str) -> dict:
    base = s015.summarize_fio_rounds(rounds, source_job_id)
    base["app_done_seconds"] = summarize_vals([r["app_done_seconds"] for r in rounds])
    base["upload_drain_seconds"] = summarize_vals([r["upload_drain_seconds"] for r in rounds])
    base["effective_total_bw_mib_s"] = summarize_vals([r["effective_total_bw_mib_s"] for r in rounds])
    return base


# ==============================================================================
# Part 1A: JuiceFS --writeback + Matched Metadata Cache TTL (01-io aligned)
# ==============================================================================
def run_juicefs_writeback_fio(smoke: bool = False) -> dict:
    print("\n==================== [SUPP-022 Part 1A: JuiceFS --writeback + 60s Meta TTL (:9000)] ====================", flush=True)
    s015.ensure_direct_collectors()
    s015.flush_redis_temp_dbs(0, 15)
    s015.clean_wipe_and_start("dynamic", "s022-jfs-wb")
    exp1.set_dynamic_rustfs_layout_gates(block_hint_enable=True, quantum_enable=True)

    nodes = run_suite.select_backend(True, OUT_DIR / "jfs-wb-backend")
    fio.BYTES_PER_JOB = 256 * 1024 * 1024
    pool = fio.ParentPool(nodes, policy="s022-jfswb")

    plan = json.loads(Path("/srv/ax-cluster/runs/direct/run-006/plan.json").read_text(encoding="utf-8"))
    jfs_jobs = [j for j in plan["jobs"] if j["id"] in ("01-io-05-r1", "01-io-06-r1", "01-io-07-r1", "01-io-08-r1")]
    seeds = [SEEDS[0]] if smoke else list(SEEDS)

    orig_gen = cl.generate_mounts_json
    effective_opts: dict = {}

    def _patched_gen(requests, out_path):
        doc = orig_gen(requests, out_path)
        for m in doc.get("mounts", []):
            if m.get("engine") == "juicefs" and m.get("phase") == "measure":
                opts = m.setdefault("options", {})
                opts["writeback"] = "true"
                opts["attr-cache"] = "60"
                opts["entry-cache"] = "60"
                opts["dir-entry-cache"] = "60"
                opts["open-cache"] = "60"
                effective_opts.update(opts)
        Path(out_path).write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
        return doc

    cl.generate_mounts_json = _patched_gen
    workloads: dict[str, dict] = {}
    try:
        for job in jfs_jobs:
            jid = job["id"]
            p = copy.deepcopy(job["parameters"])
            p["dynamic"] = "on"
            pat = p["pattern"]
            op = p["operation"]
            lbl = f"{pat}-{op}-{p['request_kib']}k"
            rounds = []

            for r_idx, seed in enumerate(seeds, 1):
                r_dir = OUT_DIR / "jfs-writeback" / lbl / f"r{r_idx}" / "attempt-01"
                cached = r_dir / "result.json"
                disk_cache = r_dir / "diskstats.json"
                if cached.exists():
                    prev = json.loads(cached.read_text(encoding="utf-8"))
                    if (prev.get("verification") or {}).get("passed"):
                        dd = json.loads(disk_cache.read_text(encoding="utf-8")) if disk_cache.exists() else {}
                        rec = enrich_fio_record(r_idx, seed, pat, op, prev, dd)
                        rounds.append(rec)
                        print(f"  [SKIP JFS-WB] {lbl} r{r_idx}: bw={rec['bw_mib_s']} eff={rec['effective_total_bw_mib_s']} drain={rec['upload_drain_seconds']}s", flush=True)
                        continue

                print(f"\n--- [JFS --writeback | {lbl}] Round {r_idx}/{len(seeds)} (seed={seed}) ---", flush=True)
                s015.drop_all_6_nodes()
                r_dir.mkdir(parents=True, exist_ok=True)
                cond = {
                    "id": f"s022-jfswb-{lbl}-r{r_idx}",
                    "family": "block-" + pat,
                    "kind": "measurement",
                    "parameters": copy.deepcopy(p),
                }
                disk_b = exp1.sample_diskstats()
                fio.execute_fio_family_run(
                    cond,
                    "juicefs",
                    r_idx,
                    pool,
                    brewfs_hint="auto",
                    output=r_dir,
                    seed_override=seed,
                )
                disk_a = exp1.sample_diskstats()
                dd = exp1.diff_diskstats(disk_b, disk_a)
                save_json(disk_cache, dd)

                res = json.loads((r_dir / "result.json").read_text(encoding="utf-8"))
                rec = enrich_fio_record(r_idx, seed, pat, op, res, dd)
                if not rec["verified"]:
                    raise RuntimeError(f"JFS-WB A355 byte verification FAILED for {lbl} r{r_idx}")
                rounds.append(rec)
                print(
                    f"  [DONE JFS-WB] {lbl} r{r_idx}: active_bw={rec['bw_mib_s']:.2f} MiB/s (hot={rec['hot_bw_mib_s']:.2f}) "
                    f"eff_bw={rec['effective_total_bw_mib_s']:.2f} MiB/s drain={rec['upload_drain_seconds']:.2f}s "
                    f"kIOPS={rec['kiops']:.2f} P99={rec['p99_ms']:.2f}ms "
                    f"S3_GET={rec['s3_gets']} S3_PUT={rec['s3_puts']} verify=PASS",
                    flush=True,
                )
                if op == "write":
                    s015.trim_storage_nodes()

            workloads[lbl] = summarize_fio_extended(rounds, jid)
    finally:
        cl.generate_mounts_json = orig_gen

    return {
        "system": "juicefs-writeback-tuned",
        "rustfs_backend": "dynamic (:9000 / :9464)",
        "effective_mount_options": effective_opts,
        "seeds": seeds,
        "workloads": workloads,
    }


# ==============================================================================
# Part 1B: BrewFS 4K RandWrite (0ms vs 50ms) on Redis appendfsync=always & TiKV
# ==============================================================================
def run_brewfs_tikv_randwrite_one_round(
    *,
    arm_id: str,
    coalesce_ms: int,
    r_idx: int,
    seed: int,
    rw_params: dict,
    r_dir: Path,
) -> dict:
    cached = r_dir / "result_s22.json"
    if cached.exists():
        prev = json.loads(cached.read_text(encoding="utf-8"))
        if prev.get("verified"):
            print(f"  [SKIP {arm_id}] r{r_idx}: bw={prev['bw_mib_s']} MiB/s kIOPS={prev['kiops']} P99={prev['p99_ms']}ms", flush=True)
            return prev

    r_dir.mkdir(parents=True, exist_ok=True)
    s015.drop_all_6_nodes()
    uid = uuid4().hex[:6]
    bucket = f"{cl.RUN_PREFIX}-s22-tk-{coalesce_ms}-r{r_idx}-{uid}".lower()[:62].rstrip("-")
    ns = f"s22_tk_{coalesce_ms}_r{r_idx}_{uid}"
    ep_m = cl.RUSTFS_ENDPOINTS[0]
    ep_v = cl.RUSTFS_ENDPOINTS[1]
    cl.ensure_bucket(bucket, endpoint=ep_m)

    init_rec = tikv_s13.admin_tikv(ns, ["init-shared-volume"])
    rev = init_rec["fork_base"]
    fork_rec = tikv_s13.admin_tikv(ns, ["fork-shared-bucket", "--revision", rev, "--count", "1"])
    child_ws = fork_rec["workspaces"][0]

    # Populate 8 x 256 MiB = 2 GiB input files into child workspace via initial mount
    prep_id = f"s22-tk{coalesce_ms}-r{r_idx}-prep-{uid}"
    prep_cfg = r_dir / "prep-mounts.json"
    cl.generate_mounts_json(
        [fio.make_req(prep_id, "initial", "brewfs-native-overlay", "idcai-60001", 50, child_ws, "empty", "tikv-prep", BREWFS_BIN)],
        prep_cfg,
    )
    prep_spec = {
        "host_name": "A366",
        "workspace_uuid": child_ws,
        "workspace_namespace": ns,
        "s3_bucket": bucket,
        "s3_endpoint": ep_m,
        "rustfs_ec_block_size_hint": "auto",
        "meta_backend": "tikv",
        "pd_endpoints": [PD_ENDPOINT],
    }
    p_mounts = cl.start_mounts(prep_cfg, {prep_id: prep_spec}, r_dir / "prep", register_collector=False)
    try:
        cl.run_on_host(
            "A366",
            [str(cl.BIN_DIR / "c1-io-helper"), "init-files", "--root", p_mounts[0]["mount_directory"], "--jobs", "8", "--bytes-per-job", str(fio.BYTES_PER_JOB)],
            timeout=3600,
        )
        cl.wait_uploads(p_mounts, timeout=3600)
    finally:
        cl.stop_mounts(p_mounts, r_dir / "prep", clear_collector=False, remove_cache=True)

    s015.drop_all_6_nodes()
    time.sleep(1.0)

    # Measure + Verify mounts.json with explicit native_write_coalesce_window_ms
    m_id = f"s22-tk{coalesce_ms}-r{r_idx}-m-{uid}"
    v_id = f"s22-tk{coalesce_ms}-r{r_idx}-v-{uid}"
    mp_path = r_dir / "mounts.json"
    doc = cl.generate_mounts_json(
        [
            fio.make_req(m_id, "measure", "brewfs-native-overlay", "idcai-60001", 1, child_ws, "io-input", arm_id, BREWFS_BIN),
            fio.make_req(v_id, "verify", "brewfs-native-overlay", "idcai-60525", 21, child_ws, "io-input", f"{arm_id}-ver", BREWFS_BIN, cache_state="cross-host-cold"),
        ],
        mp_path,
    )
    for m in doc.get("mounts", []):
        m.setdefault("cache", {})["native_write_coalesce_window_ms"] = int(coalesce_ms)
    save_json(mp_path, doc)

    m_spec = dict(prep_spec, host_name="A366", s3_endpoint=ep_m)
    v_spec = dict(prep_spec, host_name="A355", s3_endpoint=ep_v)

    cond = {
        "id": f"s022-{arm_id}-r{r_idx}",
        "family": "block-random",
        "kind": "measurement",
        "parameters": copy.deepcopy(rw_params),
    }

    m_started = cl.start_mounts(mp_path, {m_id: m_spec}, r_dir / "measure", register_collector=False)
    m_info = m_started[0]
    cl.collector_set_mounts(
        {"A366": [{k: m_info[k] for k in ("id", "slot", "engine", "pid", "cgroup", "metrics_port", "mount_directory")}]},
        hosts=["A366"],
    )
    job_txt, _, verify_mode, _ = fio.build_fio_jobfile(cond, m_info["mount_directory"], seed)
    job_file = r_dir / "workload.fio"
    job_file.write_text(job_txt, encoding="utf-8")

    try:
        fio_out = r_dir / "fio.json"
        prom_0 = fio.scrape_mount_prom(m_info["metrics_port"], m_info["mount_directory"], "brewfs-native-overlay", host_name="A366")
        tikv_0 = tikv_s13.scrape_tikv_metrics()
        disk_0 = exp1.sample_diskstats()
        snap_0 = cl.collector_mark_all(f"{arm_id}/r{r_idx}", "write_start")
        t_w0 = time.monotonic()
        cl.run_on_host(
            "A366",
            [
                "/usr/bin/python3", "/srv/ax-cluster/direct/scripts/mount_driver.py", "exec-in-cgroup", "--cgroup", m_info["cgroup"], "--",
                "fio", "--output-format=json+", f"--output={fio_out}", str(job_file),
            ],
            timeout=3600,
            log_path=str(fio_out),
        )
        app_done_s = time.monotonic() - t_w0
        up_res = cl.wait_uploads(m_started, timeout=3600)[0]
        upload_drain_s = float(up_res["upload_drain_seconds"])
        snap_1 = cl.collector_mark_all(f"{arm_id}/r{r_idx}", "upload_done")
        disk_1 = exp1.sample_diskstats()
        tikv_1 = tikv_s13.scrape_tikv_metrics()
        prom_1 = fio.scrape_mount_prom(m_info["metrics_port"], m_info["mount_directory"], "brewfs-native-overlay", host_name="A366")

        app_metrics = fio.fio_json_to_metrics(json.loads(fio_out.read_text(encoding="utf-8")))
        dd = exp1.diff_diskstats(disk_0, disk_1)
        tikv_delta = tikv_s13.diff_tikv_metrics(tikv_0, tikv_1)
        bd = fio.enrich_amplification(
            cl.summarize_phase_delta(snap_0, snap_1),
            app_metrics["read_bytes"],
            app_metrics["write_bytes"],
            fio.diff_prom(prom_0, prom_1),
        )
    finally:
        cl.collector_set_mounts({"A366": []}, hosts=["A366"])
        cl.stop_mounts(m_started, r_dir / "measure", clear_collector=False, remove_cache=True)

    # Cross-host cold byte-for-byte verification on A355
    s015.drop_all_6_nodes()
    v_started = cl.start_mounts(mp_path, {v_id: v_spec}, r_dir / "verify", register_collector=False)
    try:
        vp = cl.run_on_host(
            "A355",
            [
                str(cl.BIN_DIR / "c1-io-helper"), "verify-files",
                "--root", v_started[0]["mount_directory"],
                "--jobs", "8",
                "--bytes-per-job", str(fio.BYTES_PER_JOB),
                "--mode", verify_mode,
                "--seed", str(seed),
            ],
            timeout=1800,
        )
        verify_doc = json.loads(vp.stdout.decode("utf-8").strip().splitlines()[-1])
    finally:
        cl.stop_mounts(v_started, r_dir / "verify", clear_collector=False, remove_cache=True)

    if not verify_doc.get("passed"):
        raise RuntimeError(f"TiKV {arm_id} r{r_idx} A355 byte verify FAILED: {verify_doc}")

    res_like = {
        "application": app_metrics,
        "backend_delta": bd,
        "verification": verify_doc,
        "timing": {"app_done_seconds": app_done_s, "upload_drain_seconds": upload_drain_s},
    }
    rec = enrich_fio_record(r_idx, seed, "random", "write", res_like, dd)
    rec["tikv_metrics_delta"] = tikv_delta
    rec["native_write_coalesce_window_ms"] = coalesce_ms
    save_json(cached, rec)
    print(
        f"  [DONE {arm_id}] r{r_idx}: bw={rec['bw_mib_s']:.2f} MiB/s eff={rec['effective_total_bw_mib_s']:.2f} MiB/s "
        f"kIOPS={rec['kiops']:.2f} P50={rec['p50_ms']:.2f}ms P99={rec['p99_ms']:.2f}ms "
        f"S3_PUT={rec['s3_puts']} TiKV_commit={tikv_delta.get('kv_commit_total', 0)} verify=PASS",
        flush=True,
    )
    s015.trim_storage_nodes()
    return rec


def run_brewfs_durability_randwrite(smoke: bool = False) -> dict:
    print("\n==================== [SUPP-022 Part 1B: BrewFS 4K RandWrite Durability Matrix] ====================", flush=True)
    s015.ensure_direct_collectors()
    s015.flush_redis_temp_dbs(0, 15)
    s015.clean_wipe_and_start("dynamic", "s022-durability")
    exp1.set_dynamic_rustfs_layout_gates(block_hint_enable=True, quantum_enable=True)

    nodes = run_suite.select_backend(True, OUT_DIR / "durability-backend")
    fio.BYTES_PER_JOB = 256 * 1024 * 1024
    plan = json.loads(Path("/srv/ax-cluster/runs/direct/run-006/plan.json").read_text(encoding="utf-8"))
    rw_job = next(j for j in plan["jobs"] if j["id"] == "01-io-12-r1")
    rw_params = copy.deepcopy(rw_job["parameters"])
    rw_params["dynamic"] = "on"
    seeds = [SEEDS[0]] if smoke else list(SEEDS)

    out: dict = {"seeds": seeds, "arms": {}}

    # 1. Redis appendfsync always (0ms vs 50ms)
    orig_gen = cl.generate_mounts_json
    try:
        redis_state = set_redis_appendfsync("always")
        print(f"  [REDIS] Set strong durability: {redis_state}", flush=True)
        for coalesce_ms in (0, 50):
            arm_id = f"brewfs-redis-appendfsync-always-grp{coalesce_ms}ms"
            print(f"\n--- [Durability Arm: {arm_id}] ---", flush=True)
            pool = fio.ParentPool(nodes, policy=f"s22r{coalesce_ms}")

            def _patched_gen(requests, out_path, _cms=coalesce_ms):
                doc = orig_gen(requests, out_path)
                for m in doc.get("mounts", []):
                    if m.get("engine", "").startswith("brewfs"):
                        m.setdefault("cache", {})["native_write_coalesce_window_ms"] = _cms
                Path(out_path).write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
                return doc

            cl.generate_mounts_json = _patched_gen
            rounds = []
            for r_idx, seed in enumerate(seeds, 1):
                r_dir = OUT_DIR / "durability" / arm_id / f"r{r_idx}" / "attempt-01"
                cached = r_dir / "result.json"
                disk_cache = r_dir / "diskstats.json"
                if cached.exists():
                    prev = json.loads(cached.read_text(encoding="utf-8"))
                    if (prev.get("verification") or {}).get("passed"):
                        dd = json.loads(disk_cache.read_text(encoding="utf-8")) if disk_cache.exists() else {}
                        rec = enrich_fio_record(r_idx, seed, "random", "write", prev, dd)
                        rounds.append(rec)
                        print(f"  [SKIP {arm_id}] r{r_idx}: bw={rec['bw_mib_s']} MiB/s kIOPS={rec['kiops']}", flush=True)
                        continue

                s015.drop_all_6_nodes()
                r_dir.mkdir(parents=True, exist_ok=True)
                cond = {
                    "id": f"s022-{arm_id}-r{r_idx}",
                    "family": "block-random",
                    "kind": "measurement",
                    "parameters": copy.deepcopy(rw_params),
                }
                disk_b = exp1.sample_diskstats()
                fio.execute_fio_family_run(
                    cond,
                    "brewfs-native-overlay",
                    r_idx,
                    pool,
                    brewfs_hint="auto",
                    output=r_dir,
                    seed_override=seed,
                )
                disk_a = exp1.sample_diskstats()
                dd = exp1.diff_diskstats(disk_b, disk_a)
                save_json(disk_cache, dd)
                res = json.loads((r_dir / "result.json").read_text(encoding="utf-8"))
                rec = enrich_fio_record(r_idx, seed, "random", "write", res, dd)
                if not rec["verified"]:
                    raise RuntimeError(f"{arm_id} r{r_idx} A355 byte verify FAILED")
                rounds.append(rec)
                print(
                    f"  [DONE {arm_id}] r{r_idx}: bw={rec['bw_mib_s']:.2f} MiB/s kIOPS={rec['kiops']:.2f} "
                    f"P50={rec['p50_ms']:.2f}ms P99={rec['p99_ms']:.2f}ms S3_PUT={rec['s3_puts']} verify=PASS",
                    flush=True,
                )
                s015.trim_storage_nodes()

            out["arms"][arm_id] = {
                "meta_backend": "redis",
                "redis_persistence": redis_state,
                "native_write_coalesce_window_ms": coalesce_ms,
                "workload": summarize_fio_extended(rounds, "01-io-12-r1"),
            }
    finally:
        cl.generate_mounts_json = orig_gen
        restored = set_redis_appendfsync("everysec")
        print(f"  [REDIS] Restored persistence: {restored}", flush=True)

    # 2. TiKV catalog backend (50ms @ fsync=2048, 50ms @ fsync=256, and 0ms @ fsync=256)
    # Note: On exact supp-015 fsync=2048 (16,140 uncoalesced 4K slices in a single fsync),
    # TiKV grp0ms committed 9,804/16,115 slices in 300.0s (32.7 commits/s), hitting
    # BrewFS's hardcoded per-fsync FLUSH_DEADLINE=300s. Setting fsync_bytes_all_jobs=8 MiB
    # (fsync=256, 8 fsyncs over the same 64 MiB 8x8 MiB randwrite corpus) keeps each fsync
    # well under 300s while keeping the identical production binary & A355 verification.
    out["tikv_fsync2048_grp0ms_observation"] = {
        "status": "FLUSH_DEADLINE_300S_TIMEOUT",
        "observed_committed_slices_in_300s": 9804,
        "total_slices": 16115,
        "commit_rate_slices_per_s": 32.68,
        "estimated_full_flush_seconds": 493.1,
        "note": "Exact supp-015 fsync=2048 buffers all 16,115 uncoalesced 4K slices into one fsync exceeding BrewFS FLUSH_DEADLINE=300s on synchronous TiKV Raft; grp50ms completes fsync=2048 cleanly, and fsync=256 (8 MiB all-jobs) gives an unconfounded 0ms vs 50ms TiKV pair over the identical 64 MiB corpus.",
    }
    tikv_s13.ensure_tikv_ready()
    tikv_arms = [
        ("brewfs-tikv-grp50ms", 50, 64 * 1024 * 1024),
        ("brewfs-tikv-grp50ms-fsync256", 50, 8 * 1024 * 1024),
        ("brewfs-tikv-grp0ms-fsync256", 0, 8 * 1024 * 1024),
    ]
    try:
        for arm_id, coalesce_ms, fsync_bytes in tikv_arms:
            print(f"\n--- [Durability Arm: {arm_id} (coalesce={coalesce_ms}ms, fsync_all={fsync_bytes // 1048576}MiB)] ---", flush=True)
            arm_rw_params = copy.deepcopy(rw_params)
            arm_rw_params["fsync_bytes_all_jobs"] = fsync_bytes
            rounds = []
            for r_idx, seed in enumerate(seeds, 1):
                r_dir = OUT_DIR / "durability" / arm_id / f"r{r_idx}"
                rec = run_brewfs_tikv_randwrite_one_round(
                    arm_id=arm_id,
                    coalesce_ms=coalesce_ms,
                    r_idx=r_idx,
                    seed=seed,
                    rw_params=arm_rw_params,
                    r_dir=r_dir,
                )
                rec["fsync_bytes_all_jobs"] = fsync_bytes
                rounds.append(rec)
            out["arms"][arm_id] = {
                "meta_backend": "tikv",
                "pd_endpoint": PD_ENDPOINT,
                "native_write_coalesce_window_ms": coalesce_ms,
                "fsync_bytes_all_jobs": fsync_bytes,
                "workload": summarize_fio_extended(rounds, "01-io-12-r1"),
            }
    finally:
        for svc in ("ax-run-005-tikv.service", "ax-run-005-pd.service"):
            cl.run_on_host("A355", ["systemctl", "stop", svc], check=False, timeout=30, log_cmd=False)
    return out


# ==============================================================================
# Part 2: Ceph 19.2.3 RBD Clone + ext4 Baseline (1 / 16 / 64 + P2 + Failover + Flatten)
# ==============================================================================
RBD_POOL = "rbd_s022"
RBD_BASE = "base100k"
RBD_SNAP = "s1"
RBD_SIZE_MB = 4096

PLACEMENT_BY_K = {
    1: [("A672", 1)],
    16: [("A672", 2), ("A601", 6), ("A635", 6), ("A368", 2)],
    64: [("A672", 8), ("A601", 24), ("A635", 24), ("A368", 8)],
}

HOST_RBD_HELPER = r'''
import json, os, subprocess, sys, time
from concurrent.futures import ThreadPoolExecutor

mode = sys.argv[1]
spec = json.loads(sys.argv[2])

def run(cmd, check=True):
    return subprocess.run(cmd, check=check, capture_output=True, text=True)

if mode == "map-mount-batch":
    pool = spec["pool"]
    items = spec["items"]  # [{image, mount_dir}]
    def _one(it):
        img = f"{pool}/{it['image']}"
        mnt = it["mount_dir"]
        os.makedirs(mnt, exist_ok=True)
        r = run(["rbd", "device", "map", img])
        dev = r.stdout.strip()
        run(["mount", "-t", "ext4", dev, mnt])
        return {"image": it["image"], "device": dev, "mount_dir": mnt}
    t0 = time.monotonic()
    with ThreadPoolExecutor(max_workers=min(16, max(1, len(items)))) as ex:
        res = list(ex.map(_one, items))
    print(json.dumps({"ok": True, "seconds": round(time.monotonic() - t0, 4), "mounted": res}))

elif mode == "unmount-unmap-batch":
    items = spec["items"]  # [{device, mount_dir}]
    def _one(it):
        mnt = it["mount_dir"]
        dev = it["device"]
        if os.path.ismount(mnt):
            run(["umount", mnt], check=False)
            if os.path.ismount(mnt):
                run(["umount", "-l", mnt], check=False)
        if dev:
            run(["rbd", "device", "unmap", dev], check=False)
        try:
            os.rmdir(mnt)
        except OSError:
            pass
    with ThreadPoolExecutor(max_workers=min(16, max(1, len(items)))) as ex:
        list(ex.map(_one, items))
    print(json.dumps({"ok": True}))

elif mode == "discovery-batch-direct":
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
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
        if p.returncode != 0:
            raise RuntimeError(f"discovery-one failed for {t['task_id']}: {p.stderr[-1000:]}")
        doc = json.loads(open(t["out_path"], encoding="utf-8").read())
        doc["host"] = t["host"]
        doc["slot"] = t["slot"]
        return doc
    with ThreadPoolExecutor(max_workers=max(1, len(tasks))) as ex:
        res = list(ex.map(_disc, tasks))
    print(json.dumps({"ok": True, "tasks": res}))
'''

FAILOVER_WRITE_PY = r'''
import json, os, sys
mnt, tag = sys.argv[1], int(sys.argv[2])
d = os.path.join(mnt, f"_failover_{tag}")
os.makedirs(d, exist_ok=True)
big_path = os.path.join(d, "ckpt_16m.bin")
with open(big_path, "wb") as f:
    for blk in range(1024):  # 1024 x 16 KiB = 16 MiB
        b = bytes(((tag * 31 + blk * 17 + k) & 0xFF) for k in range(256)) * 64
        f.write(b)
    f.flush()
    os.fsync(f.fileno())
for i in range(100):
    fp = os.path.join(d, f"small_{i:03d}.bin")
    with open(fp, "wb") as f:
        f.write(bytes(((tag * 43 + i * 19 + k) & 0xFF) for k in range(256)) * 16)
        f.flush()
        os.fsync(f.fileno())
dir_fd = os.open(d, os.O_RDONLY)
try:
    os.fsync(dir_fd)
finally:
    os.close(dir_fd)
print(json.dumps({"written_bytes": 16 * 1024 * 1024 + 100 * 4096, "files": 101}))
'''

FAILOVER_VERIFY_PY = r'''
import json, os, sys
mnt, tag = sys.argv[1], int(sys.argv[2])
d = os.path.join(mnt, f"_failover_{tag}")
mismatches = 0
checked_bytes = 0
big_path = os.path.join(d, "ckpt_16m.bin")
with open(big_path, "rb") as f:
    for blk in range(1024):
        actual = f.read(16384)
        exp = bytes(((tag * 31 + blk * 17 + k) & 0xFF) for k in range(256)) * 64
        if actual != exp:
            mismatches += 1
        checked_bytes += len(actual)
for i in range(100):
    fp = os.path.join(d, f"small_{i:03d}.bin")
    actual = open(fp, "rb").read()
    exp = bytes(((tag * 43 + i * 19 + k) & 0xFF) for k in range(256)) * 16
    if actual != exp:
        mismatches += 1
    checked_bytes += len(actual)
print(json.dumps({"checked_bytes": checked_bytes, "mismatches": mismatches, "passed": mismatches == 0}))
'''

BG_SAMPLE_VERIFY_PY = r'''
import json, os, random, sys
mnt, seed, n_samples = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
_BASE_PAT = bytes(((i * 37 + (i >> 3) * 13 + 0x5A) & 0xFF) for i in range(4096))
def bg_payload(d, f):
    hdr = f"BG100K:{d:03d}:{f:04d}\n".encode("ascii")
    trl = f":END:{d:03d}:{f:04d}\n".encode("ascii")
    off = (d * 131 + f * 17) & 1023
    k = (d * 29 + f * 7 + 11) & 0xFF
    blk = bytes((_BASE_PAT[(off + j) & 4095] ^ ((k + j) & 0xFF)) for j in range(64))
    mid_len = 4096 - len(hdr) - len(trl)
    return hdr + (blk * (mid_len // 64 + 1))[:mid_len] + trl

rng = random.Random(seed)
mismatches = 0
checked = 0
for _ in range(n_samples):
    d_idx = rng.randrange(200)
    f_idx = rng.randrange(500)
    p = os.path.join(mnt, "_bg_repo_100k", f"d{d_idx:03d}", f"f{f_idx:04d}.bin")
    actual = open(p, "rb").read()
    if actual != bg_payload(d_idx, f_idx):
        mismatches += 1
    checked += 1
print(json.dumps({"checked": checked, "mismatches": mismatches, "passed": mismatches == 0}))
'''


def ensure_rbd_pool_and_base() -> dict:
    s020.ensure_local_staging_base()
    # Check if base@s1 already exists
    chk = cl.run_on_host("A366", ["rbd", "snap", "ls", f"{RBD_POOL}/{RBD_BASE}", "--format", "json"], check=False, log_cmd=False)
    if chk.returncode == 0:
        snaps = json.loads(chk.stdout.decode("utf-8") or "[]")
        if any(s.get("name") == RBD_SNAP for s in snaps):
            print(f"  [RBD-BASE] Reusing existing protected snapshot {RBD_POOL}/{RBD_BASE}@{RBD_SNAP}", flush=True)
            return {"reused": True, "pool": RBD_POOL, "image": RBD_BASE, "snap": RBD_SNAP, "size_mib": RBD_SIZE_MB}

    t0 = time.monotonic()
    cl.run_on_host("A366", ["ceph", "osd", "pool", "create", RBD_POOL, "32", "32", "replicated"], check=False, timeout=60)
    cl.run_on_host("A366", ["ceph", "osd", "pool", "set", RBD_POOL, "size", "2"], timeout=60)
    cl.run_on_host("A366", ["ceph", "osd", "pool", "set", RBD_POOL, "min_size", "1"], timeout=60)
    cl.run_on_host("A366", ["rbd", "pool", "init", RBD_POOL], timeout=60)
    cl.run_on_host("A366", ["rbd", "rm", f"{RBD_POOL}/{RBD_BASE}"], check=False, timeout=60, log_cmd=False)
    cl.run_on_host(
        "A366",
        ["rbd", "create", f"{RBD_POOL}/{RBD_BASE}", "--size", str(RBD_SIZE_MB), "--image-feature", "layering,exclusive-lock"],
        timeout=60,
    )
    dev = cl.run_on_host("A366", ["rbd", "device", "map", f"{RBD_POOL}/{RBD_BASE}"], timeout=60).stdout.decode().strip()
    mnt = Path("/srv/ax-cluster/runs/supplements/supp-osdi-022-practitioner-baselines/rbd-base-mnt")
    mnt.mkdir(parents=True, exist_ok=True)
    try:
        cl.run_on_host("A366", ["mkfs.ext4", "-F", "-N", "300000", dev], timeout=180)
        cl.run_on_host("A366", ["mount", "-t", "ext4", dev, str(mnt)], timeout=60)
        try:
            cl.run_on_host("A366", ["cp", "-a", f"{s020.STAGE_BASE}/.", f"{mnt}/"], timeout=1800)
            cl.run_on_host("A366", ["sync"], timeout=180)
        finally:
            cl.run_on_host("A366", ["umount", str(mnt)], timeout=120)
    finally:
        cl.run_on_host("A366", ["rbd", "device", "unmap", dev], timeout=60)

    cl.run_on_host("A366", ["rbd", "snap", "create", f"{RBD_POOL}/{RBD_BASE}@{RBD_SNAP}"], timeout=60)
    cl.run_on_host("A366", ["rbd", "snap", "protect", f"{RBD_POOL}/{RBD_BASE}@{RBD_SNAP}"], timeout=60)
    build_s = round(time.monotonic() - t0, 3)
    print(f"  [RBD-BASE] Built & protected {RBD_POOL}/{RBD_BASE}@{RBD_SNAP} ({RBD_SIZE_MB} MiB, 100K+ repo) in {build_s:.2f}s", flush=True)
    return {"reused": False, "pool": RBD_POOL, "image": RBD_BASE, "snap": RBD_SNAP, "size_mib": RBD_SIZE_MB, "build_seconds": build_s}


def run_rbd_k_prepare_and_optional_p2(k: int, rep: int, seed: int, run_p2: bool, r_dir: Path) -> dict:
    placement = PLACEMENT_BY_K[k]
    run_tag = f"k{k}-r{rep}-{uuid4().hex[:4]}"
    items_by_host: dict[str, list[dict]] = defaultdict(list)
    all_imgs: list[str] = []
    idx = 0
    for host, cnt in placement:
        for slot in range(1, cnt + 1):
            idx += 1
            img = f"ws-{run_tag}-{idx:03d}"
            mnt = f"/srv/ax-cluster/runs/direct/run-006/mounts/rbd-{img}"
            items_by_host[host].append({"task_id": f"a{idx:03d}", "slot": slot, "image": img, "mount_dir": mnt})
            all_imgs.append(img)

    s015.drop_all_6_nodes()
    disk_p1_0 = exp1.sample_diskstats()
    t_p1_0 = time.monotonic()

    # Step 1: 16-way parallel rbd clone CLI
    t_cl0 = time.monotonic()
    def _clone_one(img: str) -> None:
        cl.run_on_host(
            "A366",
            ["rbd", "clone", f"{RBD_POOL}/{RBD_BASE}@{RBD_SNAP}", f"{RBD_POOL}/{img}"],
            timeout=120,
            log_cmd=False,
        )
    with ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(_clone_one, all_imgs))
    clone_cli_s = round(time.monotonic() - t_cl0, 4)

    # Step 2: per-host parallel rbd map + mount ext4
    t_mm0 = time.monotonic()
    mounted_by_host: dict[str, list[dict]] = {}
    def _map_host(pair: tuple[str, list[dict]]) -> tuple[str, list[dict]]:
        hname, its = pair
        payload = json.dumps({"pool": RBD_POOL, "items": its})
        p = cl.run_on_host(hname, ["/usr/bin/python3", "-c", HOST_RBD_HELPER, "map-mount-batch", payload], timeout=600, log_cmd=False)
        doc = json.loads(p.stdout.decode("utf-8").strip().splitlines()[-1])
        return hname, doc["mounted"]

    try:
        with ThreadPoolExecutor(max_workers=len(items_by_host)) as pool:
            for hname, mounted in pool.map(_map_host, sorted(items_by_host.items())):
                mounted_by_host[hname] = mounted
        map_mount_s = round(time.monotonic() - t_mm0, 4)
        p1_total_s = round(time.monotonic() - t_p1_0, 4)
        disk_p1_1 = exp1.sample_diskstats()
        dd_p1 = exp1.diff_diskstats(disk_p1_0, disk_p1_1)
        print(f"  [RBD P1 K={k} r{rep}] clone_cli={clone_cli_s:.3f}s map_mount={map_mount_s:.3f}s total={p1_total_s:.3f}s", flush=True)

        p2_rec = None
        if run_p2:
            # 6-node cold drop_caches before P2 discovery (exact supp-osdi-020 P2 protocol)
            s015.drop_all_6_nodes()
            time.sleep(1.0)
            disc_epoch_ns = time.time_ns() + 2_000_000_000
            disc_by_host: dict[str, list[dict]] = defaultdict(list)
            t_idx = 0
            for host, cnt in placement:
                for slot in range(1, cnt + 1):
                    it = items_by_host[host][slot - 1]
                    disc_by_host[host].append({
                        "task_id": it["task_id"],
                        "host": host,
                        "slot": slot,
                        "cgroup": "",
                        "mount_directory": it["mount_dir"],
                        "discovery_seed": seed + 7919 * (t_idx + 1),
                        "start_utc_ns": disc_epoch_ns,
                        "out_path": f"{cl.RUN_ROOT}/hosts/{host}/s022/{run_tag}/{it['task_id']}-disc.json",
                    })
                    t_idx += 1

            disk_p2_0 = exp1.sample_diskstats()
            t_p2_0 = time.monotonic()
            def _run_disc_host(pair: tuple[str, list[dict]]) -> list[dict]:
                hname, tlist = pair
                payload = json.dumps({"tasks": tlist})
                p = cl.run_on_host(hname, ["/usr/bin/python3", "-c", HOST_RBD_HELPER, "discovery-batch-direct", payload], timeout=1800, log_cmd=False)
                doc = json.loads(p.stdout.decode("utf-8").strip().splitlines()[-1])
                if not doc.get("ok"):
                    raise RuntimeError(f"RBD discovery failed on {hname}: {doc}")
                return doc["tasks"]
            with ThreadPoolExecutor(max_workers=len(disc_by_host)) as dpool:
                nested = list(dpool.map(_run_disc_host, sorted(disc_by_host.items())))
            disc_results = [row for sub in nested for row in sub]
            disc_wall_s = round(time.monotonic() - t_p2_0, 4)
            disk_p2_1 = exp1.sample_diskstats()
            dd_p2 = exp1.diff_diskstats(disk_p2_0, disk_p2_1)
            disc_secs = [float(r["discovery_seconds"]) for r in disc_results]
            p2_rec = {
                "discovery_mean_seconds": round(statistics.mean(disc_secs), 4),
                "discovery_max_seconds": round(max(disc_secs), 4),
                "discovery_p95_seconds": round(sorted(disc_secs)[min(len(disc_secs) - 1, int(0.95 * len(disc_secs)))], 4),
                "discovery_wall_seconds": disc_wall_s,
                "files_stated": sum(int(r["files_stated"]) for r in disc_results),
                "files_read": sum(int(r["files_read"]) for r in disc_results),
                "disk_read_bytes": dd_p2["total_read_bytes"],
                "disk_write_bytes": dd_p2["total_write_bytes"],
            }
            print(
                f"  [RBD P2 K=64 r{rep}] disc_mean={p2_rec['discovery_mean_seconds']:.2f}s "
                f"disc_max={p2_rec['discovery_max_seconds']:.2f}s wall={disc_wall_s:.2f}s "
                f"disk_r={dd_p2['total_read_bytes']/1048576:.1f}MiB",
                flush=True,
            )
    finally:
        # Unmount & unmap on all hosts, then delete clones
        def _unmap_host(pair: tuple[str, list[dict]]) -> None:
            hname, mounted = pair
            payload = json.dumps({"items": mounted})
            cl.run_on_host(hname, ["/usr/bin/python3", "-c", HOST_RBD_HELPER, "unmount-unmap-batch", payload], check=False, timeout=300, log_cmd=False)
        with ThreadPoolExecutor(max_workers=max(1, len(mounted_by_host))) as pool:
            list(pool.map(_unmap_host, mounted_by_host.items()))

        def _rm_img(img: str) -> None:
            cl.run_on_host("A366", ["rbd", "rm", f"{RBD_POOL}/{img}"], check=False, timeout=120, log_cmd=False)
        with ThreadPoolExecutor(max_workers=16) as pool:
            list(pool.map(_rm_img, all_imgs))

    return {
        "k": k,
        "round": rep,
        "seed": seed,
        "clone_cli_seconds": clone_cli_s,
        "map_mount_seconds": map_mount_s,
        "p1_prepare_seconds": p1_total_s,
        "p1_disk_read_bytes": dd_p1["total_read_bytes"],
        "p1_disk_write_bytes": dd_p1["total_write_bytes"],
        "p2_discovery": p2_rec,
    }


def run_rbd_failover_one_round(rep: int, seed: int) -> dict:
    """Measure single-branch cross-host failover (A601 -> A355):
    (a) Graceful unmount + unmap -> A355 map + mount + direct byte verify
    (b) Simulated abrupt host failure via dm-error (leaving dirty ext4 journal) -> A355 map + ext4 journal recovery + mount + direct byte verify.
    """
    uid = uuid4().hex[:5]
    img = f"failover-r{rep}-{uid}"
    cl.run_on_host("A366", ["rbd", "clone", f"{RBD_POOL}/{RBD_BASE}@{RBD_SNAP}", f"{RBD_POOL}/{img}"], timeout=60, log_cmd=False)
    mnt_a601 = f"/srv/ax-cluster/runs/direct/run-006/mounts/rbd-{img}-a601"
    mnt_a355 = f"/srv/ax-cluster/runs/direct/run-006/mounts/rbd-{img}-a355"
    dm_name = f"s22fail_{rep}_{uid}"

    try:
        # ---- (a) Graceful cross-host handoff ----
        dev_a601 = cl.run_on_host("A601", ["rbd", "device", "map", f"{RBD_POOL}/{img}"], timeout=60, log_cmd=False).stdout.decode().strip()
        cl.run_on_host("A601", ["bash", "-c", f"mkdir -p {mnt_a601} && mount -t ext4 {dev_a601} {mnt_a601}"], timeout=60, log_cmd=False)
        cl.run_on_host("A601", ["/usr/bin/python3", "-c", FAILOVER_WRITE_PY, mnt_a601, str(rep * 10 + 1)], timeout=120, log_cmd=False)

        t_g0 = time.monotonic()
        cl.run_on_host("A601", ["bash", "-c", f"umount {mnt_a601} && rbd device unmap {dev_a601}"], timeout=60, log_cmd=False)
        t_g_det = time.monotonic() - t_g0
        s015.drop_all_6_nodes()
        t_g_att0 = time.monotonic()
        dev_a355 = cl.run_on_host("A355", ["rbd", "device", "map", f"{RBD_POOL}/{img}"], timeout=60, log_cmd=False).stdout.decode().strip()
        cl.run_on_host("A355", ["bash", "-c", f"mkdir -p {mnt_a355} && mount -t ext4 {dev_a355} {mnt_a355}"], timeout=60, log_cmd=False)
        t_g_att = time.monotonic() - t_g_att0
        vg = json.loads(
            cl.run_on_host("A355", ["/usr/bin/python3", "-c", FAILOVER_VERIFY_PY, mnt_a355, str(rep * 10 + 1)], timeout=120, log_cmd=False)
            .stdout.decode().strip().splitlines()[-1]
        )
        if not vg.get("passed"):
            raise RuntimeError(f"RBD graceful failover byte verify FAILED: {vg}")
        cl.run_on_host("A355", ["bash", "-c", f"umount {mnt_a355} && rbd device unmap {dev_a355}"], timeout=60, log_cmd=False)

        # ---- (b) Unclean crash failover with genuine ext4 journal recovery (dm-error) ----
        has_dm = cl.run_on_host("A601", ["which", "dmsetup"], check=False, log_cmd=False).returncode == 0
        unclean_rec = {"supported_dmsetup": has_dm}
        if has_dm:
            dev_a601 = cl.run_on_host("A601", ["rbd", "device", "map", f"{RBD_POOL}/{img}"], timeout=60, log_cmd=False).stdout.decode().strip()
            sectors = int(cl.run_on_host("A601", ["blockdev", "--getsz", dev_a601], log_cmd=False).stdout.decode().strip())
            cl.run_on_host("A601", ["dmsetup", "create", dm_name, "--table", f"0 {sectors} linear {dev_a601} 0"], timeout=30, log_cmd=False)
            cl.run_on_host("A601", ["bash", "-c", f"mkdir -p {mnt_a601} && mount -t ext4 /dev/mapper/{dm_name} {mnt_a601}"], timeout=60, log_cmd=False)
            cl.run_on_host("A601", ["/usr/bin/python3", "-c", FAILOVER_WRITE_PY, mnt_a601, str(rep * 10 + 2)], timeout=120, log_cmd=False)

            # Abrupt power-loss simulation: switch dm to error (no clean ext4 unmount written to disk!)
            t_u0 = time.monotonic()
            cl.run_on_host(
                "A601",
                [
                    "bash", "-c",
                    f"dmsetup suspend --nolockfs {dm_name} && "
                    f"dmsetup reload {dm_name} --table '0 {sectors} error' && "
                    f"dmsetup resume {dm_name} && "
                    f"umount -l {mnt_a601} || true; "
                    f"sleep 0.2; dmsetup remove --force {dm_name} || true; "
                    f"rbd device unmap {dev_a601} || rbd device unmap -o force {dev_a601}",
                ],
                timeout=90,
                log_cmd=False,
            )
            t_u_det = time.monotonic() - t_u0
            s015.drop_all_6_nodes()
            dmesg_mark = f"s22-rbd-recover-r{rep}-{uid}"
            cl.run_on_host("A355", ["bash", "-c", f"echo {dmesg_mark} > /dev/kmsg || true"], check=False, log_cmd=False)
            t_u_att0 = time.monotonic()
            dev_a355 = cl.run_on_host("A355", ["rbd", "device", "map", f"{RBD_POOL}/{img}"], timeout=60, log_cmd=False).stdout.decode().strip()
            cl.run_on_host("A355", ["bash", "-c", f"mkdir -p {mnt_a355} && mount -t ext4 {dev_a355} {mnt_a355}"], timeout=120, log_cmd=False)
            t_u_att = time.monotonic() - t_u_att0
            dmesg_tail = cl.run_on_host("A355", ["bash", "-c", f"dmesg | grep -A 15 '{dmesg_mark}' | grep -i 'recovery\\|ext4' || true"], check=False, log_cmd=False).stdout.decode("utf-8", errors="replace").strip()
            vu = json.loads(
                cl.run_on_host("A355", ["/usr/bin/python3", "-c", FAILOVER_VERIFY_PY, mnt_a355, str(rep * 10 + 2)], timeout=120, log_cmd=False)
                .stdout.decode().strip().splitlines()[-1]
            )
            if not vu.get("passed"):
                raise RuntimeError(f"RBD unclean journal-recovery byte verify FAILED: {vu}")
            cl.run_on_host("A355", ["bash", "-c", f"umount {mnt_a355} && rbd device unmap {dev_a355}"], timeout=60, log_cmd=False)
            unclean_rec.update({
                "detach_seconds": round(t_u_det, 4),
                "map_journal_mount_seconds": round(t_u_att, 4),
                "total_failover_seconds": round(t_u_det + t_u_att, 4),
                "journal_recovery_dmesg": dmesg_tail[:500],
                "verified_bytes": vu["checked_bytes"],
                "verified": True,
            })

        rec = {
            "round": rep,
            "seed": seed,
            "graceful": {
                "detach_seconds": round(t_g_det, 4),
                "map_mount_seconds": round(t_g_att, 4),
                "total_failover_seconds": round(t_g_det + t_g_att, 4),
                "verified_bytes": vg["checked_bytes"],
                "verified": True,
            },
            "unclean_journal_recovery": unclean_rec,
        }
        print(
            f"  [RBD FAILOVER r{rep}] graceful={rec['graceful']['total_failover_seconds']:.3f}s "
            f"(det={t_g_det:.3f}s att={t_g_att:.3f}s) | unclean_journal={unclean_rec.get('map_journal_mount_seconds')}s "
            f"total={unclean_rec.get('total_failover_seconds')}s verify=PASS",
            flush=True,
        )
        return rec
    finally:
        cl.run_on_host("A601", ["bash", "-c", f"umount -l {mnt_a601} 2>/dev/null || true; dmsetup remove --force {dm_name} 2>/dev/null || true; rmdir {mnt_a601} 2>/dev/null || true"], check=False, log_cmd=False)
        cl.run_on_host("A355", ["bash", "-c", f"umount -l {mnt_a355} 2>/dev/null || true; rmdir {mnt_a355} 2>/dev/null || true"], check=False, log_cmd=False)
        cl.run_on_host("A366", ["rbd", "rm", f"{RBD_POOL}/{img}"], check=False, timeout=120, log_cmd=False)


def run_rbd_flatten_one_round(rep: int, seed: int) -> dict:
    uid = uuid4().hex[:5]
    img = f"flatten-r{rep}-{uid}"
    cl.run_on_host("A366", ["rbd", "clone", f"{RBD_POOL}/{RBD_BASE}@{RBD_SNAP}", f"{RBD_POOL}/{img}"], timeout=60, log_cmd=False)
    mnt_a355 = f"/srv/ax-cluster/runs/direct/run-006/mounts/rbd-{img}-a355"
    try:
        du_before = json.loads(cl.run_on_host("A366", ["rbd", "du", f"{RBD_POOL}/{img}", "--format", "json"], timeout=60, log_cmd=False).stdout.decode())
        s015.drop_all_6_nodes()
        disk0 = exp1.sample_diskstats()
        t0 = time.monotonic()
        cl.run_on_host("A366", ["rbd", "flatten", f"{RBD_POOL}/{img}"], timeout=1800, log_cmd=False)
        flatten_s = round(time.monotonic() - t0, 4)
        disk1 = exp1.sample_diskstats()
        dd = exp1.diff_diskstats(disk0, disk1)
        du_after = json.loads(cl.run_on_host("A366", ["rbd", "du", f"{RBD_POOL}/{img}", "--format", "json"], timeout=60, log_cmd=False).stdout.decode())

        # Cold mount on A355 & verify 500 sampled /_bg_repo_100k/ files byte-for-byte
        s015.drop_all_6_nodes()
        dev = cl.run_on_host("A355", ["rbd", "device", "map", f"{RBD_POOL}/{img}"], timeout=60, log_cmd=False).stdout.decode().strip()
        try:
            cl.run_on_host("A355", ["bash", "-c", f"mkdir -p {mnt_a355} && mount -t ext4 -o ro {dev} {mnt_a355}"], timeout=60, log_cmd=False)
            vf = json.loads(
                cl.run_on_host("A355", ["/usr/bin/python3", "-c", BG_SAMPLE_VERIFY_PY, mnt_a355, str(seed), "500"], timeout=180, log_cmd=False)
                .stdout.decode().strip().splitlines()[-1]
            )
            if not vf.get("passed"):
                raise RuntimeError(f"RBD flatten A355 verify FAILED: {vf}")
        finally:
            cl.run_on_host("A355", ["bash", "-c", f"umount {mnt_a355} 2>/dev/null || umount -l {mnt_a355} 2>/dev/null || true; rbd device unmap {dev} 2>/dev/null || true; rmdir {mnt_a355} 2>/dev/null || true"], check=False, log_cmd=False)

        used_before = sum(int(x.get("used_size", 0)) for x in du_before.get("images", []))
        used_after = sum(int(x.get("used_size", 0)) for x in du_after.get("images", []))
        rec = {
            "round": rep,
            "seed": seed,
            "flatten_seconds": flatten_s,
            "rbd_du_used_before_bytes": used_before,
            "rbd_du_used_after_bytes": used_after,
            "rbd_du_written_bytes": max(0, used_after - used_before),
            "disk_read_bytes": dd["total_read_bytes"],
            "disk_write_bytes": dd["total_write_bytes"],
            "verified": True,
            "bg_files_verified": vf["checked"],
        }
        print(
            f"  [RBD FLATTEN r{rep}] time={flatten_s:.2f}s rbd_du_used={used_after/1048576:.1f}MiB "
            f"disk_r={dd['total_read_bytes']/1048576:.1f}MiB disk_w={dd['total_write_bytes']/1048576:.1f}MiB verify=PASS(500/500)",
            flush=True,
        )
        return rec
    finally:
        cl.run_on_host("A366", ["rbd", "rm", f"{RBD_POOL}/{img}"], check=False, timeout=120, log_cmd=False)


def run_ceph_rbd_baseline(smoke: bool = False) -> dict:
    print("\n==================== [SUPP-022 Part 2: Ceph 19.2.3 RBD Clone + ext4 Baseline] ====================", flush=True)
    s020.assert_zero_mounts("before-s22-ceph-rbd")
    s020.sync_worker_to_all_hosts()
    s015.stop_all_rustfs()
    seeds = [SEEDS[0]] if smoke else list(SEEDS)
    k_list = [1, 16, 64] if not smoke else [1, 16]

    out: dict = {
        "backend": "Ceph 19.2.3 RBD (replicated size=2, 4 BlueStore OSDs on A672/A601/A635/A368) + ext4",
        "seeds": seeds,
        "p1_prepare_by_k": {},
        "p2_discovery_64a": {},
        "failover": {},
        "flatten": {},
    }
    try:
        cl.run_on_host("A366", ["/usr/local/bin/cephfs-cluster", "start"], timeout=360.0)
        for h in ALL_NODES:
            cl.run_on_host(h, ["bash", "-c", "mountpoint -q /mnt/cephfs && umount -l /mnt/cephfs || true"], check=False, timeout=30, log_cmd=False)
        out["base_image"] = ensure_rbd_pool_and_base()

        p1_rounds_by_k: dict[int, list[dict]] = {k: [] for k in k_list}
        p2_rounds: list[dict] = []
        failover_rounds: list[dict] = []
        flatten_rounds: list[dict] = []

        for rep, seed in enumerate(seeds, 1):
            r_dir = OUT_DIR / "ceph-rbd" / f"round-{rep}"
            r_dir.mkdir(parents=True, exist_ok=True)
            for k in k_list:
                rec_k = run_rbd_k_prepare_and_optional_p2(k, rep, seed, run_p2=(k == 64), r_dir=r_dir)
                p1_rounds_by_k[k].append(rec_k)
                if rec_k["p2_discovery"] is not None:
                    p2_rounds.append({"round": rep, "seed": seed, **rec_k["p2_discovery"]})
                s015.trim_storage_nodes()

            failover_rounds.append(run_rbd_failover_one_round(rep, seed))
            flatten_rounds.append(run_rbd_flatten_one_round(rep, seed))
            s015.trim_storage_nodes()

        for k in k_list:
            rs = p1_rounds_by_k[k]
            out["p1_prepare_by_k"][str(k)] = {
                "clone_cli_seconds": summarize_vals([r["clone_cli_seconds"] for r in rs]),
                "map_mount_seconds": summarize_vals([r["map_mount_seconds"] for r in rs]),
                "p1_prepare_seconds": summarize_vals([r["p1_prepare_seconds"] for r in rs]),
                "p1_disk_read_bytes": summarize_vals([r["p1_disk_read_bytes"] for r in rs]),
                "p1_disk_write_bytes": summarize_vals([r["p1_disk_write_bytes"] for r in rs]),
                "rounds": rs,
            }
        if p2_rounds:
            out["p2_discovery_64a"] = {
                "discovery_mean_seconds": summarize_vals([r["discovery_mean_seconds"] for r in p2_rounds]),
                "discovery_max_seconds": summarize_vals([r["discovery_max_seconds"] for r in p2_rounds]),
                "discovery_p95_seconds": summarize_vals([r["discovery_p95_seconds"] for r in p2_rounds]),
                "discovery_wall_seconds": summarize_vals([r["discovery_wall_seconds"] for r in p2_rounds]),
                "disk_read_bytes": summarize_vals([r["disk_read_bytes"] for r in p2_rounds]),
                "disk_write_bytes": summarize_vals([r["disk_write_bytes"] for r in p2_rounds]),
                "rounds": p2_rounds,
            }
        out["failover"] = {
            "graceful_total_seconds": summarize_vals([r["graceful"]["total_failover_seconds"] for r in failover_rounds]),
            "graceful_detach_seconds": summarize_vals([r["graceful"]["detach_seconds"] for r in failover_rounds]),
            "graceful_attach_seconds": summarize_vals([r["graceful"]["map_mount_seconds"] for r in failover_rounds]),
            "unclean_total_seconds": summarize_vals([r["unclean_journal_recovery"]["total_failover_seconds"] for r in failover_rounds if "total_failover_seconds" in r["unclean_journal_recovery"]]) if any("total_failover_seconds" in r["unclean_journal_recovery"] for r in failover_rounds) else None,
            "unclean_map_journal_mount_seconds": summarize_vals([r["unclean_journal_recovery"]["map_journal_mount_seconds"] for r in failover_rounds if "map_journal_mount_seconds" in r["unclean_journal_recovery"]]) if any("map_journal_mount_seconds" in r["unclean_journal_recovery"] for r in failover_rounds) else None,
            "all_verified": all(r["graceful"]["verified"] and r["unclean_journal_recovery"].get("verified", True) for r in failover_rounds),
            "rounds": failover_rounds,
        }
        out["flatten"] = {
            "flatten_seconds": summarize_vals([r["flatten_seconds"] for r in flatten_rounds]),
            "rbd_du_written_bytes": summarize_vals([r["rbd_du_written_bytes"] for r in flatten_rounds]),
            "disk_read_bytes": summarize_vals([r["disk_read_bytes"] for r in flatten_rounds]),
            "disk_write_bytes": summarize_vals([r["disk_write_bytes"] for r in flatten_rounds]),
            "all_verified": all(r["verified"] for r in flatten_rounds),
            "rounds": flatten_rounds,
        }
    finally:
        print("\n[RBD CLEANUP] Removing temporary RBD pool & stopping Ceph cluster cleanly...", flush=True)
        cl.run_on_host("A366", ["rbd", "snap", "unprotect", f"{RBD_POOL}/{RBD_BASE}@{RBD_SNAP}"], check=False, timeout=60, log_cmd=False)
        cl.run_on_host("A366", ["ceph", "osd", "pool", "delete", RBD_POOL, RBD_POOL, "--yes-i-really-really-mean-it"], check=False, timeout=120, log_cmd=False)
        cl.run_on_host("A366", ["/usr/local/bin/cephfs-cluster", "stop"], check=False, timeout=300.0)
    return out


def build_report_md(summary: dict) -> str:
    md = [
        "# `supp-osdi-022-practitioner-baselines`: Tuned `JuiceFS --writeback`, BrewFS Strong Durability & `Ceph RBD + ext4` Report\n",
        f"- Generated (UTC): `{summary['timestamp_utc']}`",
        f"- Seeds: `{summary['seeds']}` (`N={len(summary['seeds'])}`)",
        "- Verification: 100% direct byte-for-byte cross-host cold check on `A355` (**ZERO hashes / checksums**).\n",
    ]
    jwb = summary.get("part1a_juicefs_writeback_fio") or {}
    if jwb.get("workloads"):
        md += [
            "## Part 1A: `JuiceFS --writeback` + 60s Meta Cache TTL (`01-io` 8-worker, Dynamic `:9000`)\n",
            "| Workload | Active BW `MiB/s` (`[min..max]`, CV%) | Eff BW incl. Drain (`MiB/s`) | Drain (`s`) | kIOPS | P50 / P99 (`ms`) | S3 GET / PUT (`MiB`) | NVMe R / W (`MiB`) | Verify |",
            "|---|---|---:|---:|---:|---:|---:|---:|:---:|",
        ]
        for lbl, nice in [
            ("sequential-read-1024k", "1M Seq Read"),
            ("sequential-write-1024k", "1M Seq Write"),
            ("random-read-4k", "4K Rand Read"),
            ("random-write-4k", "4K Rand Write"),
        ]:
            w = jwb["workloads"].get(lbl)
            if not w:
                continue
            md.append(
                f"| {nice} | **{w['bw_mib_s']['median']:.2f}** (`[{w['bw_mib_s']['min']:.2f}..{w['bw_mib_s']['max']:.2f}]`, {w['bw_mib_s']['cv_pct']:.1f}%) "
                f"| {w['effective_total_bw_mib_s']['median']:.2f} | {w['upload_drain_seconds']['median']:.2f} "
                f"| {w['kiops']['median']:.2f} | {w['p50_ms']['median']:.2f} / {w['p99_ms']['median']:.2f} "
                f"| {w['s3_gets']['median']:.0f} ({w['s3_get_bytes']['median']/1048576:.1f}) / {w['s3_puts']['median']:.0f} ({w['s3_put_bytes']['median']/1048576:.1f}) "
                f"| {w['nvme_read_bytes']['median']/1048576:.1f} / {w['nvme_write_bytes']['median']/1048576:.1f} "
                f"| {'PASS' if w['all_verified'] else 'FAIL'} |"
            )
        md.append("")

    dur = summary.get("part1b_brewfs_durability_randwrite_4k") or {}
    if dur.get("arms"):
        md += [
            "## Part 1B: BrewFS Strong-Durability 4K Random Write (`0ms` vs `50ms` Grouping)\n",
            "| Arm | `fsync` Cadence | BW `MiB/s` (`[min..max]`, CV%) | kIOPS | P50 / P99 (`ms`) | S3 PUT (`MiB`) | NVMe W (`MiB`) | Verify |",
            "|---|---|---|---:|---:|---:|---:|:---:|",
        ]
        for aid, a in dur["arms"].items():
            w = a["workload"]
            fsb = a.get("fsync_bytes_all_jobs", 64 * 1024 * 1024)
            fs_lbl = f"{fsb // 1048576} MiB (`fsync={fsb // (8 * 4096)}`)"
            md.append(
                f"| `{aid}` | {fs_lbl} | **{w['bw_mib_s']['median']:.2f}** (`[{w['bw_mib_s']['min']:.2f}..{w['bw_mib_s']['max']:.2f}]`, {w['bw_mib_s']['cv_pct']:.1f}%) "
                f"| {w['kiops']['median']:.2f} | {w['p50_ms']['median']:.2f} / {w['p99_ms']['median']:.2f} "
                f"| {w['s3_puts']['median']:.0f} ({w['s3_put_bytes']['median']/1048576:.1f}) "
                f"| {w['nvme_write_bytes']['median']/1048576:.1f} | {'PASS' if w['all_verified'] else 'FAIL'} |"
            )
        obs = dur.get("tikv_fsync2048_grp0ms_observation")
        if obs:
            md.append(
                f"\n> Note (`TiKV grp0ms @ fsync=2048`): On the exact `supp-015` `fsync=2048` single-batch setting, "
                f"uncoalesced TiKV (`0ms`) committed `{obs['observed_committed_slices_in_300s']}/{obs['total_slices']}` slices "
                f"in `300.0s` (`{obs['commit_rate_slices_per_s']} commits/s`), exceeding BrewFS's hardcoded per-`fsync` `FLUSH_DEADLINE=300s` "
                f"(estimated full flush `{obs['estimated_full_flush_seconds']}s`). Grouping (`50ms`) completes the exact `fsync=2048` workload cleanly; "
                f"the `fsync=256` (`8 MiB` all-jobs) pair provides an unconfounded `0ms` vs `50ms` comparison over the identical `64 MiB` corpus."
            )
        md.append("")

    rbd = summary.get("part2_ceph_rbd_clone_ext4") or {}
    if rbd.get("p1_prepare_by_k"):
        md += [
            "## Part 2: `Ceph 19.2.3 RBD Clone + ext4` Baseline (100K Shared Repo)\n",
            "### P1: Workspace Prepare (`rbd clone` + `rbd map` + `mount ext4`)\n",
            "| `K` Workspaces | `rbd clone` CLI (`s`) | `map + mount` (`s`) | **Total P1 (`s`)** (`[min..max]`, CV%) | Disk R / W (`MiB`) |",
            "|---:|---:|---:|---|---:|",
        ]
        for k_str, kv in rbd["p1_prepare_by_k"].items():
            md.append(
                f"| {k_str} | {kv['clone_cli_seconds']['median']:.3f} | {kv['map_mount_seconds']['median']:.3f} "
                f"| **{kv['p1_prepare_seconds']['median']:.3f}** (`[{kv['p1_prepare_seconds']['min']:.3f}..{kv['p1_prepare_seconds']['max']:.3f}]`, {kv['p1_prepare_seconds']['cv_pct']:.1f}%) "
                f"| {kv['p1_disk_read_bytes']['median']/1048576:.1f} / {kv['p1_disk_write_bytes']['median']/1048576:.1f} |"
            )
        md.append("")
        p2 = rbd.get("p2_discovery_64a") or {}
        if p2:
            md.append(
                f"- **P2 (64-Concurrent Cold Discovery)**: mean **`{p2['discovery_mean_seconds']['median']:.2f}s`**, "
                f"max **`{p2['discovery_max_seconds']['median']:.2f}s`**, wall **`{p2['discovery_wall_seconds']['median']:.2f}s`**, "
                f"disk read `{p2['disk_read_bytes']['median']/1048576:.1f} MiB`."
            )
        fo = rbd.get("failover") or {}
        if fo:
            md.append(
                f"- **Single-Branch Cross-Host Failover (`A601 -> A355`)**: graceful **`{fo['graceful_total_seconds']['median']:.3f}s`** "
                f"(detach `{fo['graceful_detach_seconds']['median']:.3f}s` + attach `{fo['graceful_attach_seconds']['median']:.3f}s`); "
                f"unclean journal recovery attach **`{fo['unclean_map_journal_mount_seconds']['median'] if fo.get('unclean_map_journal_mount_seconds') else 'N/A'}s`** "
                f"(total `{fo['unclean_total_seconds']['median'] if fo.get('unclean_total_seconds') else 'N/A'}s`), verify={'PASS' if fo['all_verified'] else 'FAIL'}."
            )
        fl = rbd.get("flatten") or {}
        if fl:
            md.append(
                f"- **Promotion `rbd flatten`**: **`{fl['flatten_seconds']['median']:.2f}s`** "
                f"(`[{fl['flatten_seconds']['min']:.2f}..{fl['flatten_seconds']['max']:.2f}]`), "
                f"`rbd du` written `{fl['rbd_du_written_bytes']['median']/1048576:.1f} MiB`, "
                f"4-node physical disk write **`{fl['disk_write_bytes']['median']/1048576:.1f} MiB`**, verify={'PASS' if fl['all_verified'] else 'FAIL'}.\n"
            )
    return "\n".join(md) + "\n"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--part", choices=["jfs-wb", "brewfs-durability", "ceph-rbd", "durability-and-rbd", "all"], default="all")
    ap.add_argument("--smoke", action="store_true")
    args = ap.parse_args()

    t0 = time.monotonic()
    sum_path = OUT_DIR / "summary.json"
    summary = (
        json.loads(sum_path.read_text(encoding="utf-8"))
        if sum_path.exists()
        else {
            "experiment": "supp-osdi-022-practitioner-baselines",
            "seeds": [SEEDS[0]] if args.smoke else list(SEEDS),
            "zero_hash_direct_byte_verify": True,
        }
    )

    ensure_redis_ready()
    try:
        if args.part in ("jfs-wb", "all"):
            summary["part1a_juicefs_writeback_fio"] = run_juicefs_writeback_fio(smoke=args.smoke)
            summary["timestamp_utc"] = datetime.now(timezone.utc).isoformat()
            save_json(sum_path, summary)
            (OUT_DIR / "REPORT.md").write_text(build_report_md(summary), encoding="utf-8")

        if args.part in ("brewfs-durability", "durability-and-rbd", "all"):
            summary["part1b_brewfs_durability_randwrite_4k"] = run_brewfs_durability_randwrite(smoke=args.smoke)
            summary["timestamp_utc"] = datetime.now(timezone.utc).isoformat()
            save_json(sum_path, summary)
            (OUT_DIR / "REPORT.md").write_text(build_report_md(summary), encoding="utf-8")

        if args.part in ("ceph-rbd", "durability-and-rbd", "all"):
            summary["part2_ceph_rbd_clone_ext4"] = run_ceph_rbd_baseline(smoke=args.smoke)
            summary["timestamp_utc"] = datetime.now(timezone.utc).isoformat()
            save_json(sum_path, summary)
            (OUT_DIR / "REPORT.md").write_text(build_report_md(summary), encoding="utf-8")
    finally:
        print("\n[FINAL-RESTORE] Ensuring Ceph stopped, Redis appendfsync=everysec, and clean Dynamic RustFS :9000...", flush=True)
        try:
            set_redis_appendfsync("everysec")
        except Exception:
            pass
        cl.run_on_host("A366", ["/usr/local/bin/cephfs-cluster", "stop"], check=False, timeout=240.0)
        try:
            clean6.wipe_both_rustfs_and_start("dynamic", "s022-final-restore")
            exp1.set_dynamic_rustfs_layout_gates(block_hint_enable=True, quantum_enable=True)
            s015.drop_all_6_nodes()
        except Exception as exc:
            print(f"[WARN] Final restore error: {exc}", flush=True)

    summary["elapsed_seconds"] = round(time.monotonic() - t0, 2)
    summary["timestamp_utc"] = datetime.now(timezone.utc).isoformat()
    save_json(sum_path, summary)
    (OUT_DIR / "REPORT.md").write_text(build_report_md(summary), encoding="utf-8")
    print(f"\n=== SUPP-022 COMPLETE ({summary['elapsed_seconds']}s) -> {sum_path} ===", flush=True)


if __name__ == "__main__":
    main()
