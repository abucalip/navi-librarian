"""Process-wide guard for Deezer REST, anonymous login and biography requests."""

import os
import threading
import time

_INITIAL_DELAY = 30 * 60
_MAX_DELAY = 6 * 60 * 60
_DENIED = {401, 403, 410}
# Quota, permission, token and OAuth errors, including numeric strings.
_ERROR_CODES = {"4", "100", "200", "300", "401", "403", "410"}


class Circuit:
    """Three consecutive denials open the circuit. A failed retry doubles the delay."""

    def __init__(self):
        self._lock = threading.Lock()
        self._failures = 0
        self._until = 0.0
        self._delay = _INITIAL_DELAY

    def ready(self):
        with self._lock:
            return time.monotonic() >= self._until

    def record(self, denied):
        with self._lock:
            now = time.monotonic()
            if now < self._until:  # Ignore late responses from requests already in flight.
                return
            if not denied:
                self._failures = 0
                self._delay = _INITIAL_DELAY
                return
            self._failures += 1
            if self._failures >= 3:
                self._until = now + self._delay
                self._delay = min(2 * self._delay, _MAX_DELAY)


_circuit = Circuit()


def available(environ=None):
    """Check before scheduling work and again at the network boundary."""
    env = os.environ if environ is None else environ
    return env.get("DEEZER_ENABLED", "true").strip().lower() not in {
        "0", "false", "no", "off"
    } and _circuit.ready()


def request_json(send, url, **kwargs):
    """Return a Deezer object or raise a retryable failure, never a catalog miss."""
    if not available():
        raise ValueError("Deezer unavailable")
    response = send(url, **kwargs)
    status = getattr(response, "status_code", 200)
    if status != 200:
        _circuit.record(status in _DENIED)
        raise ValueError(f"Deezer HTTP {status}")
    payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError("Invalid Deezer response")
    error = payload.get("error")
    denied = isinstance(error, dict) and str(error.get("code")) in _ERROR_CODES
    _circuit.record(denied)
    if error or payload.get("errors"):
        raise ValueError("Deezer API error")
    return payload


def search_results(get, url, **kwargs):
    """Only a valid list can establish a definitive empty answer."""
    items = request_json(get, url, **kwargs).get("data")
    if not isinstance(items, list):
        raise ValueError("Invalid Deezer results")
    return items
