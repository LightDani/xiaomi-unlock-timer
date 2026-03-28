"""Per-run console and JSONL logging for the Xiaomi unlock CLI."""

import json
import sys
from datetime import datetime
from pathlib import Path

from colorama import Fore

LOGS_DIR = Path("logs")
RUN_LOGGER = None
col_g = Fore.GREEN

class TeeStream:
    """Duplicate console output to a persistent log file."""

    def __init__(self, primary, secondary):
        self.primary = primary
        self.secondary = secondary

    @property
    def encoding(self):
        return getattr(self.primary, "encoding", "utf-8")

    def write(self, data):
        self.primary.write(data)
        self.secondary.write(data)
        return len(data)

    def flush(self):
        self.primary.flush()
        self.secondary.flush()

    def isatty(self):
        return self.primary.isatty()

    def fileno(self):
        return self.primary.fileno()

class RunLogger:
    """Persist a full console log plus structured JSONL events for one run."""

    def __init__(
        self,
        session_id,
        console_path,
        events_path,
        console_handle,
        events_handle,
        original_stdout,
        original_stderr,
    ):
        self.session_id = session_id
        self.console_path = console_path
        self.events_path = events_path
        self.console_handle = console_handle
        self.events_handle = events_handle
        self.original_stdout = original_stdout
        self.original_stderr = original_stderr
        self.closed = False

    def event(self, name, **payload):
        record = {
            "session_id": self.session_id,
            "logged_at": datetime.now().astimezone().isoformat(),
            "event": name,
            "data": _json_ready(payload),
        }
        self.events_handle.write(json.dumps(record, ensure_ascii=True) + "\n")
        self.events_handle.flush()

    def close(self):
        if self.closed:
            return
        self.event("session_end")
        sys.stdout = self.original_stdout
        sys.stderr = self.original_stderr
        self.console_handle.close()
        self.events_handle.close()
        self.closed = True

def _json_ready(value):
    """Convert runtime values into JSON-serializable data."""

    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(key): _json_ready(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_ready(item) for item in value]
    return value

def log_event(name, **payload):
    """Write one structured event when run logging is enabled."""

    if RUN_LOGGER is None:
        return
    RUN_LOGGER.event(name, **payload)

def setup_run_logging(script_version=None):
    """Create per-run log files and tee stdout/stderr into the console log."""

    global RUN_LOGGER
    if RUN_LOGGER is not None:
        return RUN_LOGGER

    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    started_at = datetime.now().astimezone()
    session_id = started_at.strftime("%Y%m%d_%H%M%S")
    console_path = LOGS_DIR / f"run_{session_id}.log"
    events_path = LOGS_DIR / f"run_{session_id}.jsonl"
    console_handle = console_path.open("a", encoding="utf-8", buffering=1)
    events_handle = events_path.open("a", encoding="utf-8", buffering=1)

    RUN_LOGGER = RunLogger(
        session_id=session_id,
        console_path=console_path,
        events_path=events_path,
        console_handle=console_handle,
        events_handle=events_handle,
        original_stdout=sys.stdout,
        original_stderr=sys.stderr,
    )
    sys.stdout = TeeStream(RUN_LOGGER.original_stdout, console_handle)
    sys.stderr = TeeStream(RUN_LOGGER.original_stderr, console_handle)

    log_event(
        "session_start",
        script_version=script_version,
        cwd=Path.cwd(),
        console_log=console_path,
        event_log=events_path,
    )
    print(col_g + "[Log files]: " + Fore.RESET + f"{console_path} | {events_path}")
    return RUN_LOGGER

def close_run_logging():
    """Flush and close the current run log files if logging is enabled."""

    global RUN_LOGGER
    if RUN_LOGGER is None:
        return
    RUN_LOGGER.close()
    RUN_LOGGER = None

