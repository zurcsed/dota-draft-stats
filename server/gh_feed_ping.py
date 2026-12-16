"""Dispatch the public feed workflow from the collector's six-hour timer."""
from contextlib import closing
from datetime import datetime, timezone
import http.client
import json
import os
import sys
import time

REPO = "/repos/zurcsed/dota-draft-stats"
WORKFLOW = "feed.yml"
DISPATCH = f"{REPO}/actions/workflows/{WORKFLOW}/dispatches"
RUNS = f"{REPO}/actions/workflows/{WORKFLOW}/runs?per_page=5"
SKIP_WINDOW = 4 * 3600
MAX_CLOCK_SKEW = 300
ACTIVE_STATUSES = frozenset({"queued", "in_progress", "waiting", "pending", "requested"})
POST_DEPLOY_FLAG_STEP = "Flag stale Valve or feed data after publishing"


def _headers(token):
    return {
        "User-Agent": "dota-draft-helper",
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2026-03-10",
    }


def _parse_iso(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _api_json(connection, path, headers):
    connection.request("GET", path, headers=headers)
    with connection.getresponse() as response:
        body = response.read()
        if response.status != 200:
            raise ValueError(f"HTTP {response.status}")
    return json.loads(body.decode("utf-8"))


def _post_deploy_flag_only(connection, run_id, headers):
    if type(run_id) is not int or run_id <= 0:
        return False
    payload = _api_json(connection, f"{REPO}/actions/runs/{run_id}/jobs?per_page=10", headers)
    jobs = payload.get("jobs") if isinstance(payload, dict) else None
    if not isinstance(jobs, list):
        return False
    build_ok = False
    deploy_flag_only = False
    for job in jobs:
        if not isinstance(job, dict):
            continue
        if job.get("name") == "build" and job.get("conclusion") == "success":
            build_ok = True
        elif job.get("name") == "deploy":
            steps = job.get("steps") if isinstance(job.get("steps"), list) else []
            dict_steps = [step for step in steps if isinstance(step, dict)]
            flag_failed = any(
                step.get("name") == POST_DEPLOY_FLAG_STEP and step.get("conclusion") == "failure"
                for step in dict_steps
            )
            other_failed = any(
                step.get("name") != POST_DEPLOY_FLAG_STEP
                and step.get("conclusion") in ("failure", "cancelled", "timed_out")
                for step in dict_steps
            )
            deploy_ok = any(
                isinstance(step.get("name"), str)
                and ("deploy to github pages" in step["name"].lower() or "actions/deploy-pages" in step["name"].lower())
                and step.get("conclusion") == "success"
                for step in dict_steps
            )
            deploy_flag_only = flag_failed and not other_failed and deploy_ok
    return build_ok and deploy_flag_only


def _recent_run_reason(headers, now):
    """Return why dispatch should be skipped, or None to proceed (fail-open on API errors)."""
    try:
        with closing(http.client.HTTPSConnection("api.github.com", timeout=20)) as connection:
            payload = _api_json(connection, RUNS, headers)
            runs = payload.get("workflow_runs") if isinstance(payload, dict) else None
            if not isinstance(runs, list):
                return None
            for run in runs:
                if not isinstance(run, dict):
                    continue
                status = run.get("status")
                if status in ACTIVE_STATUSES:
                    return f"active run ({status})"
                if status != "completed":
                    continue
                stamp = _parse_iso(run.get("created_at"))
                if stamp is None or not -MAX_CLOCK_SKEW <= now - stamp < SKIP_WINDOW:
                    continue
                conclusion = run.get("conclusion")
                if conclusion == "success":
                    return "recent successful run (<4h)"
                if conclusion == "failure" and _post_deploy_flag_only(connection, run.get("id"), headers):
                    return "recent published run with post-deploy warning (<4h)"
    except (OSError, http.client.HTTPException, ValueError) as exc:
        # Error details and response bodies can contain request headers.
        print(f"Recent run check unavailable ({type(exc).__name__}), proceeding with dispatch", file=sys.stderr)
    return None


def main(now=None):
    token = os.environ.get("GH_FEED_TOKEN", "").strip()
    if not token:
        print("GH_FEED_TOKEN is missing", file=sys.stderr)
        return 1
    now = time.time() if now is None else now
    headers = _headers(token)
    skip = _recent_run_reason(headers, now)
    if skip:
        print(f"Feed dispatch skipped ({skip})")
        return 0
    try:
        # A single HTTPS request. Never forward the authorization header on a redirect.
        with closing(http.client.HTTPSConnection("api.github.com", timeout=20)) as connection:
            connection.request("POST", DISPATCH, body=b'{"ref":"main"}', headers={
                **headers,
                "Content-Type": "application/json",
            })
            with connection.getresponse() as response:
                status = response.status
    except (OSError, http.client.HTTPException, ValueError) as exc:
        # Error details and response bodies can contain request headers.
        print(f"Feed dispatch failed ({type(exc).__name__})", file=sys.stderr)
        return 1
    if status not in (200, 204):
        print(f"Feed dispatch failed (HTTP {status})", file=sys.stderr)
        return 1
    print(f"Feed dispatch accepted (HTTP {status})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
