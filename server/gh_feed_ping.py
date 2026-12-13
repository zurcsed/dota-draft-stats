"""Dispatch the public feed workflow from the collector's six-hour timer."""
import http.client
import os
import sys
from contextlib import closing

DISPATCH = "/repos/zurcsed/dota-draft-stats/actions/workflows/feed.yml/dispatches"


def main():
    token = os.environ.get("GH_FEED_TOKEN", "").strip()
    if not token:
        print("GH_FEED_TOKEN is missing", file=sys.stderr)
        return 1
    try:
        # A single HTTPS request. Never forward the authorization header on a redirect.
        with closing(http.client.HTTPSConnection("api.github.com", timeout=20)) as connection:
            connection.request("POST", DISPATCH, body=b'{"ref":"main"}', headers={
                "User-Agent": "dota-draft-helper",
                "Accept": "application/vnd.github+json",
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
                "X-GitHub-Api-Version": "2026-03-10",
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
