import threading

_kill_lock = threading.Lock()
_killed = False


def is_killed() -> bool:
    """Returns True if the global emergency kill switch is active."""
    with _kill_lock:
        return _killed


def trigger_kill_switch() -> bool:
    """Activates the global emergency kill switch, halting tool execution and scheduler polling."""
    global _killed
    with _kill_lock:
        _killed = True
        return _killed


def reset_kill_switch() -> bool:
    """Resets the global emergency kill switch back to active operation."""
    global _killed
    with _kill_lock:
        _killed = False
        return _killed
