"""Time synchronization and midnight-window helpers."""

import time
from datetime import datetime, timedelta, timezone
from statistics import median

import ntplib
from colorama import Fore

from .run_logging import log_event
from .shared import (
    BEIJING_TZ,
    FINAL_NTP_REFRESH_LEAD_SECONDS,
    NTP_SERVERS,
    TimeAnchor,
    col_g,
    col_y,
    sleep_with_stop,
)

def get_next_midnight(beijing_time):
    """Return the next Beijing midnight after the provided Beijing timestamp."""

    next_day = beijing_time + timedelta(days=1)
    return next_day.replace(hour=0, minute=0, second=0, microsecond=0)

def format_shot_offset(offset_ms):
    """Format a signed shot offset relative to midnight."""

    prefix = "T+" if offset_ms >= 0 else "T-"
    return f"{prefix}{abs(offset_ms):.2f} ms"

def classify_arrival_window(p10_arrival_ms, p90_arrival_ms):
    """Classify whether an estimated arrival window falls before, after, or across midnight."""

    if p10_arrival_ms >= 0:
        return "likely_after_midnight"
    if p90_arrival_ms < 0:
        return "likely_before_midnight"
    return "crosses_midnight"

def build_arrival_estimate(offset_ms, profile):
    """Estimate arrival relative to midnight from one-way latency quantiles."""

    p10_arrival_ms = offset_ms + profile.one_way_p10_ms
    p50_arrival_ms = offset_ms + profile.one_way_p50_ms
    p90_arrival_ms = offset_ms + profile.one_way_p90_ms
    return {
        "p10_arrival_ms": round(p10_arrival_ms, 2),
        "p50_arrival_ms": round(p50_arrival_ms, 2),
        "p90_arrival_ms": round(p90_arrival_ms, 2),
        "classification": classify_arrival_window(p10_arrival_ms, p90_arrival_ms),
    }

def get_scheduled_time(target_midnight, offset_ms):
    """Return the execution timestamp for a signed offset around midnight."""

    return target_midnight + timedelta(milliseconds=offset_ms)

def get_current_beijing_time(anchor):
    """Convert the monotonic elapsed time since the anchor into Beijing time."""

    elapsed_ns = time.monotonic_ns() - anchor.monotonic_ns
    return anchor.beijing_time + timedelta(seconds=elapsed_ns / 1_000_000_000)

def get_target_monotonic_ns(anchor, target_time):
    """Map a target Beijing timestamp onto local monotonic nanoseconds."""

    delta_seconds = (target_time - anchor.beijing_time).total_seconds()
    return anchor.monotonic_ns + int(delta_seconds * 1_000_000_000)

def wait_until_beijing_time(anchor, target_time, spin_window_ms=2.0, stop_event=None):
    """Wait for a Beijing target time using coarse sleep plus a final spin wait."""

    target_ns = get_target_monotonic_ns(anchor, target_time)
    spin_window_ns = int(spin_window_ms * 1_000_000)

    while True:
        if stop_event is not None and stop_event.is_set():
            return False
        remaining_ns = target_ns - time.monotonic_ns()
        if remaining_ns <= 0:
            return True
        if remaining_ns > 5_000_000_000:
            if not sleep_with_stop(
                (remaining_ns - 1_500_000_000) / 1_000_000_000,
                stop_event,
            ):
                return False
        elif remaining_ns > 250_000_000:
            if not sleep_with_stop(
                (remaining_ns - 25_000_000) / 1_000_000_000,
                stop_event,
            ):
                return False
        elif remaining_ns > spin_window_ns:
            if not sleep_with_stop(
                max((remaining_ns - spin_window_ns) / 1_000_000_000, 0.0),
                stop_event,
            ):
                return False
        else:
            while time.monotonic_ns() < target_ns:
                if stop_event is not None and stop_event.is_set():
                    return False
                pass
            return True

def get_initial_beijing_time():
    """Query several NTP servers and build a median-based Beijing time anchor."""

    client = ntplib.NTPClient()
    ntp_offsets_ms = []
    ntp_delays_ms = []

    print(col_y + "\nSynchronizing time with NTP servers" + Fore.RESET)
    for server in NTP_SERVERS:
        try:
            response = client.request(server, version=3, timeout=1.0)
            offset_ms = response.offset * 1000
            delay_ms = response.delay * 1000
            ntp_offsets_ms.append(offset_ms)
            ntp_delays_ms.append(delay_ms)
            log_event("ntp_sample", server=server, offset_ms=offset_ms, rtt_ms=delay_ms)
            print(
                col_g
                + f"[NTP] {server}: "
                + Fore.RESET
                + f"offset {offset_ms:+.3f} ms, RTT {delay_ms:.3f} ms"
            )
        except Exception as exc:
            log_event("ntp_error", server=server, error=str(exc))
            print(f"Error connecting to {server}: {exc}")

    if not ntp_offsets_ms:
        print("Can't connect with any NTP server.")
        return None

    median_offset_ms = median(ntp_offsets_ms)
    median_delay_ms = median(ntp_delays_ms)
    anchor_wall_ns = time.time_ns()
    anchor_monotonic_ns = time.monotonic_ns()
    corrected_utc = datetime.fromtimestamp(
        anchor_wall_ns / 1_000_000_000, timezone.utc
    ) + timedelta(milliseconds=median_offset_ms)
    beijing_time = corrected_utc.astimezone(BEIJING_TZ)

    print(
        col_g
        + "[Time in Beijing]: "
        + Fore.RESET
        + f"{beijing_time.strftime('%Y-%m-%d %H:%M:%S.%f')}"
    )
    print(
        col_g
        + "[NTP median]: "
        + Fore.RESET
        + f"offset {median_offset_ms:+.3f} ms, RTT {median_delay_ms:.3f} ms"
    )

    log_event(
        "ntp_anchor",
        beijing_time=beijing_time,
        median_offset_ms=median_offset_ms,
        median_delay_ms=median_delay_ms,
    )

    return TimeAnchor(
        beijing_time=beijing_time,
        monotonic_ns=anchor_monotonic_ns,
        ntp_offset_ms=median_offset_ms,
        ntp_delay_ms=median_delay_ms,
    )

def refresh_time_anchor(anchor, target_midnight):
    """Refresh the NTP anchor shortly before execution for lower final drift."""

    refresh_time = target_midnight - timedelta(seconds=FINAL_NTP_REFRESH_LEAD_SECONDS)
    now = get_current_beijing_time(anchor)

    if now < refresh_time:
        print(col_y + "\nWaiting for final NTP refresh window" + Fore.RESET)
        wait_until_beijing_time(anchor, refresh_time, spin_window_ms=1.5)

    print(col_y + "Refreshing NTP anchor for the final stretch" + Fore.RESET)
    refreshed_anchor = get_initial_beijing_time()
    return refreshed_anchor or anchor

def resolve_execution_target(anchor, original_target_midnight):
    """Keep the original target if a late refresh crosses the midnight boundary."""

    refreshed_target_midnight = get_next_midnight(anchor.beijing_time)
    if (
        anchor.beijing_time >= original_target_midnight
        and refreshed_target_midnight > original_target_midnight
    ):
        print(
            col_y
            + "[Time warning]: "
            + Fore.RESET
            + "Final NTP refresh completed after the target window; keeping the original midnight target so requests are sent immediately."
        )
        return original_target_midnight
    return refreshed_target_midnight

