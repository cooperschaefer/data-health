"""
Data Refresh: refresh other TEG dashboards from this one.

The page (Data Refresh button on the hero) lists every dashboard in DASHBOARDS
below. Tick the ones to refresh, choose per dashboard whether to run its
refresh Lambda first, and press Refresh. What "refresh" means depends on how
each dashboard serves its data (the `mode` field):

  lambda  The page or API serves what a refresh Lambda pre-built (an S3 cache
          file, or the whole page). New data only appears once that Lambda
          runs, so the hub runs it, waits for it to finish, and then clears
          the dashboard's CloudFront cache.
  cache   The API queries Snowflake live on every CloudFront cache miss, so
          clearing CloudFront's cache is the whole refresh. Any refresh Lambda
          the dashboard has writes files nothing reads (running it is
          harmless, just slower).

Clearing the cache = a CloudFront invalidation of "/*" on the dashboard's
distribution, found by its Comment (the same lookup the deploy scripts use),
so a recreated distribution doesn't need an edit here.

How a run works:
  POST /api/refresh-hub/run          the API checks the caller is on
                                     REFRESH_HUB_ADMINS, saves the run to S3
                                     (refresh-hub/state.json) and starts the
                                     runner Lambda asynchronously
  runner (runner_handler)            per dashboard, in parallel: invoke its
                                     refresh Lambda synchronously (if asked),
                                     then invalidate "/*" and wait for the
                                     invalidation to complete; writes progress
                                     to the same state file as it goes
  GET  /api/refresh-hub              the page polls this for the list, the
                                     run's progress, and each dashboard's
                                     last refresh from here

The runner is its own Lambda (15-minute timeout) because several dashboards'
refresh Lambdas take minutes, and the API sits behind CloudFront's 60-second
origin timeout. Only one run at a time.

Local dev (not in Lambda): runs are simulated in a background thread (short
sleeps, no AWS calls), so the page can be tried end to end without touching
any real dashboard.

Keep DASHBOARDS current: add a row when a new dashboard ships, and re-check a
row's mode/notes if its caching changes. The notes were written from each
repo's api/refresh.py, api/main.py and infra/ on 2026-12-02.
"""

from __future__ import annotations

import copy
import json
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Response

# ---------------------------------------------------------------------------
# The dashboards
# ---------------------------------------------------------------------------
# key       stable id (used in the page and the state file)
# name      shown on the page
# comment   the CloudFront distribution's Comment (how the runner finds it)
# url       link on the page
# lambda    refresh Lambda function name, or None
# mode      "lambda" or "cache" (see the module docstring)
# schedule  when the refresh Lambda runs on its own (Central time)
# notes     what a refresh does for this dashboard, in plain words
# also      optional: more CloudFront comments to clear (DASH pages are also
#           served through Netsuite-Navigator's distribution)
# settle    optional: seconds to wait between the Lambda and the cache clear,
#           for APIs that keep their own in-memory copy for a few minutes
#           (otherwise CloudFront would re-cache the old copy straight away)

_NAV = "TEG netsuite-navigator Dashboard"
_DBT6 = "6 times a day, about 1.5 hours after each dbt run"
_NIGHTLY = "Daily at 2 AM"
_UNUSED = ("Its refresh Lambda writes cache files that nothing reads, so running it changes nothing; "
           "clearing the cache is the whole refresh.")
_BROWSER = (" The cache file is sent with max-age=3600, so a browser that loaded it in the last hour "
            "may need a hard reload (Ctrl+Shift+R).")

DASHBOARDS: list[dict] = [
    # ---- Lambda output is what people see: run it, then clear the cache ----
    {"key": "executive-view", "name": "Executive View", "comment": "TEG Executive View Dashboard",
     "url": "https://d1okade1gozqer.cloudfront.net", "lambda": "tf-executive-view-dashboard-refresh", "mode": "lambda",
     "schedule": _DBT6 + ", plus early-morning retries",
     "notes": "The page reads the pre-built yearly files (this year and the two before). Its Lambda rebuilds all three "
              "and can take several minutes."},
    {"key": "executive-summary-daily", "name": "Executive Summary Daily", "comment": "TEG executive-summary-daily Dashboard",
     "url": "https://d37nfhs79hmb96.cloudfront.net", "lambda": "tf-executive-summary-daily-refresh", "mode": "lambda",
     "schedule": _DBT6 + ", plus early-morning retries",
     "notes": "The page reads the pre-built file for the latest report date. Running the Lambda sends no email, but "
              "the next scheduled digest email uses what it writes."},
    {"key": "same-store-sales", "name": "Same Store Sales", "comment": "TEG Same Store Sales Dashboard",
     "url": "https://d6h9lkbfk306e.cloudfront.net", "lambda": "tf-same-store-sales-refresh", "mode": "lambda",
     "schedule": _NIGHTLY,
     "notes": "The default view (no filters) comes from the pre-built file; Apply and share links query live." + _BROWSER},
    {"key": "gm-score", "name": "GM Score", "comment": "TEG GM Score Dashboard",
     "url": "https://d1pcszspmxuc6j.cloudfront.net", "lambda": "tf-gm-score-dashboard-refresh", "mode": "lambda",
     "schedule": _DBT6,
     "notes": "The page reads the pre-built dashboard file. If someone changes GM Score admin settings while it runs, "
              "the Lambda skips its write; run it again."},
    {"key": "customer-analytics", "name": "Customer Analytics", "comment": "TEG Customer Analytics Dashboard",
     "url": "https://d2qrfud6qp36lg.cloudfront.net", "lambda": "tf-customer-analytics-refresh", "mode": "lambda",
     "schedule": "Daily at 2 AM and 2 PM",
     "notes": "Every view for every store comes from pre-built files. The slowest Lambda here (it loops over every "
              "store, up to 15 minutes); if it runs past the hub's wait it still finishes, but the cache isn't cleared. "
              "A store that fails doesn't fail the run." + _BROWSER},
    {"key": "channel-performance", "name": "Channel Performance", "comment": "TEG channel-performance Dashboard",
     "url": "https://drmnuj7ogoee7.cloudfront.net", "lambda": "tf-channel-performance-refresh", "mode": "lambda",
     "schedule": _DBT6,
     "notes": "The first load reads the pre-built default view; filtered views query live and are cached for an hour."},
    {"key": "staffing-cost", "name": "Staffing Cost Management", "comment": "TEG Staffing Cost Management Dashboard",
     "url": "https://d37bj7uxjzd195.cloudfront.net", "lambda": "tf-staffing-cost-management-tool-refresh", "mode": "lambda",
     "schedule": _DBT6,
     "notes": "The first load reads the pre-built default view; filtered views query live and are cached for an hour."},
    {"key": "marketing-scorecard", "name": "Marketing Scorecard", "comment": "TEG marketing-scorecard Dashboard",
     "url": "https://d11egumspmhanj.cloudfront.net", "lambda": "tf-marketing-scorecard-refresh", "mode": "lambda",
     "schedule": _NIGHTLY,
     "notes": "The first load reads the pre-built scorecard; filtering queries live." + _BROWSER},
    {"key": "merch-tracker", "name": "Merch Tracker", "comment": "TEG merch-tracker Dashboard",
     "url": "https://droid13gro8wm.cloudfront.net", "lambda": "tf-merch-tracker-refresh", "mode": "lambda",
     "schedule": _NIGHTLY,
     "notes": "The default table and chart come from the pre-built file; Apply queries live." + _BROWSER},
    {"key": "daily-tableau-link", "name": "Daily Tableau Link", "comment": "TEG daily-tableau-link Dashboard",
     "url": "https://d3rofnldntd5gy.cloudfront.net", "lambda": "tf-daily-tableau-link-refresh", "mode": "lambda",
     "schedule": _NIGHTLY,
     "notes": "This month's snapshot comes from the pre-built file; other months query live."},
    {"key": "gbgs-launch-tracker", "name": "GBGS Launch Tracker & Revenue", "comment": "GBGS Launch Tracker & Revenue Dashboard",
     "url": "https://d1oktlar8h34ob.cloudfront.net", "lambda": "tf-gbgs-launch-tracker-cache-refresh", "mode": "lambda",
     "schedule": _DBT6 + ", plus early-morning retries", "settle": 300,
     "notes": "The API serves the pre-built file and keeps it in memory for 5 minutes, so the hub waits 5 minutes "
              "after the Lambda before clearing the cache. The daily escape mailer is a separate Lambda and isn't run."},
    {"key": "chippy", "name": "Chippy", "comment": "TEG chippy-dashboard Dashboard",
     "url": "https://drtbve7s9vhgn.cloudfront.net", "lambda": "tf-chippy-dashboard-refresh", "mode": "lambda",
     "schedule": "Daily at midnight and 5:35 AM", "settle": 300,
     "notes": "The API serves the pre-built files and keeps them in memory for 5 minutes, so the hub waits 5 minutes "
              "after the Lambda before clearing the cache."},
    {"key": "data-health", "name": "Data Health (this dashboard)", "comment": "TEG data-health Dashboard",
     "url": "https://dtla3d9w4mxi5.cloudfront.net", "lambda": "tf-data-health-refresh", "mode": "lambda",
     "schedule": _DBT6, "settle": 300,
     "notes": "The API serves the pre-built checks and keeps them in memory for 5 minutes, so the hub waits 5 minutes "
              "after the Lambda before clearing the cache."},
    {"key": "netsuite-navigator", "name": "NetSuite Navigator (D.A.S.H.)", "comment": _NAV,
     "url": "https://ddikj1miuabpb.cloudfront.net", "lambda": "tf-netsuite-navigator-refresh", "mode": "lambda",
     "schedule": "Every 2 hours",
     "notes": "P&L, balance sheet, assets and metrics come from pre-built files. Prior years are rebuilt only when "
              "they're over a day old."},
    {"key": "monthly-reporting-package", "name": "Monthly Reporting Package", "comment": "TEG monthly-reporting-package Dashboard",
     "url": "https://dnndo9q2mu2m4.cloudfront.net", "lambda": "tf-monthly-reporting-package-refresh", "mode": "lambda",
     "schedule": "Every 2 hours", "also": [_NAV],
     "notes": "Rebuilds the last 3 released months, plus older months that are missing or over a week old. Also "
              "clears D.A.S.H. (Navigator), which serves this page under /package/."},
    {"key": "hq-monthly-report", "name": "HQ Monthly Report", "comment": "TEG hq-monthly-report Dashboard",
     "url": "https://d3dwujzt5qccvk.cloudfront.net", "lambda": "tf-hq-monthly-report-refresh", "mode": "lambda",
     "schedule": "Every 2 hours", "also": [_NAV],
     "notes": "The Lambda rebuilds the page itself, its Excel workbooks and the callout suggestions (people's accepted "
              "or edited callouts are kept), the same as the page's own Refresh button. Can take several minutes. Also "
              "clears D.A.S.H. (Navigator), which serves this page under /hq/."},
    {"key": "ops-performance-summary", "name": "Ops Performance Summary", "comment": "TEG ops-performance-summary Dashboard",
     "url": "https://dg2vb235vqrk7.cloudfront.net", "lambda": "tf-ops-performance-summary-refresh", "mode": "lambda",
     "schedule": "Every 2 hours", "also": [_NAV],
     "notes": "The Lambda rebuilds the page itself, then starts several more background runs of itself (recon Excel and "
              "ledger pre-builds, about 8 minutes of Snowflake work each). The hub only waits for the page. Also clears "
              "D.A.S.H. (Navigator), which serves this page under /ops/."},

    # ---- Live API: clearing the cache is the whole refresh ----
    {"key": "ops-snapshot", "name": "OPS Snapshot", "comment": "TEG OPS Snapshot Dashboard",
     "url": "https://d1be58dh2chygi.cloudfront.net", "lambda": "tf-ops-snapshot-dashboard-refresh", "mode": "cache",
     "schedule": _NIGHTLY,
     "notes": "Every tab queries Snowflake live; CloudFront keeps answers for an hour. " + _UNUSED},
    {"key": "replays-tracker", "name": "Replays Tracker", "comment": "TEG replays-tracker Dashboard",
     "url": "https://drg081d16xc5p.cloudfront.net", "lambda": "tf-replays-tracker-refresh", "mode": "cache",
     "schedule": _NIGHTLY,
     "notes": "Queries Snowflake live; CloudFront keeps answers for an hour. " + _UNUSED},
    {"key": "revenue-breakdown", "name": "Revenue Breakdown & Prebooking", "comment": "TEG revenue-breakdown-and-prebooking Dashboard",
     "url": "https://d2urdwgpbdo1yb.cloudfront.net", "lambda": "tf-revenue-breakdown-and-prebooking-refresh", "mode": "cache",
     "schedule": _NIGHTLY,
     "notes": "Queries Snowflake live; CloudFront keeps answers for an hour. " + _UNUSED},
    {"key": "game-health-report", "name": "Game Health Report", "comment": "TEG game-health-report Dashboard",
     "url": "https://d3rsn4eq1oj021.cloudfront.net", "lambda": "tf-game-health-report-refresh", "mode": "cache",
     "schedule": _NIGHTLY,
     "notes": "Queries Snowflake live; CloudFront keeps answers for an hour. " + _UNUSED},
    {"key": "auto-payroll-recon", "name": "Auto Payroll Recon", "comment": "TEG auto-payroll-recon Dashboard",
     "url": "https://d3vvzwfcc9q0ef.cloudfront.net", "lambda": "tf-auto-payroll-recon-refresh", "mode": "cache",
     "schedule": _NIGHTLY,
     "notes": "Data is always live and never cached, so a refresh only reloads the page itself. Its Lambda only "
              "writes a health-check file."},
    {"key": "google-reviews", "name": "Google Reviews", "comment": "TEG Google Reviews Dashboard",
     "url": "https://d1xzvk5ufezgw2.cloudfront.net", "lambda": None, "mode": "cache", "schedule": None,
     "notes": "No refresh Lambda. Queries Snowflake live; CloudFront keeps answers for 5 minutes."},
    {"key": "nps-tracker", "name": "NPS Tracker", "comment": "TEG NPS Tracker",
     "url": "https://d33f7vm2leo3il.cloudfront.net", "lambda": None, "mode": "cache", "schedule": None,
     "notes": "No refresh Lambda. Queries Snowflake live, but the API also keeps results in memory for 5 minutes, "
              "so a result from just before the refresh can show for up to 5 more minutes."},
    {"key": "local-booking-statistics", "name": "Local Booking Statistics", "comment": "TEG Local Booking Statistics Dashboard",
     "url": "https://dwtjgvtnxj515.cloudfront.net", "lambda": None, "mode": "cache", "schedule": None,
     "notes": "No refresh Lambda (its schedule only warms the API). Data is never cached, so a refresh only reloads "
              "the page itself."},
    {"key": "coupon-code-snapshot", "name": "Coupon Code Snapshot", "comment": "TEG Coupon Code Snapshot Dashboard",
     "url": "https://d22sqtqybzym1p.cloudfront.net", "lambda": None, "mode": "cache", "schedule": None,
     "notes": "No refresh Lambda. Data is never cached, so a refresh only reloads the page itself."},
]

# ---------------------------------------------------------------------------

BUCKET = os.environ.get("SITE_BUCKET", "teg-data-health")
STATE_KEY = "refresh-hub/state.json"
RUNNER_FUNCTION = os.environ.get("REFRESH_HUB_RUNNER", "tf-data-health-refresh-hub")
REGION = os.environ.get("AWS_REGION_NAME", "us-east-2")
ON_AWS = bool(os.environ.get("AWS_LAMBDA_FUNCTION_NAME"))

# Who can start a run. Everyone signed in can see the page and the notes.
ADMINS = {e.strip().lower() for e in os.environ.get("REFRESH_HUB_ADMINS", "").split(",") if e.strip()}

# A run still marked running after this long means the runner died (its own
# timeout is 15 minutes); the page shows it as stopped and allows a new run.
STALE_AFTER = timedelta(minutes=16)
INVALIDATION_WAIT = 300       # seconds to wait for CloudFront to finish
ACTIVE = ("queued", "lambda", "settling", "invalidating")   # an item's in-progress statuses
MAX_PARALLEL = 10

_lock = threading.RLock()     # guards state inside one process (start() holds it around _load_state)
_local_state: dict = {}       # local dev's stand-in for the S3 state file


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _by_key() -> dict[str, dict]:
    return {d["key"]: d for d in DASHBOARDS}


# ---------------------------------------------------------------------------
# State: refresh-hub/state.json in this dashboard's bucket
#   {"run":  {"id", "by", "started_at", "finished_at", "status", "simulated",
#             "items": [{"key", "name", "run_lambda", "status", "message",
#                        "lambda_seconds", "started_at", "finished_at"}]},
#    "last": {key: {"at", "by", "ok", "ran_lambda", "message"}}}
# ---------------------------------------------------------------------------

def _s3():
    import boto3
    return boto3.client("s3", region_name=REGION)


def _load_state() -> dict:
    if not ON_AWS:
        with _lock:
            return copy.deepcopy(_local_state)
    from botocore.exceptions import ClientError
    try:
        body = _s3().get_object(Bucket=BUCKET, Key=STATE_KEY)["Body"].read()
        return json.loads(body)
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") == "NoSuchKey":
            return {}
        print(f"{STATE_KEY} read failed: {e}")
        raise HTTPException(503, "Couldn't read the refresh history")


def _save_state(state: dict) -> None:
    if not ON_AWS:
        with _lock:
            _local_state.clear()
            _local_state.update(copy.deepcopy(state))
        return
    _s3().put_object(Bucket=BUCKET, Key=STATE_KEY, Body=json.dumps(state, indent=1),
                     ContentType="application/json", CacheControl="no-store")


def _is_running(run: Optional[dict]) -> bool:
    if not run or run.get("status") != "running":
        return False
    started = datetime.fromisoformat(run["started_at"])
    return datetime.now(timezone.utc) - started < STALE_AFTER


def _public_run(run: Optional[dict]) -> Optional[dict]:
    """The run as the page sees it: a run whose runner died shows as stopped."""
    if not run:
        return None
    if run.get("status") == "running" and not _is_running(run):
        run = {**run, "status": "stopped",
               "items": [{**i, "status": "stopped", "message": i.get("message") or "The runner stopped before this finished"}
                         if i["status"] in ACTIVE else i for i in run["items"]]}
    return run


# ---------------------------------------------------------------------------
# The runner
# ---------------------------------------------------------------------------

class _Run:
    """One run's state, saved to S3 after every step so the page can follow it."""

    def __init__(self, state: dict):
        self.state = state
        self.run = state["run"]
        self._lock = threading.Lock()

    def item(self, key: str) -> dict:
        return next(i for i in self.run["items"] if i["key"] == key)

    def update(self, key: str, **fields) -> None:
        with self._lock:
            self.item(key).update(fields)
            _save_state(self.state)

    def finish(self) -> None:
        with self._lock:
            items = self.run["items"]
            ok = [i for i in items if i["status"] == "done"]
            self.run["status"] = "done" if len(ok) == len(items) else ("failed" if not ok else "partial")
            self.run["finished_at"] = _now()
            last = self.state.setdefault("last", {})
            for i in items:
                last[i["key"]] = {"at": i.get("finished_at") or _now(), "by": self.run["by"],
                                  "ok": i["status"] == "done", "ran_lambda": i["run_lambda"],
                                  "message": i.get("message") or ""}
            _save_state(self.state)


def _distribution_ids() -> dict[str, str]:
    """CloudFront Comment → distribution id."""
    import boto3
    cf = boto3.client("cloudfront")
    out: dict[str, str] = {}
    for page in cf.get_paginator("list_distributions").paginate():
        for d in (page.get("DistributionList") or {}).get("Items") or []:
            out.setdefault(d.get("Comment") or "", d["Id"])
    return out


def _invoke_refresh(function_name: str, seconds_left: float) -> tuple[bool, str]:
    """Run a dashboard's refresh Lambda and wait for it. (ok, message)."""
    import boto3
    from botocore.config import Config
    from botocore.exceptions import ClientError, ReadTimeoutError
    # Stop waiting a minute before this runner's own timeout, so there's time
    # to record the outcome. One attempt: a retry would run the refresh twice.
    client = boto3.client("lambda", region_name=REGION, config=Config(
        read_timeout=max(30, int(seconds_left - 60)), connect_timeout=10,
        retries={"total_max_attempts": 1}))
    try:
        resp = client.invoke(FunctionName=function_name, InvocationType="RequestResponse", Payload=b"{}")
    except ReadTimeoutError:
        return False, "Its refresh Lambda was still running when the hub stopped waiting; it may still finish on its own"
    except ClientError as e:
        return False, "Couldn't start its refresh Lambda: " + e.response.get("Error", {}).get("Code", str(e))
    if resp.get("FunctionError"):
        try:
            err = json.loads(resp["Payload"].read() or b"{}")
            msg = err.get("errorMessage") or err.get("errorType") or "unknown error"
        except ValueError:
            msg = "unknown error"
        return False, f"Its refresh Lambda failed: {str(msg)[:300]}"
    return True, ""


def _invalidate(distribution_id: str, deadline: float) -> tuple[bool, str]:
    """Invalidate /* and wait until CloudFront says Completed. (ok, message)."""
    import boto3
    from botocore.exceptions import ClientError
    cf = boto3.client("cloudfront")
    try:
        inv = cf.create_invalidation(DistributionId=distribution_id, InvalidationBatch={
            "Paths": {"Quantity": 1, "Items": ["/*"]},
            "CallerReference": f"data-health-refresh-hub-{uuid.uuid4()}"})["Invalidation"]
    except ClientError as e:
        return False, "Couldn't clear its cache: " + e.response.get("Error", {}).get("Code", str(e))
    stop = min(deadline, time.time() + INVALIDATION_WAIT)
    while inv["Status"] != "Completed" and time.time() < stop:
        time.sleep(5)
        try:
            inv = cf.get_invalidation(DistributionId=distribution_id, Id=inv["Id"])["Invalidation"]
        except ClientError as e:
            print(f"get_invalidation {inv['Id']} failed: {e}")
    if inv["Status"] != "Completed":
        return True, "Cache clear started; CloudFront was still finishing it (usually done within a few minutes)"
    return True, ""


def _execute(r: _Run, seconds_left: Callable[[], float], simulated: bool) -> None:
    dashboards = _by_key()
    dist_ids: dict[str, str] = {}
    if not simulated:
        try:
            dist_ids = _distribution_ids()
        except Exception as e:  # noqa: BLE001 — record it on every item instead of dying silently
            for i in r.run["items"]:
                r.update(i["key"], status="failed", finished_at=_now(),
                         message=f"Couldn't list CloudFront distributions: {e}")
            r.finish()
            return

    def one(item: dict) -> None:
        d = dashboards[item["key"]]
        r.update(item["key"], started_at=_now())
        if item["run_lambda"]:
            r.update(item["key"], status="lambda")
            t0 = time.time()
            if simulated:
                time.sleep(3 + (hash(item["key"]) % 5))
                ok, msg = True, ""
            else:
                ok, msg = _invoke_refresh(d["lambda"], seconds_left())
            r.update(item["key"], lambda_seconds=round(time.time() - t0))
            if not ok:
                r.update(item["key"], status="failed", finished_at=_now(), message=msg + "; cache not cleared")
                return
            settle = d.get("settle") or 0
            if settle:
                r.update(item["key"], status="settling")
                time.sleep(min(settle, 5) if simulated else min(settle, max(0, seconds_left() - 120)))
        r.update(item["key"], status="invalidating")
        if simulated:
            time.sleep(2)
            ok, msg = True, "Simulated (local dev): nothing was run or cleared"
        else:
            comments = [d["comment"]] + list(d.get("also") or [])
            missing = [c for c in comments if c not in dist_ids]
            if missing:
                r.update(item["key"], status="failed", finished_at=_now(),
                         message="No CloudFront distribution has the comment " + ", ".join(f'"{c}"' for c in missing))
                return
            ok, notes = True, []
            for c in comments:
                one_ok, one_msg = _invalidate(dist_ids[c], time.time() + seconds_left() - 30)
                ok = ok and one_ok
                if one_msg:
                    notes.append(one_msg)
            msg = "; ".join(notes)
        r.update(item["key"], status="done" if ok else "failed", finished_at=_now(), message=msg)

    with ThreadPoolExecutor(max_workers=MAX_PARALLEL) as pool:
        for f in [pool.submit(one, i) for i in r.run["items"]]:
            try:
                f.result()
            except Exception as e:  # noqa: BLE001
                print(f"refresh item crashed: {e}")
    # Anything a crash left mid-way is a failure, not "running" forever.
    for i in r.run["items"]:
        if i["status"] in ACTIVE:
            r.update(i["key"], status="failed", finished_at=_now(), message=i.get("message") or "Stopped unexpectedly")
    r.finish()


def runner_handler(event, context):
    """The runner Lambda (infra/refresh_hub.tf). Started async by the API."""
    run_id = (event or {}).get("run_id")
    state = _load_state()
    run = state.get("run") or {}
    if not run_id or run.get("id") != run_id or run.get("status") != "running":
        print(f"Run {run_id} is not the current running run; nothing to do")
        return {"skipped": True}
    print(f"Refresh hub run {run_id} by {run['by']}: " +
          ", ".join(f"{i['key']}{' (+lambda)' if i['run_lambda'] else ''}" for i in run["items"]))
    _execute(_Run(state), lambda: context.get_remaining_time_in_millis() / 1000, simulated=False)
    print(f"Run {run_id} finished: {state['run']['status']}")
    return {"run_id": run_id, "status": state["run"]["status"]}


# ---------------------------------------------------------------------------
# Routes (mounted by api/main.py, which passes in its auth dependency)
# ---------------------------------------------------------------------------

def _can_run(user: dict) -> bool:
    email = str(user.get("email") or "").lower()
    return email == "local-dev" or email in ADMINS


def build_router(require_user: Callable) -> APIRouter:
    router = APIRouter()

    @router.get("/api/refresh-hub")
    def hub(response: Response, user: dict = Depends(require_user)) -> dict:
        response.headers["Cache-Control"] = "no-store"
        state = _load_state()
        last = state.get("last") or {}
        return {
            "email": user.get("email"),
            "can_run": _can_run(user),
            "simulated": not ON_AWS,
            "dashboards": [{**d, "last": last.get(d["key"])} for d in DASHBOARDS],
            "run": _public_run(state.get("run")),
        }

    @router.post("/api/refresh-hub/run")
    def start(response: Response, payload: dict = Body(...), user: dict = Depends(require_user)) -> dict:
        response.headers["Cache-Control"] = "no-store"
        if not _can_run(user):
            raise HTTPException(403, "Only refresh admins can start a refresh")
        dashboards = _by_key()
        items, seen = [], set()
        for it in (payload or {}).get("items") or []:
            key = str((it or {}).get("key") or "")
            if key not in dashboards:
                raise HTTPException(422, f"Unknown dashboard: {key}")
            if key in seen:
                continue
            seen.add(key)
            d = dashboards[key]
            items.append({"key": key, "name": d["name"],
                          "run_lambda": bool(it.get("run_lambda")) and bool(d["lambda"]),
                          "status": "queued", "message": "", "lambda_seconds": None,
                          "started_at": None, "finished_at": None})
        if not items:
            raise HTTPException(422, "Pick at least one dashboard")

        with _lock:  # one process can't double-start; S3 has no compare-and-swap
            state = _load_state()
            if _is_running(state.get("run")):
                raise HTTPException(409, "A refresh is already running. Wait for it to finish.")
            run = {"id": uuid.uuid4().hex[:12], "by": user.get("email"), "started_at": _now(),
                   "finished_at": None, "status": "running", "simulated": not ON_AWS, "items": items}
            state["run"] = run
            state.setdefault("last", {})
            if ON_AWS:
                _save_state(state)
            else:
                _local_state.clear()
                _local_state.update(copy.deepcopy(state))

        if ON_AWS:
            import boto3
            from botocore.exceptions import ClientError
            try:
                boto3.client("lambda", region_name=REGION).invoke(
                    FunctionName=RUNNER_FUNCTION, InvocationType="Event",
                    Payload=json.dumps({"run_id": run["id"]}).encode())
            except ClientError as e:
                run["status"] = "failed"
                run["finished_at"] = _now()
                for i in run["items"]:
                    i.update(status="failed", message="The refresh runner couldn't be started")
                _save_state(state)
                raise HTTPException(502, "Couldn't start the refresh runner: "
                                    + e.response.get("Error", {}).get("Code", str(e)))
        else:
            local = _load_state()
            started = time.time()
            threading.Thread(target=_execute, args=(_Run(local), lambda: 900 - (time.time() - started), True),
                             daemon=True).start()
        return {"run": run}

    return router
