"""
Client-side view of the Anthropic API rate limits, used only by the
optional parallel batch mode.

Anthropic reports the organisation's limits and remaining capacity on
every /v1/messages response in headers:

    anthropic-ratelimit-requests-{limit,remaining,reset}
    anthropic-ratelimit-input-tokens-{limit,remaining,reset}
    anthropic-ratelimit-output-tokens-{limit,remaining,reset}
    retry-after                       (seconds; on most 429s)

Limits are a token bucket that refills continuously at limit/60 per
second. Only uncached input tokens count toward the input limit, and
max_tokens does not count toward the output limit; output is charged as
it is generated. (Anthropic API docs, "Rate limits".)

RateLimitState keeps the latest header values and, for calls made by
parallel workers, acts as a gate: before a call is sent, acquire()
waits until the estimated capacity -- the last reported remaining
amount, plus refill since then, minus what this app already has in
flight -- covers the call. The estimate is deliberately conservative.

Sequential (default) runs never call acquire(); headers are recorded
passively and nothing waits.
"""
import threading
import time
from datetime import datetime
from typing import Optional, Dict, Any


class BatchCancelled(Exception):
    """Raised inside a gated call when the user cancelled the batch."""


_BUCKETS = ('requests', 'input_tokens', 'output_tokens')


def _parse_int(v) -> Optional[int]:
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return None


def _parse_reset(v) -> Optional[float]:
    if not v:
        return None
    try:
        s = str(v).strip().replace('Z', '+00:00')
        return datetime.fromisoformat(s).timestamp()
    except (TypeError, ValueError):
        return None


def _parse_retry_after(v) -> Optional[float]:
    try:
        f = float(str(v).strip())
        return f if f >= 0 else None
    except (TypeError, ValueError):
        return None


class RateLimitState:
    # Keep a little headroom below each reported limit.
    SAFETY_FRACTION = 0.05
    # Default pause after a 429 that carries no retry-after header.
    DEFAULT_COOLDOWN = 5.0
    # Longest single sleep inside acquire(), so cancel stays responsive.
    POLL = 0.25

    def __init__(self):
        self._lock = threading.Lock()
        self.buckets: Dict[str, Dict[str, Any]] = {
            b: {'limit': None, 'remaining': None, 'reset': None, 'at': None}
            for b in _BUCKETS}
        self.cooldown_until = 0.0
        self.throttle_count = 0          # 429/529 responses seen
        self.last_throttle_at = None
        self.inflight = {b: 0 for b in _BUCKETS}
        self.avg_output = 400.0          # running estimate per call
        self.waiting = 0                 # gated calls currently waiting
        self.wait_reason = ""
        self.updated_at = None

    # ── recording ────────────────────────────────────────────────────

    def update_from_headers(self, headers) -> bool:
        """Record anthropic-ratelimit-* headers. Never raises."""
        try:
            if not headers:
                return False
            got = False
            now = time.time()
            with self._lock:
                for b in _BUCKETS:
                    pre = f'anthropic-ratelimit-{b.replace("_", "-")}'
                    lim = _parse_int(headers.get(f'{pre}-limit'))
                    rem = _parse_int(headers.get(f'{pre}-remaining'))
                    if lim is None and rem is None:
                        continue
                    got = True
                    bk = self.buckets[b]
                    if lim is not None:
                        bk['limit'] = lim
                    if rem is not None:
                        bk['remaining'] = rem
                        bk['at'] = now
                    bk['reset'] = _parse_reset(headers.get(f'{pre}-reset'))
                if got:
                    self.updated_at = now
            return got
        except Exception:
            return False

    def record_throttle(self, status: int, retry_after=None):
        """A 429 (rate limited) or 529 (overloaded) came back."""
        ra = _parse_retry_after(retry_after)
        with self._lock:
            self.throttle_count += 1
            self.last_throttle_at = time.time()
            pause = ra if ra is not None else self.DEFAULT_COOLDOWN
            self.cooldown_until = max(self.cooldown_until,
                                      time.time() + pause)
        return ra

    def note_output(self, tokens: int):
        try:
            t = max(0, int(tokens))
        except (TypeError, ValueError):
            return
        with self._lock:
            self.avg_output = 0.8 * self.avg_output + 0.2 * t

    # ── queries ──────────────────────────────────────────────────────

    def has_data(self, max_age: Optional[float] = None) -> bool:
        with self._lock:
            if self.updated_at is None:
                return False
            if max_age is not None and time.time() - self.updated_at > max_age:
                return False
            return any(self.buckets[b]['limit'] for b in _BUCKETS)

    def _available(self, b: str, now: float) -> Optional[float]:
        """Estimated capacity now (continuous refill), or None if the
        server never reported this bucket. Caller holds the lock."""
        bk = self.buckets[b]
        lim = bk['limit']
        if not lim:
            return None
        if bk['remaining'] is None or bk['at'] is None:
            return float(lim)
        refill = lim * max(0.0, now - bk['at']) / 60.0
        return min(float(lim), bk['remaining'] + refill)

    def snapshot(self) -> Dict[str, Any]:
        now = time.time()
        with self._lock:
            out = {b: dict(self.buckets[b]) for b in _BUCKETS}
            for b in _BUCKETS:
                out[b]['available_now'] = self._available(b, now)
            out.update({
                'cooldown_remaining': max(0.0, self.cooldown_until - now),
                'throttle_count': self.throttle_count,
                'inflight': dict(self.inflight),
                'waiting': self.waiting,
                'wait_reason': self.wait_reason,
                'updated_at': self.updated_at,
            })
            return out

    # ── gate (parallel workers only) ────────────────────────────────

    def acquire(self, est_input: int, cancel_event: Optional[threading.Event] = None):
        """Block until a call of ~est_input input tokens fits within the
        estimated remaining capacity, then reserve it. Returns a ticket
        for release(). Raises BatchCancelled if the batch is cancelled
        while waiting."""
        counted_wait = False
        try:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise BatchCancelled()
                with self._lock:
                    now = time.time()
                    need = {
                        'requests': 1.0,
                        'input_tokens': float(max(1, est_input)),
                        'output_tokens': float(max(1.0, self.avg_output)),
                    }
                    wait, reason = 0.0, ""
                    if now < self.cooldown_until:
                        wait = self.cooldown_until - now
                        reason = "server asked to retry later"
                    else:
                        for b in _BUCKETS:
                            avail = self._available(b, now)
                            if avail is None:
                                continue
                            lim = self.buckets[b]['limit']
                            usable = avail - lim * self.SAFETY_FRACTION
                            # A single call larger than the bucket can
                            # still go once nothing else is in flight.
                            n = min(need[b], lim * (1 - self.SAFETY_FRACTION))
                            deficit = self.inflight[b] + n - usable
                            if deficit > 0:
                                rate = lim / 60.0
                                w = deficit / rate if rate > 0 else 1.0
                                if w > wait:
                                    wait = w
                                    reason = {
                                        'requests': "requests-per-minute limit",
                                        'input_tokens': "input-tokens-per-minute limit",
                                        'output_tokens': "output-tokens-per-minute limit",
                                    }[b]
                    if wait <= 0:
                        ticket = dict(need)
                        for b in _BUCKETS:
                            self.inflight[b] += ticket[b]
                        if counted_wait:
                            self.waiting -= 1
                            counted_wait = False
                        if self.waiting == 0:
                            self.wait_reason = ""
                        return ticket
                    if not counted_wait:
                        self.waiting += 1
                        counted_wait = True
                    self.wait_reason = f"{reason} (~{max(1, int(wait))}s)"
                time.sleep(min(self.POLL, max(0.02, wait)))
        finally:
            if counted_wait:
                with self._lock:
                    self.waiting -= 1
                    if self.waiting == 0:
                        self.wait_reason = ""

    def release(self, ticket):
        if not ticket:
            return
        with self._lock:
            for b in _BUCKETS:
                self.inflight[b] = max(0, self.inflight[b] - ticket.get(b, 0))

    def sleep(self, seconds: float, cancel_event=None):
        """Sleep, waking early (with BatchCancelled) on cancel."""
        end = time.time() + max(0.0, seconds)
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise BatchCancelled()
            left = end - time.time()
            if left <= 0:
                return
            time.sleep(min(self.POLL, left))


def suggest_workers(snapshot: Dict[str, Any], user_max: int) -> int:
    """Starting ceiling on concurrent calls given the account's limits.

    Uses the requests-per-minute limit: one worker making a call every
    ~3 s uses ~20 requests/minute, so allow rpm/20 workers -- about half
    the RPM budget even if calls are faster than that. Token limits are
    handled call-by-call by the gate."""
    rpm = (snapshot.get('requests') or {}).get('limit')
    if not rpm:
        return min(2, user_max)
    return max(1, min(user_max, int(rpm) // 20))


def describe_limits(snapshot: Dict[str, Any]) -> str:
    """Human-readable summary for the settings dialog."""
    def fmt(b, unit):
        bk = snapshot.get(b) or {}
        lim, rem = bk.get('limit'), bk.get('remaining')
        if not lim:
            return f"{unit}: not reported"
        return f"{unit}: {lim:,}/min (remaining {rem:,})" if rem is not None \
            else f"{unit}: {lim:,}/min"
    return "\n".join([
        fmt('requests', "Requests"),
        fmt('input_tokens', "Input tokens"),
        fmt('output_tokens', "Output tokens"),
    ])
