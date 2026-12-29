"""Pacing and in-memory, content-free metrics for the single Gmail sync worker."""

import math
import secrets
import time
from collections import deque
from email.utils import parsedate_to_datetime
from threading import Event, Lock

import requests


class Stopped(Exception):
    pass


def retry_after(value):
    if not value:
        return 0
    try:
        value = value.strip()
        if value.isdecimal():
            return int(value)
        return max(0, math.ceil(parsedate_to_datetime(value).timestamp() - time.time()))
    except (ValueError, OverflowError, TypeError, OSError):
        return 0


def rate_limited(response):
    if response.status_code != 403:
        return response.status_code == 429
    try:
        error = response.json()["error"]
        reasons = {item.get("reason") for item in error.get("errors", [])}
        return (
            bool(
                reasons
                & {"rateLimitExceeded", "userRateLimitExceeded", "quotaExceeded"}
            )
            or error.get("status") == "RESOURCE_EXHAUSTED"
        )
    except (ValueError, TypeError, KeyError, AttributeError):
        return False


class SyncPolicy:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.cancel = Event()
        self.lock = Lock()
        self.started = clock()
        self.last = -math.inf
        self.limit = 5.0
        self.streak = 0
        self.limits = 0
        self.until = 0
        self.reason = None
        self.errors = deque(maxlen=10)
        self.requests = deque(maxlen=100)
        self.batches = deque()

    def begin(self):
        with self.lock:
            self.until = 0
            self.reason = None

    def wait(self, seconds):
        while seconds > 0:
            step = min(seconds, 300)
            if self.cancel.wait(step):
                raise Stopped()
            seconds -= step
        if self.cancel.is_set():
            raise Stopped()

    def record(self, label, delay=0, limited=False):
        # Labels are fixed categories and numeric HTTP codes, never exception text.
        with self.lock:
            if limited:
                self.limits += 1
                self.limit = max(0.25, self.limit / 2)
            self.streak = 0
            self.reason = label if delay else None
            self.until = self.clock() + delay
            self.errors.appendleft(
                {"time": int(time.time()), "label": label, "delay": delay}
            )

    def batch(self, checked, added):
        with self.lock:
            now = self.clock()
            self.batches.append((now, checked, added))
            while self.batches and now - self.batches[0][0] >= 60:
                self.batches.popleft()

    def snapshot(self, remaining=None):
        with self.lock:
            now = self.clock()
            recent = [item for item in self.batches if now - item[0] < 60]
            checked = sum(item[1] for item in recent)
            seconds = min(60, now - self.started)
            eta = None
            if remaining and remaining > 0 and checked and seconds >= 15:
                eta = math.ceil(remaining * seconds / checked)
            return {
                "requests_per_second": sum(now - t < 10 for t in self.requests) / 10,
                "limit": round(self.limit, 2),
                "rate_limits": self.limits,
                "indexed_last_minute": sum(item[2] for item in recent),
                "retry_in": max(0, math.ceil(self.until - now)),
                "retry_reason": self.reason,
                "eta_seconds": eta,
                "errors": list(self.errors),
            }

    def request(self, session, url, **kwargs):
        attempt = 0
        while True:
            self.wait(self.last + 1 / self.limit - self.clock())
            with self.lock:
                self.last = self.clock()
                self.requests.append(self.last)
                self.until = 0
                self.reason = None
            limited = False
            floor = 0
            try:
                response = session.get(url, **kwargs)
            except requests.exceptions.SSLError:
                raise
            except (requests.Timeout, requests.ConnectionError):
                label = "Network timeout or connection failure"
            else:
                code = response.status_code
                limited = rate_limited(response)
                if not limited and code != 408 and not 500 <= code < 600:
                    if 200 <= code < 300:
                        with self.lock:
                            self.streak += 1
                            if self.streak >= 30:
                                self.limit = min(5, self.limit + 0.5)
                                self.streak = 0
                    return response
                label = f"HTTP {code}" + (
                    " · rate limit" if limited else " · transient error"
                )
                floor = retry_after(response.headers.get("Retry-After"))
                response.close()
            # Positive jitter does not undercut either the base delay or Google's floor.
            base = min(300, 2 << min(attempt, 8))
            delay = max(floor, min(300, base + secrets.randbelow(1000) / 1000))
            self.record(label, delay, limited)
            self.wait(delay)
            attempt += 1


class PacedSession:
    def __init__(self, session, policy):
        self.session = session
        self.policy = policy

    def get(self, url, **kwargs):
        return self.policy.request(self.session, url, **kwargs)
