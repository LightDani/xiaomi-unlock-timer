"""Scheduled-shot orchestration and serialized retry fallback."""

import threading

from colorama import Fore

from .run_logging import log_event
from .shared import (
    ExecutionCoordinator,
    STALE_SHOT_SKIP_THRESHOLD_MS,
    WorkerState,
    col_g,
    col_y,
    sleep_with_stop,
)
from .timing import (
    build_arrival_estimate,
    format_shot_offset,
    get_current_beijing_time,
    get_scheduled_time,
    wait_until_beijing_time,
)
from .xiaomi_api import prewarm_api_connection, send_apply_request

def get_retry_delay_seconds(retry_count):
    """Return the serialized retry backoff for the single request lane."""

    if retry_count >= 6:
        return 0.50
    if retry_count >= 3:
        return 0.25
    return 0.10

def run_scheduled_shot(
    session,
    cookie_value,
    device_id,
    anchor,
    target_midnight,
    index,
    scheduled_time,
    coordinator,
):
    """Wait for one scheduled timestamp, send one request, then exit."""

    request_label = f"Shot {index}/3"
    stop_event = coordinator.stop_event if coordinator is not None else None
    if not wait_until_beijing_time(
        anchor,
        scheduled_time,
        spin_window_ms=1.0,
        stop_event=stop_event,
    ):
        return

    now = get_current_beijing_time(anchor)
    drift_ms = (now - scheduled_time).total_seconds() * 1000
    if drift_ms > STALE_SHOT_SKIP_THRESHOLD_MS:
        log_event(
            "scheduled_shot_skipped",
            request_label=request_label,
            scheduled_time=scheduled_time,
            actual_time=now,
            drift_ms=drift_ms,
        )
        print(
            col_y
            + "[Schedule]: "
            + Fore.RESET
            + f"Skipping {request_label} because it is already {drift_ms:.2f} ms late."
        )
        return

    shot_state = WorkerState(
        shot_label=request_label,
        allow_followup_retry=False,
    )
    send_apply_request(
        session,
        cookie_value,
        device_id,
        anchor,
        request_label=request_label,
        target_midnight=target_midnight,
        worker_state=shot_state,
        scheduled_time=scheduled_time,
        interactive=False,
        coordinator=coordinator,
    )

def run_scheduled_bracket(
    session,
    cookie_value,
    device_id,
    anchor,
    target_midnight,
    scheduled_shots,
    coordinator,
):
    """Fire the three scheduled bracket shots independently at their own timestamps."""

    log_event(
        "scheduled_bracket_start",
        shots=[
            {"index": index, "scheduled_time": scheduled_time}
            for index, _, scheduled_time in scheduled_shots
        ],
    )
    threads = []
    for index, _, scheduled_time in scheduled_shots:
        thread = threading.Thread(
            target=run_scheduled_shot,
            name=f"scheduled-shot-{index}",
            kwargs={
                "session": session,
                "cookie_value": cookie_value,
                "device_id": device_id,
                "anchor": anchor,
                "target_midnight": target_midnight,
                "index": index,
                "scheduled_time": scheduled_time,
                "coordinator": coordinator,
            },
            daemon=True,
        )
        threads.append(thread)
        thread.start()

    for thread in threads:
        thread.join()

    log_event(
        "scheduled_bracket_complete",
        stop_requested=coordinator.stop_event.is_set() if coordinator is not None else False,
    )

def run_retry_lane(session, cookie_value, device_id, anchor, target_midnight, coordinator=None):
    """Continue with serialized retries after the scheduled bracket phase."""

    lane_state = WorkerState(shot_label="Retry 1")
    stop_event = coordinator.stop_event if coordinator is not None else None

    if get_current_beijing_time(anchor) < target_midnight:
        if not wait_until_beijing_time(
            anchor,
            target_midnight,
            spin_window_ms=1.0,
            stop_event=stop_event,
        ):
            return lane_state

    retry_count = 0
    while not lane_state.stopped_due_to_post_midnight_budget:
        if coordinator is not None and coordinator.stop_event.is_set():
            return lane_state

        request_label = f"Retry {retry_count + 1}"
        lane_state.shot_label = request_label
        if not send_apply_request(
            session,
            cookie_value,
            device_id,
            anchor,
            request_label=request_label,
            target_midnight=target_midnight,
            worker_state=lane_state,
            interactive=False,
            coordinator=coordinator,
        ):
            return lane_state

        delay_seconds = lane_state.retry_delay_override
        lane_state.retry_delay_override = None
        if delay_seconds is None:
            delay_seconds = get_retry_delay_seconds(retry_count)
        retry_count += 1

        if not sleep_with_stop(delay_seconds, stop_event):
            return lane_state

    return lane_state

def execute_request_strategy(session, cookie_value, device_id, anchor, target_midnight, profile):
    """Prewarm best-effort, fire the scheduled bracket, then fall back to one retry lane."""

    scheduled_shots = []
    coordinator = ExecutionCoordinator()

    print(col_y + "\nRequest to unlock bootloader" + Fore.RESET)
    log_event("request_lane_start", target_midnight=target_midnight)
    for index, offset_ms in enumerate(profile.offsets_ms, start=1):
        scheduled_time = get_scheduled_time(target_midnight, offset_ms)
        scheduled_shots.append((index, offset_ms, scheduled_time))
        print(
            col_g
            + f"[Shot {index}/3]: "
            + Fore.RESET
            + f"{format_shot_offset(offset_ms)} -> {scheduled_time.strftime('%Y-%m-%d %H:%M:%S.%f')}"
        )

    arrival_estimates = []
    for index, offset_ms, scheduled_time in scheduled_shots:
        arrival_estimate = build_arrival_estimate(offset_ms, profile)
        arrival_estimates.append(
            {
                "index": index,
                "offset_ms": offset_ms,
                "scheduled_time": scheduled_time,
                **arrival_estimate,
            }
        )
        print(
            col_g
            + f"[Shot {index}/3 arrival estimate]: "
            + Fore.RESET
            + (
                f"p10 {format_shot_offset(arrival_estimate['p10_arrival_ms'])}, "
                f"p50 {format_shot_offset(arrival_estimate['p50_arrival_ms'])}, "
                f"p90 {format_shot_offset(arrival_estimate['p90_arrival_ms'])} "
                f"-> {arrival_estimate['classification']}"
            )
        )

    log_event(
        "scheduled_shots",
        shots=[
            {"index": index, "offset_ms": offset_ms, "scheduled_time": scheduled_time}
            for index, offset_ms, scheduled_time in scheduled_shots
        ],
    )
    log_event("arrival_estimates", shots=arrival_estimates)
    print("Don't close this window...")
    prewarm_api_connection(
        session,
        cookie_value,
        device_id,
        anchor,
        target_midnight,
        first_scheduled_time=scheduled_shots[0][2],
    )
    run_scheduled_bracket(
        session,
        cookie_value,
        device_id,
        anchor,
        target_midnight,
        scheduled_shots,
        coordinator,
    )

    if finalize_coordinated_stop(coordinator):
        return

    lane_state = run_retry_lane(
        session,
        cookie_value,
        device_id,
        anchor,
        target_midnight,
        coordinator=coordinator,
    )

    if finalize_coordinated_stop(coordinator):
        return

    if lane_state.stopped_due_to_post_midnight_budget:
        print(
            col_y
            + "[Status]: "
            + Fore.RESET
            + "The request lane stopped after exhausting its post-midnight attempt budget."
        )
        return

    print(
        col_y
        + "[Status]: "
        + Fore.RESET
        + "The request lane finished without a terminal success state."
    )

