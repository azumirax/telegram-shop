"""One fixed UTC window, resumable without replaying a missed or claimed request."""

import fcntl
import json
import os
import signal
import sqlite3
import time
from decimal import Decimal
from pathlib import Path
from statistics import quantiles

from app.nobitex import fetch

COUNT, STEP = 288, 300


def timeout(*_):
    raise TimeoutError


def sample(prior):
    result = {}
    started = time.monotonic()
    signal.setitimer(signal.ITIMER_REAL, 3)
    try:
        book = fetch()
        ask, bid = book.asks[0][0], book.bids[0][0]
        result.update(
            last_update_ms=book.timestamp_ms,
            received_ms=book.received_ms,
            age_ms=book.received_ms - book.timestamp_ms,
            ask=ask,
            bid=bid,
            spread=ask - bid,
            depth_usdt=str(sum(v for _, v in book.asks)),
            levels=len(book.asks),
        )
        costs = {}
        for target in (10, 100, 1000, 10000):
            try:
                costs[target] = str(book.cost(Decimal(target)))
            except ValueError:
                costs[target] = None
        result["gross_toman"] = costs
        book.check(time.time_ns() // 1000000, previous=prior)
        if not costs[1000]:
            raise ValueError("insufficient_depth")
        result["status"] = "ok"
    except (ValueError, OSError, TimeoutError) as exc:
        result["status"] = (
            str(exc)[:32] if type(exc) is ValueError else type(exc).__name__
        )
    except Exception as exc:  # noqa: BLE001 - record failed slot, never log raw response
        result["status"] = type(exc).__name__
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
    result["latency_ms"] = round((time.monotonic() - started) * 1000)
    return result


def report(db, start):
    rows = [
        {"slot": i, "scheduled_utc": start + i * STEP, **json.loads(data)}
        for i, data in db.execute("select slot,data from samples order by slot")
    ]
    good = [r for r in rows if r["status"] == "ok"]
    latency = [r["latency_ms"] for r in rows if "latency_ms" in r]
    errors = {}
    for row in rows:
        if row["status"] != "ok":
            errors[row["status"]] = errors.get(row["status"], 0) + 1
    summary = {
        "start_utc": start,
        "end_utc": start + COUNT * STEP,
        "expected": COUNT,
        "recorded": len(rows),
        "valid": len(good),
        "errors": errors,
        "p95_ms": quantiles(latency, n=100, method="inclusive")[94]
        if len(latency) > 1
        else None,
        "finished": len(rows) == COUNT and time.time() >= start + COUNT * STEP,
    }
    for name, data in (("summary", summary), ("report", rows)):
        tmp = Path(name + ".tmp")
        tmp.write_text(json.dumps(data, indent=2))
        tmp.replace(name + ".json")
    return (good[-1]["last_update_ms"], good[-1]["ask"]) if good else None


def main():
    os.umask(0o077)
    signal.signal(signal.SIGALRM, timeout)
    with open("monitor.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        db = sqlite3.connect("samples.sqlite", isolation_level=None)
        db.execute(
            "create table if not exists run(id integer primary key,start integer)"
        )
        db.execute(
            "create table if not exists samples(slot integer primary key,data text)"
        )
        db.execute("insert or ignore into run values(1,?)", (int(time.time()),))
        start = db.execute("select start from run").fetchone()[0]
        prior = report(db, start)
        for slot in range(COUNT):
            target = start + slot * STEP
            if db.execute("select 1 from samples where slot=?", (slot,)).fetchone():
                continue
            while time.time() < target:
                time.sleep(min(30, target - time.time()))
            db.execute(
                "insert into samples values(?,?)",
                (slot, json.dumps({"status": "interrupted"})),
            )
            row = sample(prior) if time.time() < target + 30 else {"status": "missed"}
            db.execute(
                "update samples set data=? where slot=?", (json.dumps(row), slot)
            )
            prior = report(db, start)
        while time.time() < start + COUNT * STEP:
            time.sleep(min(30, max(0, start + COUNT * STEP - time.time())))
        report(db, start)


if __name__ == "__main__":
    main()
