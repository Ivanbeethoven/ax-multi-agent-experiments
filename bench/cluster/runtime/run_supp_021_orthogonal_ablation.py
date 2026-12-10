#!/usr/bin/env python3
"""supp-osdi-021-orthogonal-ablation: Complete 2x2 Orthogonal Ablation + Sync-Engine vs Stripe-Geometry Isolation.

Executes strictly sequentially on the 6-node IDCAI cluster with Clean-RustFS wipe,
4-node parallel `fstrim /`, 6-node `drop_caches=3`, N=3 independent rounds
(seeds = [2026111501, 2026111502, 2026111503]), and 100% direct byte-for-byte
cross-host cold verification on A355 (ZERO hashes / checksums).

Part 1 — 32-Agent ML rollouts (aligned to supp-osdi-019 table9_ml / FULL_CFG):
  1. step1b-delta-layout-9000      : Delta + Layout on :9000 (Packed OFF, hint=65536, gates=(True, True))
  2. step3b-full-packed-sync1m-9000: Delta + Packed on :9000 sync engine (8 foreground/fsync workers ON,
                                     variable stripe/frame hints OFF: gates=(False, False), hint=off -> fixed 1MiB/512KiB)

Part 2 — 64-Agent 100K-file replay (aligned to supp-osdi-020 3-phase protocol):
  3. graftfs-delta-packed-stock-19000 : Delta + Packed on stock official RustFS 1.0.5 (:19000, hint=off)
  4. graftfs-delta-sync1m-9000        : Delta on :9000 sync engine (gates=(False, False), hint=off -> fixed 1MiB/512KiB)
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import statistics
import sys
import time

for _k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
    os.environ.pop(_k, None)
os.environ["NO_PROXY"] = "*"
os.environ["no_proxy"] = "*"
os.environ["AWS_EC2_METADATA_DISABLED"] = "true"

sys.path.insert(0, "/srv/ax-cluster/direct/repo")
sys.path.insert(0, "/srv/ax-cluster/direct/scripts")

import cluster_lib as cl
import run_supp_020_replay_64a_100k_e2e as s020
import run_supp_exp1_range_get as exp1
import run_supp_ml_agent_3pillar as ml3
import rustfs_layout_tools as rlt

OUT_DIR = Path("/srv/ax-cluster/runs/supplements/supp-osdi-021-orthogonal-ablation")
OUT_DIR.mkdir(parents=True, exist_ok=True)
STORAGE_NODES = ["A672", "A601", "A635", "A368"]
SEEDS = [2026111501, 2026111502, 2026111503]

ML_ARMS = [
    {
        "name": "step1b-delta-layout-9000",
        "label": "ML 32A Delta+Layout (:9000, no Packed)",
        "family": "graftfs",
        "delta": True,
        "packed": False,
        "backend": "dynamic",
        "hint": "65536",
        "layout_gates": (True, True),
    },
    {
        "name": "step3b-full-packed-sync1m-9000",
        "label": "ML 32A Delta+Packed + Sync1M (:9000 sync engine, hints OFF)",
        "family": "graftfs",
        "delta": True,
        "packed": True,
        "backend": "dynamic",
        "hint": "off",
        "layout_gates": (False, False),
    },
    {
        "name": "step3-full-graftfs",
        "label": "ML 32A Full GraftFS (:9000 sync engine + (B,q) hints ON, matched-binary)",
        "family": "graftfs",
        "delta": True,
        "packed": True,
        "backend": "dynamic",
        "hint": "65536",
        "layout_gates": (True, True),
    },
]

REPLAY_ARMS = [
    {
        "id": "graftfs-delta-packed-stock-19000",
        "label": "Replay 64A Delta+Packed (stock :19000, w/o Layout)",
        "engine": "brewfs-packed",
        "rustfs_backend": "official",
        "hint": "off",
        "untouched_tracker": True,
        "layout_gates": None,
    },
    {
        "id": "graftfs-delta-sync1m-9000",
        "label": "Replay 64A Delta + Sync1M (:9000 sync engine, hints OFF)",
        "engine": "brewfs-native-overlay",
        "rustfs_backend": "dynamic",
        "hint": "off",
        "layout_gates": (False, False),
    },
]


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


def inspect_dynamic_rustfs_env() -> dict[str, dict[str, str]]:
    """Read live container environment on all 4 storage nodes to prove active gates and worker counts."""
    container = cl.RUSTFS_BACKENDS["dynamic"]["container"]
    keys = (
        "RUSTFS_EC_BLOCK_SIZE_HINT_ENABLE",
        "RUSTFS_EC_BLOCK_SIZE_HINT_FLEET_CONFIRMED",
        "RUSTFS_EC_READ_QUANTUM_ENABLE",
        "RUSTFS_EC_READ_QUANTUM_FLEET_CONFIRMED",
        "RUSTFS_DISK_FSYNC_WORKERS",
        "RUSTFS_DISK_FOREGROUND_WORKERS",
    )
    out: dict[str, dict[str, str]] = {}
    for host in STORAGE_NODES:
        r = cl.run_on_host(
            host,
            ["docker", "inspect", "--format", "{{json .Config.Env}}", container],
            timeout=30,
            log_cmd=False,
        )
        env_list = json.loads(r.stdout.decode("utf-8").strip())
        env_map = dict(item.split("=", 1) for item in env_list if "=" in item)
        out[host] = {k: env_map.get(k, "") for k in keys}
    return out


def verify_dynamic_gates(expected: tuple[bool, bool]) -> dict[str, dict[str, str]]:
    b_str = "true" if expected[0] else "false"
    q_str = "true" if expected[1] else "false"
    envs = inspect_dynamic_rustfs_env()
    for host, m in envs.items():
        if (
            m.get("RUSTFS_EC_BLOCK_SIZE_HINT_ENABLE") != b_str
            or m.get("RUSTFS_EC_BLOCK_SIZE_HINT_FLEET_CONFIRMED") != b_str
            or m.get("RUSTFS_EC_READ_QUANTUM_ENABLE") != q_str
            or m.get("RUSTFS_EC_READ_QUANTUM_FLEET_CONFIRMED") != q_str
        ):
            raise RuntimeError(f"Dynamic RustFS gate mismatch on {host}: expected ({b_str},{q_str}), got {m}")
        if m.get("RUSTFS_DISK_FSYNC_WORKERS") != "8" or m.get("RUSTFS_DISK_FOREGROUND_WORKERS") != "8":
            raise RuntimeError(f"Dynamic RustFS sync-engine workers mismatch on {host}: {m}")
    return envs


def inspect_layout_summary(backend: str, bucket: str) -> dict:
    try:
        nodes_meta = {
            h: {
                "data_dir": "/srv/ax-cluster/direct/services/rustfs-data"
                if backend == "dynamic"
                else "/srv/ax-cluster/official-1.0.5/data"
            }
            for h in STORAGE_NODES
        }
        lay = rlt.inspect_bucket_layout(nodes_meta, bucket)
        return lay.get("summary") or lay
    except Exception as exc:
        return {"inspect_error": str(exc)}


# ==============================================================================
# Part 1: 32-Agent ML Rollouts (aligned to supp-osdi-019 table9_ml)
# ==============================================================================
def run_ml_part(selected_names: list[str] | None, smoke: bool = False) -> dict:
    ml_dir = OUT_DIR / ("ml-32a-smoke" if smoke else "ml-32a")
    ml_dir.mkdir(parents=True, exist_ok=True)
    ml3.OUT_DIR = ml_dir

    cfg = ml3.SMOKE_CFG if smoke else ml3.FULL_CFG
    seeds = [SEEDS[0]] if smoke else list(SEEDS)
    ds_src, ws_src = ml3.ensure_local_corpora(cfg)

    orig_clean = ml3.clean_rustfs_and_trim
    orig_extract_s3 = exp1.extract_s3_delta

    active_state: dict = {"gates": (True, True), "last_pd": {}, "rustfs_env": {}}

    def _wrapped_clean(backend_name: str, sync_dir: Path) -> None:
        orig_clean(backend_name, sync_dir)
        s020.flush_redis_all()
        if backend_name == "dynamic":
            gates = active_state["gates"]
            if gates != (True, True):
                exp1.set_dynamic_rustfs_layout_gates(block_hint_enable=gates[0], quantum_enable=gates[1])
                # Re-prime counters after container recreate so Prometheus counters start cleanly
                for idx, ep in enumerate(cl.RUSTFS_BACKENDS["dynamic"]["endpoints"]):
                    s3 = cl.make_s3_client(ep)
                    b = f"{cl.RUN_PREFIX}-prime-s21-{idx}"
                    try:
                        s3.create_bucket(Bucket=b)
                    except Exception:
                        pass
                    s3.put_object(Bucket=b, Key="p", Body=b"x")
                    s3.get_object(Bucket=b, Key="p")["Body"].read()
                    s3.delete_object(Bucket=b, Key="p")
                    try:
                        s3.delete_bucket(Bucket=b)
                    except Exception:
                        pass
                time.sleep(2.5)
            active_state["rustfs_env"] = verify_dynamic_gates(gates)
        else:
            active_state["rustfs_env"] = {"backend": "official-1.0.5 (:19000/:19464)"}

    def _wrapped_extract_s3(col_before: dict, col_after: dict) -> dict:
        active_state["last_pd"] = cl.summarize_phase_delta(col_before, col_after)
        return orig_extract_s3(col_before, col_after)

    ml3.clean_rustfs_and_trim = _wrapped_clean
    exp1.extract_s3_delta = _wrapped_extract_s3

    out: dict = {
        "protocol": "supp-osdi-019 table9_ml aligned (32-Agent ML rollouts, 64 trials/round)",
        "config": cfg,
        "seeds": seeds,
        "arms": {},
    }
    try:
        arms = [a for a in ML_ARMS if not selected_names or a["name"] in selected_names]
        for cond in arms:
            cname = cond["name"]
            active_state["gates"] = cond["layout_gates"]
            s020.assert_zero_mounts(f"before-s21-ml-{cname}")
            print(f"\n==================== [SUPP-021 ML: {cname}] ====================", flush=True)
            rounds = []
            for rep, seed in enumerate(seeds, 1):
                r_file = ml_dir / cname / f"round-{rep}" / "result_s21.json"
                if r_file.exists():
                    prev = json.loads(r_file.read_text(encoding="utf-8"))
                    if (prev.get("verification") or {}).get("passed"):
                        rounds.append(prev)
                        print(f"  [SKIP ML {cname} r{rep}] active={prev['active_run_seconds']:.2f}s shard_rd={prev['rustfs_shard_read_bytes']}", flush=True)
                        continue
                # Clear any partial ml3 result.json if enriched result_s21.json was not written
                partial_res = ml_dir / cname / f"round-{rep}" / "result.json"
                if partial_res.exists():
                    partial_res.unlink()
                active_state["last_pd"] = {}
                rec = ml3.run_one_round(cond, rep, seed, cfg, ds_src, ws_src)
                pd = active_state["last_pd"]
                rec["layout_gates"] = {
                    "block_size_hint_enable": cond["layout_gates"][0],
                    "read_quantum_enable": cond["layout_gates"][1],
                }
                rec["rustfs_container_env"] = active_state["rustfs_env"]
                rec["rustfs_shard_read_bytes"] = int(pd.get("rustfs_shard_read_bytes") or 0)
                rec["diskstats_read_bytes"] = int(rec.get("nvme_shard_read_bytes") or 0)
                rec["diskstats_write_bytes"] = int(rec.get("nvme_shard_write_bytes") or 0)
                rec["collector_physical_read_bytes"] = int(pd.get("backend_physical_read_bytes") or 0)
                rec["collector_physical_write_bytes"] = int(pd.get("backend_physical_write_bytes") or 0)
                rec["s3_puts_collector"] = int(pd.get("rustfs_s3_put_requests") or rec.get("s3_puts") or 0)
                rec["s3_gets_collector"] = int(pd.get("rustfs_s3_get_requests") or rec.get("s3_gets") or 0)
                save_json(r_file, rec)
                rounds.append(rec)

            metrics_keys = (
                "pack_build_seconds",
                "workspace_prepare_seconds",
                "active_run_seconds",
                "upload_drain_max_seconds",
                "total_seconds",
                "tasks_per_hour",
                "step_b_median_s",
                "step_c_median_s",
                "step_d_median_s",
                "step_b_p50_ms",
                "step_b_p99_ms",
                "step_c_p50_ms",
                "step_c_p99_ms",
                "step_d_p50_ms",
                "step_d_p99_ms",
                "redis_rpcs_delta",
                "s3_gets",
                "s3_get_bytes",
                "s3_puts",
                "s3_put_bytes",
                "rustfs_shard_read_bytes",
                "diskstats_read_bytes",
                "diskstats_write_bytes",
                "client_peak_rss_mib",
            )
            stats = {k: summarize_vals([r[k] for r in rounds]) for k in metrics_keys if all(k in r for r in rounds)}
            out["arms"][cname] = {
                "label": cond["label"],
                "backend": cond["backend"],
                "delta": cond["delta"],
                "packed": cond["packed"],
                "hint": cond["hint"],
                "layout_gates": cond["layout_gates"],
                "all_verified": all((r.get("verification") or {}).get("passed") for r in rounds),
                "stats": stats,
                "rounds": rounds,
            }
            s020.assert_zero_mounts(f"after-s21-ml-{cname}")
    finally:
        ml3.clean_rustfs_and_trim = orig_clean
        exp1.extract_s3_delta = orig_extract_s3
    return out


# ==============================================================================
# Part 2: 64-Agent 100K-File Replay (aligned to supp-osdi-020)
# ==============================================================================
def run_replay_part(selected_ids: list[str] | None, smoke: bool = False) -> dict:
    rep_dir = OUT_DIR / ("replay-64a-100k-smoke" if smoke else "replay-64a-100k")
    rep_dir.mkdir(parents=True, exist_ok=True)
    s020.OUT_DIR = rep_dir
    s020.ensure_collectors_active()
    s020.sync_worker_to_all_hosts()
    s020.ensure_local_staging_base()

    # Register new arms in s020 tables
    s020.SHORT_TAG["graftfs-delta-packed-stock-19000"] = "g10"
    s020.SHORT_TAG["graftfs-delta-sync1m-9000"] = "g11"
    for g in REPLAY_ARMS:
        if g["id"] not in s020.GROUP_BY_ID:
            s020.GROUPS.append(g)
            s020.GROUP_BY_ID[g["id"]] = g

    orig_extract = s020.extract_delta_summary
    orig_sum = s020.sum_deltas
    orig_wipe = s020.clean6.wipe_both_rustfs_and_start
    orig_prep = s020.prepare_shared_base

    active_state: dict = {"gates": None, "rustfs_env": {}, "base_layout": {}}

    def _patched_extract(before: dict, after: dict) -> dict:
        d = orig_extract(before, after)
        pd = cl.summarize_phase_delta(before, after)
        by_method = pd.get("rustfs_s3_requests_by_method") or {}
        d["rustfs_s3_put_requests"] = int(pd.get("rustfs_s3_put_requests") or by_method.get("PUT") or 0)
        return d

    def _patched_sum(deltas: list[dict]) -> dict:
        out_d = orig_sum(deltas)
        out_d["rustfs_s3_put_requests"] = sum(int(d.get("rustfs_s3_put_requests", 0)) for d in deltas)
        return out_d

    def _patched_wipe(target_backend: str, job_id: str) -> None:
        orig_wipe(target_backend, job_id)
        if target_backend == "dynamic":
            gates = active_state["gates"] or (True, True)
            exp1.set_dynamic_rustfs_layout_gates(block_hint_enable=gates[0], quantum_enable=gates[1])
            for idx, ep in enumerate(cl.RUSTFS_BACKENDS["dynamic"]["endpoints"]):
                s3 = cl.make_s3_client(ep)
                b = f"{cl.RUN_PREFIX}-prime-s21r-{idx}"
                try:
                    s3.create_bucket(Bucket=b)
                except Exception:
                    pass
                s3.put_object(Bucket=b, Key="p", Body=b"x")
                s3.get_object(Bucket=b, Key="p")["Body"].read()
                s3.delete_object(Bucket=b, Key="p")
                try:
                    s3.delete_bucket(Bucket=b)
                except Exception:
                    pass
            time.sleep(2.5)
            active_state["rustfs_env"] = verify_dynamic_gates(gates)
        else:
            active_state["rustfs_env"] = {"backend": "official-1.0.5 (:19000/:19464)"}

    def _patched_prep(group: dict, rep: int, r_dir: Path) -> dict:
        info = orig_prep(group, rep, r_dir)
        active_state["base_layout"] = inspect_layout_summary(group["rustfs_backend"], info["bucket"])
        info["bucket_layout_summary"] = active_state["base_layout"]
        return info

    s020.extract_delta_summary = _patched_extract
    s020.sum_deltas = _patched_sum
    s020.clean6.wipe_both_rustfs_and_start = _patched_wipe
    s020.prepare_shared_base = _patched_prep

    rounds_idx = [1] if smoke else [1, 2, 3]
    out: dict = {
        "protocol": "supp-osdi-020 aligned (64-Agent 100K-file 3-phase E2E replay)",
        "seeds": [s020.SEEDS[r] for r in rounds_idx],
        "arms": {},
    }
    try:
        arms = [a for a in REPLAY_ARMS if not selected_ids or a["id"] in selected_ids]
        for group in arms:
            gid = group["id"]
            active_state["gates"] = group["layout_gates"]
            print(f"\n==================== [SUPP-021 REPLAY: {gid}] ====================", flush=True)
            rounds = []
            for rep in rounds_idx:
                r_file = rep_dir / gid / f"round-{rep}" / "result_s21.json"
                if r_file.exists():
                    prev = json.loads(r_file.read_text(encoding="utf-8"))
                    if prev.get("verified") is True:
                        rounds.append(prev)
                        print(f"  [SKIP REPLAY {gid} r{rep}] E2E_FS_TPH={prev['e2e_fs_active_tph']:.1f}", flush=True)
                        continue
                # Clear any partial s020 result.json if enriched result_s21.json was not written
                partial_res = rep_dir / gid / f"round-{rep}" / "result.json"
                if partial_res.exists():
                    partial_res.unlink()
                active_state["base_layout"] = {}
                disk0 = exp1.sample_diskstats()
                rec = s020.run_one_round(group, rep)
                disk1 = exp1.sample_diskstats()
                dd = exp1.diff_diskstats(disk0, disk1)
                rec["layout_gates"] = (
                    {"block_size_hint_enable": group["layout_gates"][0], "read_quantum_enable": group["layout_gates"][1]}
                    if group["layout_gates"] is not None
                    else None
                )
                rec["rustfs_container_env"] = active_state["rustfs_env"]
                rec["base_bucket_layout"] = active_state["base_layout"]
                rec["diskstats_full_round_bytes"] = {
                    "total_read_bytes": dd["total_read_bytes"],
                    "total_write_bytes": dd["total_write_bytes"],
                    "per_node": dd["per_node"],
                }
                save_json(r_file, rec)
                rounds.append(rec)

            tot_deltas = [r["phase_deltas"]["total"] for r in rounds]
            p2_deltas = [r["phase_deltas"]["phase2_discovery"] for r in rounds]
            stats = {
                "base_prepare_seconds": summarize_vals([r["base_prepare_seconds"] for r in rounds]),
                "fork_cli_seconds": summarize_vals([r["fork_cli_seconds"] for r in rounds]),
                "workspace_prepare_seconds": summarize_vals([r["workspace_prepare_seconds"] for r in rounds]),
                "discovery_mean_seconds": summarize_vals([r["discovery_mean_seconds"] for r in rounds]),
                "discovery_max_seconds": summarize_vals([r["discovery_max_seconds"] for r in rounds]),
                "replay_fs_mean_seconds": summarize_vals([r["replay_fs_mean_seconds"] for r in rounds]),
                "upload_drain_max_seconds": summarize_vals([r["upload_drain_max_seconds"] for r in rounds]),
                "e2e_fs_active_seconds": summarize_vals([r["e2e_fs_active_seconds"] for r in rounds]),
                "e2e_fs_active_tph": summarize_vals([r["e2e_fs_active_tph"] for r in rounds]),
                "e2e_wall_seconds": summarize_vals([r["e2e_wall_seconds"] for r in rounds]),
                "e2e_wall_tph": summarize_vals([r["e2e_wall_tph"] for r in rounds]),
                "redis_total_commands": summarize_vals([d["redis_commands_delta"] for d in tot_deltas]),
                "redis_p2_commands": summarize_vals([d["redis_commands_delta"] for d in p2_deltas]),
                "s3_gets": summarize_vals([d["rustfs_s3_get_requests"] for d in tot_deltas]),
                "s3_puts": summarize_vals([d.get("rustfs_s3_put_requests", 0) for d in tot_deltas]),
                "s3_get_bytes": summarize_vals([d["s3_get_bytes"] for d in tot_deltas]),
                "s3_put_bytes": summarize_vals([d["s3_put_bytes"] for d in tot_deltas]),
                "rustfs_shard_read_bytes": summarize_vals([d["rustfs_shard_read_bytes"] for d in tot_deltas]),
                "backend_physical_read_bytes": summarize_vals([d["backend_physical_read_bytes"] for d in tot_deltas]),
                "backend_physical_write_bytes": summarize_vals([d["backend_physical_write_bytes"] for d in tot_deltas]),
            }
            if all(r.get("pack_build_seconds") is not None for r in rounds):
                stats["pack_build_seconds"] = summarize_vals([r["pack_build_seconds"] for r in rounds])
            out["arms"][gid] = {
                "label": group["label"],
                "engine": group["engine"],
                "rustfs_backend": group["rustfs_backend"],
                "hint": group["hint"],
                "layout_gates": group["layout_gates"],
                "all_verified": all(r.get("verified") is True for r in rounds),
                "stats": stats,
                "rounds": rounds,
            }
    finally:
        s020.extract_delta_summary = orig_extract
        s020.sum_deltas = orig_sum
        s020.clean6.wipe_both_rustfs_and_start = orig_wipe
        s020.prepare_shared_base = orig_prep
    return out


def build_report_md(summary: dict) -> str:
    md = [
        "# `supp-osdi-021-orthogonal-ablation`: 2×2 Orthogonal Ablation & Sync-Engine vs. Stripe-Geometry Report\n",
        f"- Generated (UTC): `{summary['timestamp_utc']}`",
        f"- Seeds: `{summary['seeds']}` (`N={len(summary['seeds'])}`)",
        "- Verification: 100% direct byte-for-byte cross-host cold check on `A355` (**ZERO hashes / checksums**).\n",
    ]
    ml = summary.get("part1_ml_32a", {}).get("arms") or {}
    if ml:
        md += [
            "## Part 1: 32-Agent ML Rollouts (aligned to `supp-osdi-019` `table9_ml`)\n",
            "| Arm | `pack_build_s` | `prep_s` | `active_run_s` (`[min..max]`, CV%) | `total_s` | `TPH` | Redis Cmds | S3 GET / PUT | Shard Read (`MiB`) | Disk R / W (`MiB`) | Verify |",
            "|---|---:|---:|---|---:|---:|---:|---:|---:|---:|:---:|",
        ]
        for cname, a in ml.items():
            st = a["stats"]
            md.append(
                f"| `{cname}` | {st['pack_build_seconds']['median']:.2f} | {st['workspace_prepare_seconds']['median']:.3f} "
                f"| **{st['active_run_seconds']['median']:.2f}** (`[{st['active_run_seconds']['min']:.2f}..{st['active_run_seconds']['max']:.2f}]`, {st['active_run_seconds']['cv_pct']:.1f}%) "
                f"| {st['total_seconds']['median']:.2f} | **{st['tasks_per_hour']['median']:.1f}** "
                f"| {st['redis_rpcs_delta']['median']:,.0f} "
                f"| {st['s3_gets']['median']:,.0f} / {st['s3_puts']['median']:,.0f} "
                f"| {st['rustfs_shard_read_bytes']['median']/1048576:.1f} "
                f"| {st['diskstats_read_bytes']['median']/1048576:.1f} / {st['diskstats_write_bytes']['median']/1048576:.1f} "
                f"| {'PASS' if a['all_verified'] else 'FAIL'} |"
            )
        md.append("")

    rp = summary.get("part2_replay_64a_100k", {}).get("arms") or {}
    if rp:
        md += [
            "## Part 2: 64-Agent 100K-File Replay (aligned to `supp-osdi-020`)\n",
            "| Arm | `base_prep_s` | `ws_prep_s` (`fork_s`) | P2 `disc_mean_s` | P3 `replay_fs_s` | `E2E_FS_TPH` (`[min..max]`, CV%) | `E2E_WALL_s` (`TPH`) | Redis Total (P2) | S3 GET / PUT | Shard Read (`GiB`) | Disk R / W (`GiB`) | Verify |",
            "|---|---:|---:|---:|---:|---|---:|---:|---:|---:|---:|:---:|",
        ]
        for gid, a in rp.items():
            st = a["stats"]
            md.append(
                f"| `{gid}` | {st['base_prepare_seconds']['median']:.1f} "
                f"| {st['workspace_prepare_seconds']['median']:.2f} ({st['fork_cli_seconds']['median']:.2f}) "
                f"| {st['discovery_mean_seconds']['median']:.2f} | {st['replay_fs_mean_seconds']['median']:.2f} "
                f"| **{st['e2e_fs_active_tph']['median']:.1f}** (`[{st['e2e_fs_active_tph']['min']:.1f}..{st['e2e_fs_active_tph']['max']:.1f}]`, {st['e2e_fs_active_tph']['cv_pct']:.1f}%) "
                f"| {st['e2e_wall_seconds']['median']:.1f} ({st['e2e_wall_tph']['median']:.1f}) "
                f"| {st['redis_total_commands']['median']:,.0f} ({st['redis_p2_commands']['median']:,.0f}) "
                f"| {st['s3_gets']['median']:,.0f} / {st['s3_puts']['median']:,.0f} "
                f"| {st['rustfs_shard_read_bytes']['median']/1073741824:.2f} "
                f"| {st['backend_physical_read_bytes']['median']/1073741824:.2f} / {st['backend_physical_write_bytes']['median']/1073741824:.2f} "
                f"| {'PASS' if a['all_verified'] else 'FAIL'} |"
            )
        md.append("")
    return "\n".join(md) + "\n"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--part", choices=["ml", "replay", "all"], default="all")
    ap.add_argument("--ml-arms", nargs="+", default=None)
    ap.add_argument("--replay-arms", nargs="+", default=None)
    ap.add_argument("--smoke", action="store_true")
    args = ap.parse_args()

    t0 = time.monotonic()
    sum_path = OUT_DIR / "summary.json"
    summary = (
        json.loads(sum_path.read_text(encoding="utf-8"))
        if sum_path.exists()
        else {
            "experiment": "supp-osdi-021-orthogonal-ablation",
            "seeds": [SEEDS[0]] if args.smoke else list(SEEDS),
            "zero_hash_direct_byte_verify": True,
        }
    )

    ensure_redis_ready()
    try:
        if args.part in ("ml", "all"):
            summary["part1_ml_32a"] = run_ml_part(args.ml_arms, smoke=args.smoke)
            summary["timestamp_utc"] = datetime.now(timezone.utc).isoformat()
            save_json(sum_path, summary)
            (OUT_DIR / "REPORT.md").write_text(build_report_md(summary), encoding="utf-8")

        if args.part in ("replay", "all"):
            summary["part2_replay_64a_100k"] = run_replay_part(args.replay_arms, smoke=args.smoke)
            summary["timestamp_utc"] = datetime.now(timezone.utc).isoformat()
            save_json(sum_path, summary)
            (OUT_DIR / "REPORT.md").write_text(build_report_md(summary), encoding="utf-8")
    finally:
        print("\n[FINAL-RESTORE] Restoring dynamic RustFS :9000 with layout gates (True, True)...", flush=True)
        try:
            s020.clean6.wipe_both_rustfs_and_start("dynamic", "s021-final-restore")
            exp1.set_dynamic_rustfs_layout_gates(block_hint_enable=True, quantum_enable=True)
            s020.drop_all_6_nodes()
        except Exception as exc:
            print(f"[WARN] Final restore error: {exc}", flush=True)

    summary["elapsed_seconds"] = round(time.monotonic() - t0, 2)
    summary["timestamp_utc"] = datetime.now(timezone.utc).isoformat()
    save_json(sum_path, summary)
    (OUT_DIR / "REPORT.md").write_text(build_report_md(summary), encoding="utf-8")
    print(f"\n=== SUPP-021 COMPLETE ({summary['elapsed_seconds']}s) -> {sum_path} ===", flush=True)


if __name__ == "__main__":
    main()
