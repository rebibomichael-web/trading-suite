"""Bounded parallel model calls for the v2 digest."""
import threading
import time

WORKERS = 4              # model calls at once


def run_parallel(jobs, seconds, workers=WORKERS):
    """{name: fn} -> {name: result or the Exception}. Daemon threads on purpose: a
    hung model call must not hold up the digest, nor the process at exit."""
    out, slots = {}, threading.Semaphore(workers)

    def go(name, fn):
        with slots:
            try:
                out[name] = fn()
            except Exception as e:
                out[name] = e

    threads = [threading.Thread(target=go, args=j, daemon=True) for j in jobs.items()]
    end = time.monotonic() + seconds
    for t in threads:
        t.start()
    for t in threads:
        t.join(max(0, end - time.monotonic()))
    return {name: out.get(name, TimeoutError(f"no answer in {seconds:g}s")) for name in jobs}
