"""Persist daily delivery decisions across independent GitHub runners."""
from __future__ import annotations

import base64
from datetime import date, datetime, timezone
from email.utils import getaddresses
import hashlib
import hmac
import json
import os
import smtplib
from urllib.parse import quote

import requests

BRANCH = "daily-briefing-delivery"


class DeliveryConflict(RuntimeError):
    """Another run changed the daily record."""


class DeliveryLedger:
    def __init__(self, repository: str, token: str):
        self.root = f"https://api.github.com/repos/{repository}/contents/delivery"
        self.headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}

    @classmethod
    def from_environment(cls):
        return cls(os.environ["GITHUB_REPOSITORY"], os.environ["BRIEFING_STATE_TOKEN"])

    def _url(self, day: str) -> str:
        return self.root + "/" + quote(date.fromisoformat(day).isoformat()) + ".json"

    def read(self, day: str) -> tuple[dict | None, str | None]:
        response = requests.get(self._url(day), headers=self.headers, params={"ref": BRANCH}, timeout=15)
        if response.status_code == 404:
            # A missing branch or inadequate authentication also looks like a missing file.
            branch = self.root.rsplit("/contents/", 1)[0] + f"/git/ref/heads/{BRANCH}"
            requests.get(branch, headers=self.headers, timeout=15).raise_for_status()
            return None, None
        response.raise_for_status()
        contents = response.json()
        return json.loads(base64.b64decode(contents["content"])), contents["sha"]

    def write(self, day: str, record: dict, previous_sha: str | None) -> str:
        stamped = {**record, "updated_at": datetime.now(timezone.utc).isoformat()}
        content = base64.b64encode(json.dumps(stamped, sort_keys=True).encode()).decode()
        body = {"branch": BRANCH, "message": f"Daily briefing {day}", "content": content}
        if previous_sha is not None:
            body["sha"] = previous_sha
        response = requests.put(self._url(day), headers=self.headers, json=body, timeout=15)
        if response.status_code in {409, 422}:
            raise DeliveryConflict(f"Daily briefing record changed for {day}")
        response.raise_for_status()
        return response.json()["content"]["sha"]


def should_run(record: dict | None) -> bool:
    return not record or record["status"] == "retryable"


def deliver_smtp(message, *, day: str, ledger: DeliveryLedger, hostname: str, port: int,
                 username: str, password: str, recipient_key: str) -> str:
    """Claim before SMTP submission and persist only opaque per-recipient identifiers."""
    record, version = ledger.read(day)
    if not should_run(record):
        return record["status"]
    if not recipient_key:
        raise ValueError("BRIEFING_RECIPIENT_KEY is required")
    addresses = {}
    for _, address in getaddresses(message.get_all("To", [])):
        if address:
            key = hmac.new(recipient_key.encode(), f"{day}:{address.casefold()}".encode(), hashlib.sha256).hexdigest()
            addresses[key] = address
    if not addresses:
        raise ValueError("No SMTP recipients configured")
    if record and set(record["recipients"]) != set(addresses):
        raise RuntimeError("Recipient set or SMTP credentials changed. Reconcile the delivery record first.")
    statuses = record["recipients"].copy() if record else dict.fromkeys(addresses, "pending")
    pending = [key for key in addresses if statuses[key] != "accepted"]
    run = {
        "run_id": os.environ.get("GITHUB_RUN_ID", ""),
        "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT", ""),
    }

    if "Message-ID" in message:
        del message["Message-ID"]
    message["Message-ID"] = f"<investment-briefing-{day}-{run['run_id']}-{run['run_attempt']}@investment-research.github>"
    with smtplib.SMTP_SSL(hostname, port, timeout=30) as smtp:
        smtp.login(username, password)
        try:
            claim = ledger.write(day, {"status": "sending", "recipients": statuses, **run}, version)
        except DeliveryConflict:
            current, _ = ledger.read(day)
            if current and not should_run(current):
                return current["status"]
            raise
        try:
            refused = smtp.send_message(message, to_addrs=[addresses[key] for key in pending])
        except smtplib.SMTPRecipientsRefused as error:
            refused = error.recipients
        except (smtplib.SMTPSenderRefused, smtplib.SMTPDataError):
            refused = {addresses[key]: None for key in pending}
        # Transport exceptions leave the claim in place. A second run cannot infer
        # whether the server accepted DATA before the connection dropped.
        for key in pending:
            statuses[key] = "rejected" if addresses[key] in refused else "accepted"
        status = "retryable" if "rejected" in statuses.values() else "accepted"
        ledger.write(day, {"status": status, "recipients": statuses, **run}, claim)
        return status


def mark_empty(day: str, ledger: DeliveryLedger) -> None:
    record, version = ledger.read(day)
    if not record:
        ledger.write(day, {"status": "no_events"}, version)
    elif record["status"] == "retryable":
        raise RuntimeError("Prior email attempt still needs reconciliation")
