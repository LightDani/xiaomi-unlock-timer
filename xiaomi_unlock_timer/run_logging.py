"""No-op runtime hooks for the stable release branch."""


def log_event(name, **payload):
    """Ignore structured debug events on the stable branch."""

    return None


def setup_run_logging(script_version=None):
    """Keep the stable branch free from runtime file logging."""

    return None


def close_run_logging():
    """Stable branch does not keep open log resources."""

    return None
