"""Latency probes and dynamic shot-profile construction."""

import socket
import time
from datetime import timedelta
from statistics import median, pstdev

from colorama import Fore
from icmplib import ping
from icmplib.exceptions import ICMPLibError

from .run_logging import log_event
from .shared import (
    CALIBRATION_CHECKPOINTS_SECONDS,
    LATENCY_PROBE_TARGETS,
    LatencyProfile,
    LatencySample,
    clamp,
    col_g,
    col_y,
    percentile,
)
from .timing import format_shot_offset, get_current_beijing_time, wait_until_beijing_time

def probe_icmp_latency_ms(host):
    """Measure RTT with unprivileged ICMP when the environment allows it."""

    try:
        result = ping(host, count=2, interval=0.2, timeout=0.5, privileged=False)
    except (ICMPLibError, OSError, PermissionError):
        return None, None

    avg_rtt = getattr(result, "avg_rtt", None)
    if getattr(result, "is_alive", False) and avg_rtt is not None:
        return float(avg_rtt), "icmp"
    return None, None

def probe_tcp_latency_ms(host, port):
    """Fallback RTT estimate based on TCP connect time."""

    samples_ms = []
    for _ in range(2):
        start_ns = time.perf_counter_ns()
        try:
            with socket.create_connection((host, port), timeout=0.75):
                samples_ms.append((time.perf_counter_ns() - start_ns) / 1_000_000)
        except OSError:
            continue
        time.sleep(0.05)

    if samples_ms:
        return float(median(samples_ms)), "tcp"
    return None, None

def collect_latency_round():
    """Collect one latency sample round across all configured probe targets."""

    round_samples = []
    print(col_y + "\nCollecting latency samples" + Fore.RESET)

    for host, port, label, is_primary_target in LATENCY_PROBE_TARGETS:
        latency_ms, method = probe_icmp_latency_ms(host)
        if latency_ms is None:
            latency_ms, method = probe_tcp_latency_ms(host, port)

        if latency_ms is None:
            log_event("latency_sample_unavailable", label=label, host=host, port=port)
            print(f"[Latency] {label}: unavailable")
            continue

        round_samples.append(
            LatencySample(
                label=label,
                rtt_ms=float(latency_ms),
                method=method,
                is_primary_target=is_primary_target,
            )
        )
        log_event(
            "latency_sample",
            label=label,
            host=host,
            port=port,
            rtt_ms=latency_ms,
            method=method,
            is_primary_target=is_primary_target,
        )
        print(
            col_g
            + f"[Latency] {label}: "
            + Fore.RESET
            + f"{latency_ms:.2f} ms via {method}"
        )

    return round_samples

def build_dynamic_offsets(samples):
    """Build a narrow three-shot bracket around midnight for one request lane."""

    if not samples:
        return LatencyProfile(
            raw_rtt_ms=[],
            primary_rtt_ms=[],
            one_way_p10_ms=0.0,
            one_way_p50_ms=0.0,
            one_way_p90_ms=0.0,
            median_one_way_ms=0.0,
            jitter_ms=0.0,
            offsets_ms=[-90.0, -24.0, 18.0],
        )

    raw_rtt_ms = [sample.rtt_ms for sample in samples]
    primary_rtt_ms = [sample.rtt_ms for sample in samples if sample.is_primary_target]
    support_one_way_ms = sorted(value / 2 for value in raw_rtt_ms)
    primary_one_way_ms = sorted(value / 2 for value in primary_rtt_ms) or support_one_way_ms

    median_one_way_ms = percentile(primary_one_way_ms, 0.50)
    p10 = percentile(primary_one_way_ms, 0.10)
    p50 = percentile(primary_one_way_ms, 0.50)
    p90 = percentile(primary_one_way_ms, 0.90)
    jitter_ms = (
        pstdev(primary_one_way_ms)
        if len(primary_one_way_ms) > 1
        else max(median_one_way_ms * 0.1, 1.0)
    )
    jitter_ms = max(jitter_ms, 1.0)

    pre_aggressive = clamp(
        (p50 * 0.18) + min(jitter_ms * 0.25, 14.0) + 4.0,
        18.0,
        90.0,
    )
    pre_safe = clamp(
        (p10 * 0.08) + min(jitter_ms * 0.12, 4.0) + 2.0,
        6.0,
        28.0,
    )
    if pre_safe >= pre_aggressive:
        pre_safe = max(6.0, pre_aggressive - 12.0)

    post_fallback = clamp(
        pre_safe + max(8.0, min(jitter_ms * 0.20, 12.0)),
        12.0,
        36.0,
    )

    offsets_ms = [
        -round(pre_aggressive, 2),
        -round(pre_safe, 2),
        round(post_fallback, 2),
    ]

    return LatencyProfile(
        raw_rtt_ms=raw_rtt_ms,
        primary_rtt_ms=primary_rtt_ms,
        one_way_p10_ms=p10,
        one_way_p50_ms=p50,
        one_way_p90_ms=p90,
        median_one_way_ms=median_one_way_ms,
        jitter_ms=jitter_ms,
        offsets_ms=offsets_ms,
    )

def collect_dynamic_offsets(anchor, target_midnight):
    """Sample latency near the target window and build the final shot profile."""

    raw_samples = []

    for seconds_before in CALIBRATION_CHECKPOINTS_SECONDS:
        checkpoint = target_midnight - timedelta(seconds=seconds_before)
        now = get_current_beijing_time(anchor)

        log_event("latency_checkpoint", seconds_before=seconds_before, checkpoint=checkpoint)
        if now < checkpoint:
            print(
                col_y
                + f"\nLatency checkpoint at T-{seconds_before}s"
                + Fore.RESET
            )
            wait_until_beijing_time(anchor, checkpoint, spin_window_ms=1.5)
        else:
            print(
                col_y
                + f"\nLatency checkpoint T-{seconds_before}s already passed, sampling now"
                + Fore.RESET
            )

        round_samples = collect_latency_round()
        if not round_samples:
            continue

        raw_samples.extend(round_samples)
        round_median = median(sample.rtt_ms for sample in round_samples)
        log_event(
            "latency_round",
            seconds_before=seconds_before,
            median_rtt_ms=round_median,
            samples=[
                {
                    "label": sample.label,
                    "rtt_ms": sample.rtt_ms,
                    "method": sample.method,
                    "is_primary_target": sample.is_primary_target,
                }
                for sample in round_samples
            ],
        )
        print(
            col_g
            + "[Latency round median RTT]: "
            + Fore.RESET
            + f"{round_median:.2f} ms"
        )

    if not raw_samples:
        print(
            col_y
            + "[Latency] No remote samples available, falling back to conservative offsets."
            + Fore.RESET
        )

    profile = build_dynamic_offsets(raw_samples)
    print(
        col_g
        + "[Shot profile]: "
        + Fore.RESET
        + ", ".join(format_shot_offset(offset) for offset in profile.offsets_ms)
    )
    if profile.primary_rtt_ms:
        print(
            col_g
            + "[Primary target RTT median]: "
            + Fore.RESET
            + f"{median(profile.primary_rtt_ms):.2f} ms"
        )
    print(
        col_g
        + "[API-centric one-way p10/p50/p90]: "
        + Fore.RESET
        + f"{profile.one_way_p10_ms:.2f} / {profile.one_way_p50_ms:.2f} / {profile.one_way_p90_ms:.2f} ms"
    )
    print(
        col_g
        + "[API-centric one-way median/jitter]: "
        + Fore.RESET
        + f"{profile.median_one_way_ms:.2f} ms / {profile.jitter_ms:.2f} ms"
    )
    log_event(
        "shot_profile",
        offsets_ms=profile.offsets_ms,
        primary_rtt_ms=profile.primary_rtt_ms,
        one_way_p10_ms=profile.one_way_p10_ms,
        one_way_p50_ms=profile.one_way_p50_ms,
        one_way_p90_ms=profile.one_way_p90_ms,
        median_one_way_ms=profile.median_one_way_ms,
        jitter_ms=profile.jitter_ms,
    )
    return profile

