"""HTTP session management and Xiaomi API state machine."""

import json
import time
from datetime import timedelta
from statistics import median

import urllib3
from colorama import Fore

from .run_logging import log_event
from .shared import (
    APP_VERSION_CODE,
    APP_VERSION_NAME,
    APPLY_URL,
    MAX_POST_MIDNIGHT_ATTEMPTS,
    POST_MIDNIGHT_LIMIT_REACHED_DELAY_SECONDS,
    PREWARM_CONNECT_TIMEOUT_SECONDS,
    PREWARM_CUTOFF_MARGIN_MS,
    PREWARM_LEAD_SECONDS,
    PREWARM_MAX_ATTEMPTS,
    PREWARM_READ_TIMEOUT_SECONDS,
    STATUS_URL,
    WorkerState,
    clear_retry_delay_override,
    col_g,
    col_y,
    stop_execution,
)
from .timing import get_current_beijing_time, wait_until_beijing_time

def build_cookie_headers(cookie_value, device_id):
    """Build Xiaomi app-like cookie headers for status/apply requests."""

    return {
        "Cookie": (
            f"new_bbs_serviceToken={cookie_value};"
            f"versionCode={APP_VERSION_CODE};"
            f"versionName={APP_VERSION_NAME};"
            f"deviceId={device_id};"
        )
    }

def prewarm_api_connection(session, cookie_value, device_id, anchor, target_midnight, first_scheduled_time):
    """Best-effort warm a keep-alive lane, but never spend the first shot window."""

    prewarm_time = target_midnight - timedelta(seconds=PREWARM_LEAD_SECONDS)
    latest_finish_time = first_scheduled_time - timedelta(milliseconds=PREWARM_CUTOFF_MARGIN_MS)
    now = get_current_beijing_time(anchor)

    if now < prewarm_time:
        print(col_y + "\nWaiting for connection prewarm window" + Fore.RESET)
        wait_until_beijing_time(anchor, prewarm_time, spin_window_ms=1.0)
        now = get_current_beijing_time(anchor)

    if now >= latest_finish_time:
        log_event(
            "prewarm_skipped",
            reason="missed_cutoff_before_start",
            now=now,
            latest_finish_time=latest_finish_time,
        )
        print(
            col_y
            + "[Prewarm]: "
            + Fore.RESET
            + "Skipping prewarm because the first shot window is already too close."
        )
        return None

    log_event(
        "prewarm_start",
        prewarm_time=prewarm_time,
        latest_finish_time=latest_finish_time,
        first_scheduled_time=first_scheduled_time,
    )
    print(col_y + "Pre-warming connection to the Xiaomi API host" + Fore.RESET)
    warm_rtts_ms = []
    headers = build_cookie_headers(cookie_value, device_id)

    for attempt in range(PREWARM_MAX_ATTEMPTS):
        now = get_current_beijing_time(anchor)
        remaining_seconds = (latest_finish_time - now).total_seconds()
        if remaining_seconds <= 0:
            log_event(
                "prewarm_skipped",
                reason="cutoff_reached",
                attempt=attempt + 1,
                now=now,
                latest_finish_time=latest_finish_time,
            )
            print(
                col_y
                + "[Prewarm]: "
                + Fore.RESET
                + "Cutoff reached before the next prewarm attempt; proceeding to scheduled shots."
            )
            break

        connect_timeout = max(0.05, min(PREWARM_CONNECT_TIMEOUT_SECONDS, remaining_seconds / 2))
        read_timeout = max(0.05, min(PREWARM_READ_TIMEOUT_SECONDS, max(remaining_seconds - connect_timeout, 0.05)))
        timeout = urllib3.Timeout(connect=connect_timeout, read=read_timeout)

        start_ns = time.perf_counter_ns()
        response = session.make_request(
            "GET",
            STATUS_URL,
            headers=headers,
            timeout=timeout,
            suppress_network_errors=True,
        )
        if response is None:
            log_event(
                "prewarm_unavailable",
                attempt=attempt + 1,
                connect_timeout=connect_timeout,
                read_timeout=read_timeout,
            )
            print(
                f"[Prewarm {attempt + 1}/{PREWARM_MAX_ATTEMPTS}] unavailable within bounded timeout"
            )
        else:
            try:
                _ = response.data
                rtt_ms = (time.perf_counter_ns() - start_ns) / 1_000_000
                warm_rtts_ms.append(rtt_ms)
                log_event(
                    "prewarm_sample",
                    attempt=attempt + 1,
                    rtt_ms=rtt_ms,
                    connect_timeout=connect_timeout,
                    read_timeout=read_timeout,
                )
                print(
                    col_g
                    + f"[Prewarm {attempt + 1}/{PREWARM_MAX_ATTEMPTS}]: "
                    + Fore.RESET
                    + f"status RTT {rtt_ms:.2f} ms"
                )
            except Exception as exc:
                log_event("prewarm_error", attempt=attempt + 1, error=str(exc))
                print(f"[Prewarm {attempt + 1}/{PREWARM_MAX_ATTEMPTS}] failed: {exc}")
            finally:
                response.release_conn()

    if warm_rtts_ms:
        warm_median = float(median(warm_rtts_ms))
        log_event("prewarm_summary", median_rtt_ms=warm_median, samples_ms=warm_rtts_ms)
        print(
            col_g
            + "[Prewarm RTT median]: "
            + Fore.RESET
            + f"{warm_median:.2f} ms"
        )
        return warm_median

    log_event("prewarm_summary", median_rtt_ms=None, samples_ms=warm_rtts_ms)
    print(
        col_y
        + "[Prewarm]: "
        + Fore.RESET
        + "No warm lane was established inside the bounded timeout; continuing with scheduled shots."
    )
    return None

def register_post_midnight_attempt(worker_state, shot_time, target_midnight):
    """Count one post-midnight attempt and block sends beyond the request-lane budget."""

    if worker_state is None or target_midnight is None or shot_time < target_midnight:
        return True

    if worker_state.post_midnight_attempts >= MAX_POST_MIDNIGHT_ATTEMPTS:
        worker_state.retry_delay_override = None
        worker_state.stopped_due_to_post_midnight_budget = True
        print(
            col_y
            + "[Status]: "
            + Fore.RESET
            + f"{worker_state.shot_label} has no remaining post-midnight attempt budget; stopping the request lane."
        )
        return False

    worker_state.post_midnight_attempts += 1
    return True

def finalize_post_midnight_attempt(worker_state, shot_time, target_midnight, reason):
    """Stop the request lane when its latest post-midnight attempt exhausts the budget."""

    if worker_state is None or target_midnight is None or shot_time is None or shot_time < target_midnight:
        return True

    if worker_state.post_midnight_attempts < MAX_POST_MIDNIGHT_ATTEMPTS:
        return True

    worker_state.retry_delay_override = None
    worker_state.stopped_due_to_post_midnight_budget = True
    print(
        col_y
        + "[Status]: "
        + Fore.RESET
        + f"{worker_state.shot_label} exhausted its {MAX_POST_MIDNIGHT_ATTEMPTS}-attempt post-midnight budget after {reason}; stopping the request lane."
    )
    return False

def parse_json_response(response):
    """Decode an urllib3 response as JSON and release its connection."""

    response_data = response.data
    response.release_conn()
    return json.loads(response_data.decode("utf-8"))

def check_unlock_status(
    session,
    cookie_value,
    device_id,
    interactive=True,
    coordinator=None,
):
    """Read Xiaomi account state and decide whether the workflow may continue."""

    try:
        response = session.make_request(
            "GET",
            STATUS_URL,
            headers=build_cookie_headers(cookie_value, device_id),
        )
        if response is None:
            print("[Error] Unlock status unavailable.")
            return False

        response_data = parse_json_response(response)
        log_event("status_check", response=response_data)

        if response_data.get("code") == 100004:
            return stop_execution(
                "[Error] Cookie expired, need an updated one.",
                interactive=interactive,
                coordinator=coordinator,
            )

        data = response_data.get("data", {})
        is_pass = data.get("is_pass")
        button_state = data.get("button_state")
        deadline_format = data.get("deadline_format", "")

        if is_pass == 4:
            if button_state == 1:
                print(
                    col_g
                    + "[Account status]: "
                    + Fore.RESET
                    + "It is possible to send the request."
                )
                return True

            if button_state == 2:
                message = (
                    col_g
                    + "[Account status]: "
                    + Fore.RESET
                    + f"Blocked to send requests until {deadline_format} (Month/Day)."
                )
                if interactive:
                    print(message)
                    answer = input(
                        f"Continue ({col_b}Yes/No{Fore.RESET})?: "
                    ).strip().lower()
                    if answer in {"y", "yes"}:
                        return True
                    return stop_execution(
                        "Request cancelled by user.",
                        interactive=interactive,
                        coordinator=coordinator,
                    )
                return stop_execution(
                    message,
                    interactive=interactive,
                    coordinator=coordinator,
                )

            if button_state == 3:
                message = (
                    col_g
                    + "[Account status]: "
                    + Fore.RESET
                    + "The account was created less than 30 days ago."
                )
                if interactive:
                    print(message)
                    answer = input(
                        f"Continue ({col_b}Yes/No{Fore.RESET})?: "
                    ).strip().lower()
                    if answer in {"y", "yes"}:
                        return True
                    return stop_execution(
                        "Request cancelled by user.",
                        interactive=interactive,
                        coordinator=coordinator,
                    )
                return stop_execution(
                    message,
                    interactive=interactive,
                    coordinator=coordinator,
                )

        if is_pass == 1:
            return stop_execution(
                col_g
                + "[Account status]: "
                + Fore.RESET
                + f"The request was approved, unlocking is possible until {deadline_format}.",
                interactive=interactive,
                coordinator=coordinator,
            )

        return stop_execution(
            col_g + "[Account status]: " + Fore.RESET + "Status unknown.",
            interactive=interactive,
            coordinator=coordinator,
        )
    except json.JSONDecodeError:
        print("[Status check error] Invalid JSON response.")
        return False
    except Exception as exc:
        print(f"[Status check error] {exc}")
        return False

class HTTP11Session:
    """Thin urllib3 wrapper with Xiaomi-specific defaults and timeouts."""

    def __init__(self):
        self.http = urllib3.PoolManager(
            maxsize=10,
            retries=True,
            timeout=urllib3.Timeout(connect=2.0, read=15.0),
            headers={},
        )

    def make_request(self, method, url, headers=None, body=None, timeout=None, suppress_network_errors=False):
        """Send one HTTP request and return the raw urllib3 response object."""

        try:
            request_headers = {}
            if headers:
                request_headers.update(headers)
                request_headers["Content-Type"] = "application/json; charset=utf-8"

            request_headers.setdefault("Accept-Encoding", "gzip, deflate, br")
            request_headers.setdefault("User-Agent", "okhttp/4.12.0")
            request_headers.setdefault("Connection", "keep-alive")

            if method == "POST":
                if body is None:
                    body = b'{"is_retry":true}'
                request_headers["Content-Length"] = str(len(body))

            request_kwargs = {
                "headers": request_headers,
                "body": body,
                "preload_content": False,
            }
            if timeout is not None:
                request_kwargs["timeout"] = timeout

            return self.http.request(method, url, **request_kwargs)
        except Exception as exc:
            if not suppress_network_errors:
                print(f"[Network error] {exc}")
            return None

def handle_apply_response(
    session,
    cookie_value,
    device_id,
    json_response,
    anchor=None,
    shot_time=None,
    target_midnight=None,
    worker_state=None,
    interactive=True,
    coordinator=None,
):
    """Interpret Xiaomi apply responses and decide retry, local stop, or global stop."""

    code = json_response.get("code")
    data = json_response.get("data", {})
    log_event(
        "apply_response",
        shot_label=getattr(worker_state, "shot_label", None),
        shot_time=shot_time,
        code=code,
        apply_result=data.get("apply_result"),
        response=json_response,
    )

    if code == 0:
        apply_result = data.get("apply_result")
        if apply_result == 1:
            clear_retry_delay_override(worker_state)
            print(
                col_g
                + "[Status]: "
                + Fore.RESET
                + "Request approved, verifying status..."
            )
            return check_unlock_status(
                session,
                cookie_value,
                device_id,
                interactive=interactive,
                coordinator=coordinator,
            )

        if apply_result == 3:
            deadline_format = data.get("deadline_format", "Not specified")
            response_time = (
                get_current_beijing_time(anchor) if anchor is not None else shot_time
            )
            allow_followup_retry = (
                worker_state is None or worker_state.allow_followup_retry
            )

            if (
                worker_state is not None
                and target_midnight is not None
                and shot_time is not None
                and shot_time < target_midnight
            ):
                clear_retry_delay_override(worker_state)
                if allow_followup_retry:
                    worker_state.retry_delay_override = max(
                        (target_midnight - response_time).total_seconds(),
                        0.001,
                    )
                    log_event(
                        "apply_decision",
                        decision="limit_reached_pre_midnight",
                        shot_label=worker_state.shot_label,
                        shot_time=shot_time,
                        response_time=response_time,
                    )
                    print(
                        col_y
                        + "[Status]: "
                        + Fore.RESET
                        + f"{worker_state.shot_label} got 'Limit reached' before 00:00 Beijing; treating it as early-window noise and retrying when the window opens."
                    )
                else:
                    log_event(
                        "apply_decision",
                        decision="limit_reached_pre_midnight_one_shot",
                        shot_label=worker_state.shot_label,
                        shot_time=shot_time,
                        response_time=response_time,
                    )
                    print(
                        col_y
                        + "[Status]: "
                        + Fore.RESET
                        + f"{worker_state.shot_label} got 'Limit reached' before 00:00 Beijing; treating it as early-window noise and leaving follow-up to the serial retry lane."
                    )
                return True

            if worker_state is not None and shot_time is not None and target_midnight is not None:
                clear_retry_delay_override(worker_state)
                if allow_followup_retry:
                    if not finalize_post_midnight_attempt(
                        worker_state,
                        shot_time,
                        target_midnight,
                        "'Limit reached' responses",
                    ):
                        return False
                    log_event(
                        "apply_decision",
                        decision="limit_reached_post_midnight",
                        shot_label=worker_state.shot_label,
                        attempt=worker_state.post_midnight_attempts,
                    )
                    print(
                        col_y
                        + "[Status]: "
                        + Fore.RESET
                        + f"{worker_state.shot_label} got 'Limit reached' after 00:00 Beijing on attempt {worker_state.post_midnight_attempts}/{MAX_POST_MIDNIGHT_ATTEMPTS}; retrying while budget remains."
                    )
                    worker_state.retry_delay_override = (
                        POST_MIDNIGHT_LIMIT_REACHED_DELAY_SECONDS
                    )
                else:
                    log_event(
                        "apply_decision",
                        decision="limit_reached_post_midnight_one_shot",
                        shot_label=worker_state.shot_label,
                        shot_time=shot_time,
                    )
                    print(
                        col_y
                        + "[Status]: "
                        + Fore.RESET
                        + f"{worker_state.shot_label} got 'Limit reached' after 00:00 Beijing; recording it as a one-shot scheduled attempt and leaving follow-up to the serial retry lane."
                    )
                return True

            return stop_execution(
                col_g
                + "[Status]: "
                + Fore.RESET
                + f"Request not sent, the limit has been reached. Please try again after {deadline_format} (Month/Day).",
                interactive=interactive,
                coordinator=coordinator,
            )

        if apply_result == 4:
            clear_retry_delay_override(worker_state)
            deadline_format = data.get("deadline_format", "Not specified")
            return stop_execution(
                col_g
                + "[Status]: "
                + Fore.RESET
                + f"The request was not sent, a block was imposed until {deadline_format} (Month/Day).",
                interactive=interactive,
                coordinator=coordinator,
            )

        clear_retry_delay_override(worker_state)
        print(
            col_g
            + "[Status]: "
            + Fore.RESET
            + f"Unknown apply_result: {apply_result}"
        )
        print(col_g + "[Full answer]: " + Fore.RESET + f"{json_response}")
        return finalize_post_midnight_attempt(
            worker_state,
            shot_time,
            target_midnight,
            f"apply_result {apply_result}",
        )

    if code == 100001:
        clear_retry_delay_override(worker_state)
        print(col_g + "[Status]: " + Fore.RESET + "The request was rejected...")
        print(col_g + "[Full answer]: " + Fore.RESET + f"{json_response}")
        return finalize_post_midnight_attempt(
            worker_state,
            shot_time,
            target_midnight,
            "rejections",
        )

    if code == 100003:
        print(
            col_g
            + "[Status]: "
            + Fore.RESET
            + "The request may have been approved, checking status..."
        )
        print(col_g + "[Full answer]: " + Fore.RESET + f"{json_response}")
        clear_retry_delay_override(worker_state)
        return check_unlock_status(
            session,
            cookie_value,
            device_id,
            interactive=interactive,
            coordinator=coordinator,
        )

    if code is not None:
        clear_retry_delay_override(worker_state)
        print(
            col_g
            + "[Status]: "
            + Fore.RESET
            + f"Unknown status of the request: {code}"
        )
        print(col_g + "[Full answer]: " + Fore.RESET + f"{json_response}")
        return finalize_post_midnight_attempt(
            worker_state,
            shot_time,
            target_midnight,
            f"status code {code}",
        )

    clear_retry_delay_override(worker_state)
    print(
        col_g
        + "[Error]: "
        + Fore.RESET
        + "Answer does not contain the required code."
    )
    print(col_g + "[Full answer]: " + Fore.RESET + f"{json_response}")
    return finalize_post_midnight_attempt(
        worker_state,
        shot_time,
        target_midnight,
        "responses without a code",
    )

def send_apply_request(
    session,
    cookie_value,
    device_id,
    anchor,
    request_label=None,
    target_midnight=None,
    worker_state=None,
    scheduled_time=None,
    interactive=True,
    coordinator=None,
):
    """Send one apply request and delegate the response to the state machine."""

    if coordinator is not None and coordinator.stop_event.is_set():
        return False

    label_prefix = f"[{request_label}] " if request_label else ""
    shot_time = get_current_beijing_time(anchor)
    if not register_post_midnight_attempt(worker_state, shot_time, target_midnight):
        return False

    post_midnight_note = ""
    if (
        worker_state is not None
        and target_midnight is not None
        and shot_time >= target_midnight
    ):
        post_midnight_note = (
            f" [post-midnight attempt {worker_state.post_midnight_attempts}/{MAX_POST_MIDNIGHT_ATTEMPTS}]"
        )

    schedule_delta_ms = None
    drift_note = ""
    if scheduled_time is not None:
        schedule_delta_ms = (shot_time - scheduled_time).total_seconds() * 1000
        drift_note = f" [schedule drift {schedule_delta_ms:+.3f} ms]"

    log_event(
        "apply_send",
        request_label=request_label,
        shot_time=shot_time,
        scheduled_time=scheduled_time,
        schedule_delta_ms=schedule_delta_ms,
        post_midnight_attempt=getattr(worker_state, "post_midnight_attempts", None),
        target_midnight=target_midnight,
    )
    print(
        col_g
        + f"{label_prefix}[Request]: "
        + Fore.RESET
        + f"Sending request at {shot_time.strftime('%Y-%m-%d %H:%M:%S.%f')} (UTC+8){post_midnight_note}{drift_note}"
    )

    response = session.make_request(
        "POST",
        APPLY_URL,
        headers=build_cookie_headers(cookie_value, device_id),
    )
    if response is None:
        log_event("apply_network_error", request_label=request_label, shot_time=shot_time)
        return finalize_post_midnight_attempt(
            worker_state,
            shot_time,
            target_midnight,
            "network timeouts",
        )

    response_time = get_current_beijing_time(anchor)
    log_event(
        "apply_answer",
        request_label=request_label,
        shot_time=shot_time,
        response_time=response_time,
        elapsed_ms=(response_time - shot_time).total_seconds() * 1000,
    )
    print(
        col_g
        + f"{label_prefix}[Answer]: "
        + Fore.RESET
        + f"Answer received at {response_time.strftime('%Y-%m-%d %H:%M:%S.%f')} (UTC+8)"
    )

    try:
        json_response = parse_json_response(response)
        return handle_apply_response(
            session,
            cookie_value,
            device_id,
            json_response,
            anchor=anchor,
            shot_time=shot_time,
            target_midnight=target_midnight,
            worker_state=worker_state,
            interactive=interactive,
            coordinator=coordinator,
        )
    except json.JSONDecodeError:
        print(
            col_g
            + f"{label_prefix}[Error]: "
            + Fore.RESET
            + "The JSON could not be decoded..."
        )
        return finalize_post_midnight_attempt(
            worker_state,
            shot_time,
            target_midnight,
            "JSON decode errors",
        )
    except Exception as exc:
        print(
            col_g
            + f"{label_prefix}[Error processing answer]: "
            + Fore.RESET
            + f"{exc}"
        )
        return finalize_post_midnight_attempt(
            worker_state,
            shot_time,
            target_midnight,
            "response-processing errors",
        )

