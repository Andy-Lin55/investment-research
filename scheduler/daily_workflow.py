"""GitHub Actions entry point for an explicitly dated daily briefing."""
from datetime import date, datetime
import os
import sys
from zoneinfo import ZoneInfo

from scheduler.briefing_delivery import DeliveryLedger, should_run


def report_date() -> str:
    day = os.environ["BRIEFING_REPORT_DATE"]
    parsed = date.fromisoformat(day)
    if parsed.isoformat() != day or parsed > datetime.now(ZoneInfo("Asia/Shanghai")).date():
        raise ValueError("Expected a non-future Beijing date (YYYY-MM-DD)")
    return day


def main(stage: str) -> None:
    day = report_date()
    preview = os.environ.get("BRIEFING_PREVIEW_ONLY") == "true"
    if stage == "preflight":
        record = None if preview else DeliveryLedger.from_environment().read(day)[0]
        run = should_run(record)
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            output.write(f"run={str(run).lower()}\n")
        print(f"Report date {day}, delivery state: {record['status'] if record else 'new'}")
        return

    from scheduler import jobs
    if stage == "briefing":
        ledger = None if preview else DeliveryLedger.from_environment()
        jobs._job_daily_briefing(report_date=day, preview_only=preview, ledger=ledger,
                                 collection_complete=os.environ.get("BRIEFING_COLLECTION_COMPLETE") == "true")
    elif stage == "announcements":
        jobs._job_fetch_and_parse(report_date=day, trigger_research=not preview)
    else:
        job = {"a-share-news": jobs._job_daily_news_a_share, "filings": jobs._job_fetch_filings,
               "us-news": jobs._job_daily_news_us}[stage]
        job(report_date=day)


if __name__ == "__main__":
    main(sys.argv[1])
