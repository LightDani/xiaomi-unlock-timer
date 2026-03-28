"""Shared constants, runtime state, and small helpers for the Xiaomi unlock CLI."""

import hashlib
import os
import random
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from colorama import Fore, Style, init

from .run_logging import log_event

NTP_SERVERS = [
    "ntp.aliyun.com",
    "ntp.tencent.com",
    "cn.pool.ntp.org",
    "edu.ntp.org.cn",
    "time.apple.com",
    "time.google.com",
    "pool.ntp.org",
]

MI_SERVERS = ["161.117.96.161", "20.157.18.26"]
LATENCY_PROBE_TARGETS = [
    ("sgp-api.buy.mi.com", 443, "MI API", True),
    (MI_SERVERS[0], 443, "MI Primary", False),
    (MI_SERVERS[1], 443, "MI Secondary", False),
]
CALIBRATION_CHECKPOINTS_SECONDS = [240, 150, 75, 20]
MAX_POST_MIDNIGHT_ATTEMPTS = 4
POST_MIDNIGHT_LIMIT_REACHED_DELAY_SECONDS = 0.05
FINAL_NTP_REFRESH_LEAD_SECONDS = 30
PREWARM_LEAD_SECONDS = 5
PREWARM_MAX_ATTEMPTS = 1
PREWARM_CONNECT_TIMEOUT_SECONDS = 0.35
PREWARM_READ_TIMEOUT_SECONDS = 0.35
PREWARM_CUTOFF_MARGIN_MS = 150.0
STALE_SHOT_SKIP_THRESHOLD_MS = 200.0
SCRIPT_VERSION = "ARU_FHL_v070425"
APP_VERSION_CODE = "500411"
APP_VERSION_NAME = "5.4.11"
STATUS_URL = "https://sgp-api.buy.mi.com/bbs/api/global/user/bl-switch/state"
APPLY_URL = "https://sgp-api.buy.mi.com/bbs/api/global/apply/bl-auth"
TOKEN_FILE = Path("token.txt")
BEIJING_TZ = ZoneInfo("Asia/Shanghai")

init(autoreset=True)
col_g = Fore.GREEN
col_gb = Style.BRIGHT + Fore.GREEN
col_b = Fore.BLUE
col_bb = Style.BRIGHT + Fore.BLUE
col_y = Fore.YELLOW
col_yb = Style.BRIGHT + Fore.YELLOW
col_r = Fore.RED
col_rb = Style.BRIGHT + Fore.RED

@dataclass
class TimeAnchor:
    """Anchor that maps Beijing wall-clock time onto local monotonic time."""

    beijing_time: datetime
    monotonic_ns: int
    ntp_offset_ms: float
    ntp_delay_ms: float

@dataclass
class LatencySample:
    """One observed latency sample for a probe target."""

    label: str
    rtt_ms: float
    method: str
    is_primary_target: bool

@dataclass
class LatencyProfile:
    """Latency statistics plus a narrow three-shot bracket around midnight."""

    raw_rtt_ms: list[float]
    primary_rtt_ms: list[float]
    one_way_p10_ms: float
    one_way_p50_ms: float
    one_way_p90_ms: float
    median_one_way_ms: float
    jitter_ms: float
    offsets_ms: list[float]

@dataclass
class WorkerState:
    """Mutable request state for one-shot scheduled sends or the serialized retry lane."""

    shot_label: str
    post_midnight_attempts: int = 0
    retry_delay_override: float | None = None
    stopped_due_to_post_midnight_budget: bool = False
    allow_followup_retry: bool = True

class ExecutionCoordinator:
    """Coordinate cooperative stop requests across scheduled shots and the retry lane."""

    def __init__(self):
        self.stop_event = threading.Event()
        self._lock = threading.Lock()
        self.terminal_message = None
        self.prompt_required = True

    def request_stop(self, message, prompt=True):
        with self._lock:
            if self.terminal_message is None:
                self.terminal_message = message
                self.prompt_required = prompt
        self.stop_event.set()

def clear_screen():
    """Clear the terminal on Windows and POSIX shells."""

    os.system("cls" if os.name == "nt" else "clear")

def close_with_prompt(message):
    """Print a final message, wait for Enter, then terminate the program."""

    log_event("close_prompt", message=message)
    print(message)
    input("Press Enter to close...")
    raise SystemExit

def stop_execution(message, interactive=True, coordinator=None, prompt=True):
    """Stop now in interactive mode or signal a cooperative stop otherwise."""

    if interactive:
        close_with_prompt(message)

    if coordinator is not None:
        coordinator.request_stop(message, prompt=prompt)
    return False

def finalize_coordinated_stop(coordinator):
    """Surface a coordinated terminal stop once background work has drained."""

    if coordinator is None or coordinator.terminal_message is None:
        return False
    if coordinator.prompt_required:
        close_with_prompt(coordinator.terminal_message)
    print(coordinator.terminal_message)
    return True

def sleep_with_stop(delay_seconds, stop_event=None):
    """Sleep unless a stop event is raised; report whether sleeping completed."""

    if delay_seconds <= 0:
        return stop_event is None or not stop_event.is_set()
    if stop_event is None:
        time.sleep(delay_seconds)
        return True
    return not stop_event.wait(delay_seconds)

def clear_retry_delay_override(worker_state):
    """Clear transient retry-delay overrides without touching attempt budgets."""

    if worker_state is None:
        return
    worker_state.retry_delay_override = None

def generate_device_id():
    """Generate a stable-looking pseudo device identifier for request cookies."""

    random_data = f"{random.random()}-{time.time_ns()}"
    return hashlib.sha1(random_data.encode("utf-8")).hexdigest().upper()

def load_cookie_value():
    """Load exactly one token from `token.txt` with basic validation."""

    if not TOKEN_FILE.exists():
        close_with_prompt(f"{col_rb}[Error]: {Fore.RESET}Missing {TOKEN_FILE}.")

    tokens = [
        line.strip()
        for line in TOKEN_FILE.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if not tokens:
        close_with_prompt(
            f"{col_rb}[Error]: {Fore.RESET}{TOKEN_FILE} does not contain a token."
        )

    if len(tokens) != 1:
        close_with_prompt(
            f"{col_rb}[Error]: {Fore.RESET}{TOKEN_FILE} must contain exactly one non-empty line."
        )

    return tokens[0]

def percentile(sorted_values, ratio):
    """Linearly interpolate a percentile from a pre-sorted list."""

    if not sorted_values:
        return 0.0

    position = (len(sorted_values) - 1) * ratio
    lower_index = int(position)
    upper_index = min(lower_index + 1, len(sorted_values) - 1)
    weight = position - lower_index
    lower_value = sorted_values[lower_index]
    upper_value = sorted_values[upper_index]
    return lower_value + (upper_value - lower_value) * weight

def clamp(value, lower, upper):
    """Clamp a numeric value into an inclusive range."""

    return max(lower, min(upper, value))

def unique_desc(values):
    """Return rounded unique values in descending order."""

    unique_values = []
    for value in sorted(values, reverse=True):
        rounded = round(value, 2)
        if rounded not in unique_values:
            unique_values.append(rounded)
    return unique_values

