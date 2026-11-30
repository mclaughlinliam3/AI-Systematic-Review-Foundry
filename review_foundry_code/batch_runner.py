"""
Runs a batch of independent LLM jobs, sequentially (default) or in
parallel (optional, Claude only, set in Prompt Manager → Batch
Parallelism).

A batch function describes each item as a Job:

    work()          the API call(s) for one item. In parallel mode this
                    runs on a worker thread, so it must not touch Qt
                    widgets or write to the session -- it only builds
                    nothing, calls api.query() and returns the raw reply.
    apply(raw)      runs on the GUI thread: parse and store the result,
                    update labels. An exception here counts as an error.
    on_error(e, raw) runs on the GUI thread when work() or apply()
                    raised. raw is the reply if work() succeeded.

Sequential mode runs work() then apply() for each job in order on the
GUI thread -- the same order and timing as the original loops.

Parallel mode:
  * reads the account's rate limits first (one tiny probe call, unless
    fresh rate-limit headers are already known);
  * starts with at most 2 calls in flight and adds one after every few
    successful calls, up to a ceiling derived from the requests-per-
    minute limit and the user's maximum (Anthropic advises ramping up
    gradually to avoid "acceleration" limits);
  * every worker call waits on the shared RateLimitState gate, so calls
    are only sent when the estimated remaining capacity covers them;
  * on any 429/529 the ceiling on concurrent calls is halved, and all
    workers pause for the server's retry-after;
  * applies results in the ORIGINAL job order, so anything that depends
    on order (e.g. the last verdict for a source cited several times)
    ends up exactly as a sequential run would leave it;
  * on Cancel, stops sending new calls, lets calls already sent finish
    (they are already being paid for) and applies their results;
  * drops back to one-at-a-time whenever parallel mode is not clearly
    working: no rate-limit headers from the server, repeated non-rate-
    limit failures, or an internal error (see _run_parallel).
"""
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from dataclasses import dataclass
from typing import Any, Callable, List, Optional

from batch_progress import BatchProgress
from rate_limits import BatchCancelled, suggest_workers

# Add one concurrent call after this many consecutive successes.
RAMP_EVERY = 4
# Re-probe the limits if the last headers are older than this (seconds).
PROBE_MAX_AGE = 120
# Several 429s within this many seconds count as one slowdown, so one
# burst (e.g. all workers throttled at once) halves concurrency once.
SLOWDOWN_DEBOUNCE = 2.0
# Drop back to one-at-a-time after this many failed parallel requests
# (failures other than rate limits, which are handled by slowing down).
FALLBACK_AFTER_ERRORS = 2


@dataclass
class Job:
    desc: str
    work: Callable[[], Any]
    apply: Callable[[Any], None]
    on_error: Optional[Callable[[Exception, Any], None]] = None


def parallel_available(config) -> bool:
    return bool(getattr(config, 'parallel_enabled', False)) and \
        getattr(config, 'active_api', '') == 'claude'


def run_jobs(parent, title: str, jobs: List[Job], api, config,
             progress: Optional[BatchProgress] = None) -> BatchProgress:
    """Run the jobs and return the (finished) BatchProgress, whose
    summary(), token_line() and was_cancelled() the caller can use."""
    if progress is None:
        progress = BatchProgress(parent, title, len(jobs), api=api)
    try:
        if parallel_available(config) and len(jobs) > 1:
            _run_parallel(jobs, api, config, progress)
        else:
            _run_sequential(jobs, progress)
    finally:
        progress.finish()
    return progress


# ── sequential (default) ─────────────────────────────────────────────

def _apply(job: Job, raw, progress: BatchProgress):
    try:
        job.apply(raw)
    except Exception as e:
        progress.note_error()
        if job.on_error:
            job.on_error(e, raw)


def _run_sequential(jobs: List[Job], progress: BatchProgress):
    for i, job in enumerate(jobs):
        if progress.was_cancelled():
            break
        progress.step(i, job.desc)
        try:
            raw = job.work()
        except Exception as e:
            progress.note_error()
            if job.on_error:
                job.on_error(e, None)
            continue
        _apply(job, raw, progress)


# ── parallel (optional) ──────────────────────────────────────────────

def _run_parallel(jobs: List[Job], api, config, progress: BatchProgress):
    """Parallel phase, then a one-at-a-time tail.

    Parallel mode only stays on while it is demonstrably working. It
    drops back to the default one-at-a-time mode when:
      * the limits check fails, is rate limited, or the server does not
        report rate limits at all (before anything is sent);
      * FALLBACK_AFTER_ERRORS parallel calls fail with errors other than
        rate limits (handled separately), which is how an endpoint that
        cannot take simultaneous requests would show up;
      * anything unexpected goes wrong in the parallel machinery.
    On a fallback no new parallel calls are sent, calls already in
    flight finish, and everything not yet applied -- including items
    whose parallel call failed -- is finished one at a time on the GUI
    thread, in the original order, exactly as default mode would.
    """
    state = api.rate_state

    def sequential(reason):
        progress.notes.append(f"{reason} Ran one at a time instead.")
        progress.set_extra("")
        _run_sequential(jobs, progress)

    progress.set_extra("Checking your API rate limits…")
    progress.step(0, "")

    if not state.has_data(max_age=PROBE_MAX_AGE):
        try:
            snap = api.probe_rate_limits()
        except Exception as e:
            sequential(f"Could not read rate limits ({str(e)[:120]}).")
            return
        if snap.get('throttled'):
            sequential("The API was already rate limiting when the batch "
                       "started.")
            return
        if not state.has_data():
            sequential("The API did not report its rate limits, so "
                       "parallel requests could not be paced safely.")
            return
    else:
        snap = state.snapshot()

    user_max = config.parallel_max_workers
    ceiling = max(1, suggest_workers(snap, user_max))
    cap = min(2, ceiling)
    peak = cap
    cancel_event = threading.Event()

    def init_worker():
        api.set_thread_gating(True, cancel_event)
        progress.allow_thread(threading.get_ident())

    def run_one(job: Job):
        if cancel_event.is_set():
            return ('cancelled',)
        try:
            return ('ok', job.work())
        except BatchCancelled:
            return ('cancelled',)
        except Exception as e:
            return ('err', e)

    n = len(jobs)
    results = {}
    in_flight = {}
    next_submit = next_apply = completed = 0
    ok_streak = 0
    throttles_seen = state.throttle_count
    slowdowns = 0
    last_slowdown = 0.0
    cancelled = False
    fallback_reason = None
    parallel_errors = 0
    last_desc = ""

    executor = ThreadPoolExecutor(max_workers=ceiling,
                                  initializer=init_worker,
                                  thread_name_prefix='rf-batch')
    try:
        while True:
            if not cancelled and progress.was_cancelled():
                cancelled = True
                cancel_event.set()

            while (not cancelled and fallback_reason is None
                   and next_submit < n and len(in_flight) < cap):
                fut = executor.submit(run_one, jobs[next_submit])
                in_flight[fut] = next_submit
                next_submit += 1

            if not in_flight:
                break

            done, _ = wait(list(in_flight), timeout=0.1,
                           return_when=FIRST_COMPLETED)
            for fut in done:
                idx = in_flight.pop(fut)
                try:
                    results[idx] = fut.result()
                except Exception as e:      # defensive; run_one catches
                    results[idx] = ('err', e)
                completed += 1
                if results[idx][0] == 'ok':
                    ok_streak += 1
                else:
                    ok_streak = 0
                if results[idx][0] == 'err':
                    parallel_errors += 1
                    if (fallback_reason is None
                            and parallel_errors >= FALLBACK_AFTER_ERRORS):
                        fallback_reason = (
                            f"{parallel_errors} parallel requests failed "
                            f"(last: {str(results[idx][1])[:120]}).")

            # Adapt concurrency: halve on throttling, ramp up slowly.
            tc = state.throttle_count
            if tc > throttles_seen:
                throttles_seen = tc
                ok_streak = 0
                if time.time() - last_slowdown > SLOWDOWN_DEBOUNCE:
                    cap = max(1, cap // 2)
                    slowdowns += 1
                    last_slowdown = time.time()
            elif ok_streak >= RAMP_EVERY and cap < ceiling:
                cap += 1
                peak = max(peak, cap)
                ok_streak = 0

            # Apply successful results in the original order. A failed
            # item holds its place; it is retried one at a time below.
            while next_apply in results and results[next_apply][0] == 'ok':
                r = results.pop(next_apply)
                job = jobs[next_apply]
                next_apply += 1
                last_desc = job.desc
                _apply(job, r[1], progress)

            status = (f"Parallel: {len(in_flight)} in flight, "
                      f"up to {cap} at once (max {ceiling})")
            snap_now = state.snapshot()
            if snap_now['waiting']:
                status += f"\nPausing for {snap_now['wait_reason']}"
            if slowdowns:
                status += (f"\nServer rate-limited {slowdowns}× — "
                           f"slowed down automatically")
            if fallback_reason:
                status += ("\nParallel requests are failing — switching to "
                           "one at a time")
            if cancelled:
                status += (f"\nCancelling — waiting for {len(in_flight)} "
                           f"call(s) already sent")
            progress.set_extra(status)
            progress.step(completed, last_desc)
    except Exception as e:
        # Never let a fault in the parallel machinery lose the batch.
        fallback_reason = fallback_reason or (
            f"Parallel mode hit an internal error ({str(e)[:120]}).")
    finally:
        cancel_event.set()
        executor.shutdown(wait=True)

    # ── One-at-a-time tail: finish everything not yet applied, in order.
    # Results that already succeeded in parallel are applied as they are;
    # items whose parallel call failed (or never ran) are run now on the
    # GUI thread, ungated, exactly like default mode.
    retried = 0
    tail_needed = any(results.get(i, ('none',))[0] != 'ok'
                      for i in range(next_apply, next_submit))
    if fallback_reason or tail_needed:
        progress.set_extra("Finishing one at a time…")
    shown = completed
    for idx in range(next_apply, n):
        job = jobs[idx]
        r = results.pop(idx, None)
        if r is not None and r[0] == 'ok':
            _apply(job, r[1], progress)
            continue
        if progress.was_cancelled():
            continue        # keep applying calls that already succeeded
        if r is None and fallback_reason is None:
            continue        # defensive: never submitted without a fallback
        shown += 1
        progress.step(min(shown, n), job.desc)
        if r is not None:
            retried += 1
        try:
            raw = job.work()
        except Exception as e:
            progress.note_error()
            if job.on_error:
                job.on_error(e, None)
            continue
        _apply(job, raw, progress)

    progress.set_extra("")
    note = (f"Ran in parallel: up to {peak} call(s) at once (ceiling "
            f"{ceiling} from your settings and rate limits)"
            + (f"; slowed down {slowdowns}× after rate-limit responses"
               if slowdowns else "") + ".")
    if fallback_reason:
        note += (f" Switched to one at a time: {fallback_reason} The "
                 f"remaining items ran one at a time.")
    if retried:
        note += (f" {retried} item(s) that failed in parallel were "
                 f"retried one at a time.")
    progress.notes.append(note)
