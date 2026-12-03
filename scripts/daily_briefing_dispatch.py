#!/usr/bin/env python3
"""Run from an independent host on the Beijing trading-week schedule."""
from __future__ import annotations

import argparse
from base64 import urlsafe_b64encode
from datetime import datetime, time, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
from zoneinfo import ZoneInfo

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scheduler.briefing_delivery import DeliveryLedger

REPOSITORY = "Andy-Lin55/investment-research"
WORKFLOW = "daily_hk_us.yml"
ASIA_SHANGHAI = ZoneInfo("Asia/Shanghai")
START = time(4, 53)
RETRY = time(7, 30)
ALERT = time(8, 45)
DEADLINE = time(9, 30)
DONE = {"accepted", "no_events"}
GITHUB_API = "https://api.github.com"
WORKFLOW_API = f"{GITHUB_API}/repos/{REPOSITORY}/actions/workflows/{WORKFLOW}"


def jwt_segment(data: bytes) -> bytes:
    return urlsafe_b64encode(data).rstrip(b"=")


def app_jwt(client_id: str, key: Path) -> str:
    now = int(datetime.now(timezone.utc).timestamp())
    claims = json.dumps({"iat": now - 60, "exp": now + 540, "iss": client_id}).encode()
    head = jwt_segment(b'{"alg":"RS256","typ":"JWT"}')
    message = head + b"." + jwt_segment(claims)
    signature = subprocess.run(
        ["/usr/bin/openssl", "dgst", "-sha256", "-sign", str(key)],
        input=message, stdout=subprocess.PIPE, check=True, timeout=10,
    ).stdout
    return (message + b"." + jwt_segment(signature)).decode("ascii")


def installation_token(credential_dir: Path) -> str:
    config = json.loads((credential_dir / "github-app.json").read_text(encoding="utf-8"))
    installation_id = int(config["installation_id"])
    jwt = app_jwt(config["client_id"], credential_dir / "github-app.pem")
    response = requests.post(
        f"{GITHUB_API}/app/installations/{installation_id}/access_tokens",
        headers={"Authorization": f"Bearer {jwt}", "Accept": "application/vnd.github+json"},
        json={"repositories": [REPOSITORY.split("/", 1)[1]],
              "permissions": {"actions": "write", "contents": "read"}},
        timeout=15,
    )
    response.raise_for_status()
    return response.json()["token"]


def state_token() -> str:
    credential_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    if credential_dir:
        return installation_token(Path(credential_dir))
    return os.environ["BRIEFING_STATE_TOKEN"]


def dispatch(ledger: DeliveryLedger, day: str, ref: str, *, preview: bool) -> None:
    response = requests.post(
        f"{WORKFLOW_API}/dispatches", headers=ledger.headers, timeout=15,
        json={"ref": ref, "inputs": {"report_date": day, "preview_only": str(preview).lower()}},
    )
    response.raise_for_status()


def decision(when: time, delivery: str | None, runs: list[dict]) -> str:
    if delivery in DONE:
        return "done"
    if when >= DEADLINE:
        return "missed"
    if delivery == "sending":
        return "reconcile" if when >= ALERT else "wait"
    if any(run["status"] != "completed" for run in runs):
        return "overdue" if when >= ALERT else "wait"
    if when < START:
        return "wait"
    if not runs or (when >= RETRY and len(runs) < 2):
        return "dispatch" if when < ALERT else "overdue"
    return "overdue" if when >= ALERT else "wait"


def poll(now: datetime, *, ref: str, dry_run: bool) -> int:
    day = now.date().isoformat()
    if now.weekday() >= 5:
        return 0
    ledger = DeliveryLedger(REPOSITORY, state_token())
    state, _ = ledger.read(day)
    status = state.get("status") if state else None

    title = f"Daily briefing {day}"
    # Bound the search by creation date as well as the dated workflow title.
    created = now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc).isoformat()
    page = requests.get(f"{WORKFLOW_API}/runs", headers=ledger.headers,
                        params={"created": f">={created}", "event": "workflow_dispatch",
                                "branch": ref, "per_page": 100}, timeout=15)
    page.raise_for_status()
    result = page.json()
    if result["total_count"] > len(result["workflow_runs"]):
        raise RuntimeError("Run listing incomplete")
    runs = [run for run in result["workflow_runs"] if run["display_title"] == title]
    action = decision(now.time(), status, runs)
    latest = runs[0] if runs else {}
    print(f"{now.isoformat()} report_date={day} status={status or 'new'} "
          f"runs={len(runs)} github_run={latest.get('id', '-')} "
          f"github_status={latest.get('status', 'not_started')} "
          f"github_conclusion={latest.get('conclusion') or '-'} "
          f"action={action} dry_run={dry_run}", flush=True)
    if action == "dispatch" and not dry_run:
        dispatch(ledger, day, ref, preview=False)
    return int(action in {"missed", "overdue", "reconcile"})


def main() -> int:
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--preview", action="store_true")
    parser.add_argument("--ref", default="main")
    args = parser.parse_args()
    now = datetime.now(ASIA_SHANGHAI)
    if args.preview:
        day = now.date().isoformat()
        dispatch(DeliveryLedger(REPOSITORY, state_token()), day, args.ref, preview=True)
        print(f"{now.isoformat()} dispatched preview report_date={day} ref={args.ref}", flush=True)
        return 0
    return poll(now, ref=args.ref, dry_run=args.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
