"""CLI entry point for the Xiaomi unlock timer."""

from colorama import Fore

from .latency import collect_dynamic_offsets
from .orchestration import execute_request_strategy
from .run_logging import close_run_logging, log_event, setup_run_logging
from .shared import (
    SCRIPT_VERSION,
    clear_screen,
    close_with_prompt,
    col_g,
    col_y,
    col_yb,
    generate_device_id,
    load_cookie_value,
)
from .timing import (
    get_initial_beijing_time,
    get_next_midnight,
    refresh_time_anchor,
    resolve_execution_target,
)
from .xiaomi_api import HTTP11Session, check_unlock_status

def main():
    """CLI entry point for single-token execution, calibration, and requests."""

    clear_screen()
    setup_run_logging(script_version=SCRIPT_VERSION)
    try:
        print(col_yb + f"{SCRIPT_VERSION}:")
        print(col_y + "Checking account status" + Fore.RESET)

        cookie_value = load_cookie_value()
        device_id = generate_device_id()
        session = HTTP11Session()
        log_event("main_start", script_version=SCRIPT_VERSION)

        if not check_unlock_status(session, cookie_value, device_id):
            return

        anchor = get_initial_beijing_time()
        if anchor is None:
            close_with_prompt("Failed to set start time.")

        target_midnight = get_next_midnight(anchor.beijing_time)
        log_event("midnight_target", target_midnight=target_midnight)
        print(
            col_g
            + "[Midnight target]: "
            + Fore.RESET
            + target_midnight.strftime("%Y-%m-%d %H:%M:%S.%f")
        )

        profile = collect_dynamic_offsets(anchor, target_midnight)
        anchor = refresh_time_anchor(anchor, target_midnight)
        target_midnight = resolve_execution_target(anchor, target_midnight)

        print(
            col_g
            + "[Final target anchor]: "
            + Fore.RESET
            + target_midnight.strftime("%Y-%m-%d %H:%M:%S.%f")
        )
        log_event("final_target_anchor", target_midnight=target_midnight)

        execute_request_strategy(
            session=session,
            cookie_value=cookie_value,
            device_id=device_id,
            anchor=anchor,
            target_midnight=target_midnight,
            profile=profile,
        )
    finally:
        close_run_logging()

