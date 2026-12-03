"""
scheduler/jobs.py
定时任务定义（使用 schedule 库）
"""
from __future__ import annotations

import contextlib
import os
import subprocess
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta
from pathlib import Path

import schedule
import time
from loguru import logger
from data_ingestion.disclosure_health import SourceHealth, SourceFetchError, beijing_date


# ── 防休眠上下文（macOS caffeinate）────────────────────────────

@contextlib.contextmanager
def _no_sleep(reason: str = ""):
    """macOS: 任务运行期间阻止空闲休眠，任务结束后自动恢复"""
    if sys.platform != "darwin":
        yield
        return
    proc = subprocess.Popen(["caffeinate", "-i"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    logger.debug(f"☕ caffeinate 已启动（{reason}，pid={proc.pid}）")
    try:
        yield
    finally:
        proc.terminate()
        proc.wait()
        logger.debug(f"☕ caffeinate 已退出（{reason}）")

from data_ingestion.cninfo_fetcher import batch_fetch, fetch_periodic_reports
from data_ingestion.pdf_parser import parse_announcement, parse_research_report
from data_ingestion.filings_router import fetch_filings
from notion_sync.sync_manager import (
    create_event,
    create_research,
    event_exists,
    update_company_signal,
    get_active_tickers,
    get_daily_tickers,
    attach_document_subpage,
)


# ── 辅助：从标题推断 event_type ───────────────────────────────

def _infer_event_type(title: str) -> str:
    """根据公告标题推断事件类型，避免同日期不同文件的幂等 key 碰撞"""
    t = title
    if "股东大会" in t or "股东会" in t:
        return "股东会"
    # 注意：先检查更具体的子串（半年度报告 > 年度报告）
    if "半年度报告" in t or "中期报告" in t or "半年报告" in t:
        return "中期报告"
    if "季度报告" in t:
        return "季度报告"
    if "年度报告" in t:
        return "年度报告"
    if "业绩说明会" in t or "业绩发布会" in t or "投资者说明会" in t:
        return "业绩会"
    if "业绩快报" in t or "业绩预告" in t:
        return "业绩公告"
    return "公告"


def _trigger_research_async(ticker: str, trigger_event_id: str) -> None:
    """High importance 事件后，在后台线程触发 Research Pipeline（不阻塞每日任务）"""
    import threading

    def _run():
        try:
            from data_ingestion.research_pipeline import run_research_pipeline
            from notion_sync.sync_manager import create_research
            logger.info(f"🔬 Auto-triggering Research Pipeline [{ticker}] from event {trigger_event_id[:8]}...")
            result = run_research_pipeline(ticker, trigger_event_id=trigger_event_id)
            if result:
                create_research(ticker, result)
                logger.info(f"✅ Auto Research 写入完成 [{ticker}]")
            else:
                logger.warning(f"Auto Research Pipeline 返回空结果 [{ticker}]")
        except Exception as e:
            logger.error(f"Auto Research Pipeline 失败 [{ticker}]: {e}")

    t = threading.Thread(target=_run, daemon=True, name=f"research-{ticker}")
    t.start()


# ── 每日 07:30 — 拉取昨日公告 ────────────────────────────────

def _run_local_collector(job, label: str) -> None:
    try:
        with _no_sleep(label):
            job()
    except Exception as error:
        logger.error(f"本地采集任务失败 [{label}]: {error}")


def job_fetch_and_parse() -> None:
    """拉取所有 Active 股票的最新公告，解析后写入 Notion Events DB"""
    _run_local_collector(_job_fetch_and_parse, "公告抓取")


def _job_fetch_and_parse(*, trigger_research: bool = True, report_date: str | None = None) -> None:
    logger.info("═" * 50)
    logger.info("📡 开始每日公告抓取任务")
    company_names: dict[str, str] = {}
    tickers = get_daily_tickers(company_names=company_names, strict=True)
    if not tickers:
        logger.warning("没有 Active/Watch 股票，跳过")
        return

    # 日常公告保留近3天；定期报告回溯7天，补回跨周末漏抓的披露。
    today = date.fromisoformat(report_date) if report_date else beijing_date()
    cutoff_date = (today - timedelta(days=3)).isoformat()
    periodic_cutoff_date = (today - timedelta(days=7)).isoformat()
    ordinary_health: dict[str, SourceHealth] = {}
    periodic_health: list[SourceHealth] = []
    all_announcements: dict[str, list[dict]] = batch_fetch(
        tickers, days_back=3, company_names=company_names, health=ordinary_health, as_of=today,
    )
    # CNINFO 可能忽略日期过滤，合并前分别应用各自窗口。
    for ticker, ann_list in all_announcements.items():
        all_announcements[ticker] = [
            a for a in ann_list if not a.get("date") or cutoff_date <= a["date"] <= today.isoformat()
        ]
    for ticker in tickers:
        if ticker.endswith((".SH", ".SZ", ".BJ")):
            try:
                status = SourceHealth("CNINFO periodic", ticker)
                periodic_health.append(status)
                periodic = fetch_periodic_reports(
                    ticker, days_back=7, company_name=company_names.get(ticker), health=status, as_of=today,
                )
                existing = {a.get("url") or (a.get("date"), a["title"]) for a in all_announcements.get(ticker, [])}
                new_items = [
                    a for a in periodic
                    if (a.get("url") or (a.get("date"), a["title"])) not in existing
                    and (not a.get("date") or periodic_cutoff_date <= a["date"] <= today.isoformat())
                ]
                all_announcements.setdefault(ticker, []).extend(new_items)
            except Exception as e:
                status.fail("periodic", e)
                logger.error(f"定期报告抓取失败 [{ticker}]: {e}")
    written = 0
    processing_errors = []

    for ticker, ann_list in all_announcements.items():
        for ann in ann_list:
            if not ann.get("pdf_path"):
                logger.debug(f"[{ticker}] 无 PDF，跳过解析: {ann.get('title')}")
                continue
            try:
                event_type = _infer_event_type(ann.get("title", ""))
                event_date = ann.get("date", today.isoformat())
                source_url = ann.get("url", "")
                if event_exists(ticker, event_type, event_date, source_url):
                    logger.debug(f"[{ticker}] 幂等跳过（解析前）: {ann.get('title')}")
                    continue
                parsed = parse_announcement(
                    pdf_path=ann["pdf_path"],
                    ticker=ticker,
                    event_type=event_type,
                )
                if not parsed:
                    processing_errors.append(f"{ticker}:empty_parse")
                    continue
                parsed["event_date"] = ann.get("date", today.isoformat())
                parsed["source_url"] = ann.get("url", "")
                page_id = create_event(ticker, parsed)
                if page_id:
                    written += 1
                    # 如果信号明确，更新 Universe DB
                    signal = parsed.get("investment_signal", "")
                    if signal and signal != "中性":
                        update_company_signal(ticker, signal)
                    # High importance 事件自动触发 Research Pipeline（非阻塞）
                    if trigger_research and parsed.get("importance") == "High":
                        _trigger_research_async(ticker, page_id)
            except Exception as e:
                processing_errors.append(f"{ticker}:{type(e).__name__}")
                logger.error(f"处理公告失败 [{ticker}]: {e}")

    logger.info(f"📊 公告抓取完成，写入 Notion {written} 条")
    failed = [s for s in [*ordinary_health.values(), *periodic_health] if s.errors]
    if failed or processing_errors:
        raise SourceFetchError("Disclosure collection incomplete: " + ", ".join(
            [*(f"{s.ticker}:{s.status}" for s in failed), *processing_errors]))


# ── 每日 07:45 — HK/US 公开文件抓取 ─────────────────────────

def job_fetch_filings() -> None:
    """拉取 HK/US Active 股票的最新公告/报告（元数据写入 Events DB，不做 AI 解析）"""
    _run_local_collector(_job_fetch_filings, "HK/US文件抓取")


def _report_filings_coverage(statuses: list[SourceHealth]) -> None:
    counts = Counter(status.status for status in statuses)
    states = ("complete", "blocked", "limited", "partial", "error", "not_started")
    totals = " | ".join(f"{state}: {counts[state]}" for state in states)
    lines = ["## HK/US filing coverage", "", totals, "", "| Ticker | Status | Reason |", "|---|---|---|"]
    for status in statuses:
        if status.status == "complete":
            continue
        reasons = [status.blocked_reason] if status.blocked_reason else []
        for error in status.errors:
            http_status = error.get("http_status")
            detail = f"{error['error_type']} HTTP {http_status}" if http_status is not None else error["error_type"]
            reasons.append(f"{error['operation']} ({detail})")
        reasons.extend(status.limitations)
        ticker = status.ticker.replace("|", "&#124;").replace("\n", " ").replace("\r", " ")
        reason = ", ".join(reasons).replace("|", "&#124;").replace("\n", " ").replace("\r", " ")
        lines.append(f"| {ticker} | {status.status} | {reason} |")
        logger.warning(f"Filing coverage [{ticker}] {status.status}: {reason}")
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with Path(summary_path).open("a", encoding="utf-8") as summary:
            summary.write("\n".join(lines) + "\n\n")


def _is_expected_filing_gap(status: SourceHealth, complete_tickers: set[str]) -> bool:
    """Only isolate identified source outages; data and write errors remain fatal."""
    if not status.finished or not status.errors or status.limitations:
        return False

    suffix = status.ticker.upper().rsplit(".", 1)[-1]
    if suffix == "HK":
        if not any(ticker.upper().endswith(".HK") for ticker in complete_tickers):
            return False
        http_statuses = {429, 500, 502, 503, 504}
    elif suffix == "NQ" and complete_tickers:
        http_statuses = {403, 429, 500, 502, 503, 504}
    else:
        return False

    for error in status.errors:
        operation = error["operation"]
        if suffix == "HK" and not operation.startswith("category:"):
            return False
        if suffix == "NQ" and operation != "disclosure_inventory":
            return False
        if error["error_type"] in {"Timeout", "ReadTimeout", "ConnectTimeout", "ConnectionError"}:
            continue
        if error["error_type"] != "HTTPError" or error.get("http_status") not in http_statuses:
            return False
    return True


def _job_fetch_filings(*, report_date: str | None = None) -> None:
    logger.info("═" * 50)
    logger.info("📡 开始 HK/US 文件抓取任务")
    tickers = get_daily_tickers(strict=True)
    hk_us = [t for t in tickers if not (t.endswith(".SH") or t.endswith(".SZ") or t.endswith(".BJ"))]
    if not hk_us:
        logger.info("没有 HK/US Active 股票，跳过")
        return

    written = 0
    statuses = []
    today = date.fromisoformat(report_date) if report_date else beijing_date()
    for ticker in hk_us:
        status = SourceHealth("HK/US", ticker)
        statuses.append(status)
        try:
            filings = fetch_filings(ticker, doc_type="all", max_items=100, health=status,
                                    since_date=(today - timedelta(days=7)).isoformat(), until_date=today.isoformat())
            for filing in filings:
                parsed = {
                    "event_type": filing.get("doc_type", "公告"),
                    "event_date": filing.get("date", ""),
                    "source_url": filing.get("url", ""),
                    "fiscal_period": filing.get("fiscal_period", ""),
                    "importance": "Medium",
                    "investment_signal": "中性",
                    "detailed_analysis": filing.get("title", ""),
                    "key_numbers": {},
                }
                page_id = create_event(ticker, parsed, strict=True)
                if page_id:
                    written += 1
                    attach_document_subpage(
                        page_id=page_id,
                        title=filing.get("title", "原文"),
                        url=filing.get("url", ""),
                        pdf_path=filing.get("pdf_path"),
                    )
                    # 美股 8-K/6-K: 附上 EX-99.x exhibit slides
                    for ex_url in filing.get("exhibit_urls", []):
                        attach_document_subpage(
                            page_id=page_id,
                            title="Exhibit: " + ex_url.split("/")[-1],
                            url=ex_url,
                            pdf_path=None,
                        )
        except Exception as e:
            status.fail("filings_job", e)
            logger.error(f"HK/US 文件抓取失败 [{ticker}]: {e}")

    logger.info(f"📊 HK/US 文件抓取完成，写入 Notion {written} 条")
    _report_filings_coverage(statuses)
    complete_tickers = {status.ticker for status in statuses if status.status == "complete"}
    failed = []
    for status in statuses:
        if status.status in {"complete", "blocked"}:
            continue
        if _is_expected_filing_gap(status, complete_tickers):
            if os.environ.get("GITHUB_ACTIONS") == "true":
                ticker = status.ticker.replace("\n", " ").replace("\r", " ")
                print(f"::warning title=Filing coverage incomplete::{ticker} has a source access gap. See the run summary.")
        else:
            failed.append(status)
    if failed:
        raise SourceFetchError("HK/US disclosure collection incomplete: " + ", ".join(
            f"{s.ticker}:{s.status}" for s in failed))


# ── 每日 08:00 — 当日监控简报 ───────────────────────────────

def _send_briefing(subject: str, body: str, today: str, *, ledger=None) -> None:
    """
    发送每日简报，按优先级尝试：
      1. 飞书 webhook（FEISHU_WEBHOOK 已配置时）
      2. SMTP 邮件（SMTP_USER/SMTP_PASS 已配置时）
      3. Apple Mail 草稿（macOS 本机降级）
    """
    import subprocess
    from config.settings import (
        FEISHU_WEBHOOK, BRIEFING_TO_EMAIL,
        SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASS, BRIEFING_FROM_EMAIL,
    )

    if ledger is not None:
        from scheduler.briefing_delivery import deliver_smtp
        from scheduler.email_renderer import build_briefing_message

        message = build_briefing_message(
            subject, body, today, BRIEFING_FROM_EMAIL or SMTP_USER, BRIEFING_TO_EMAIL,
        )
        status = deliver_smtp(message, day=today, ledger=ledger, hostname=SMTP_HOST,
                              port=SMTP_PORT, username=SMTP_USER, password=SMTP_PASS,
                              recipient_key=os.environ.get("BRIEFING_RECIPIENT_KEY", ""))
        if status == "accepted":
            logger.info(f"SMTP 已接收日报 {today}")
            return
        raise RuntimeError(f"Daily briefing {today}: {status}")

    # ── 1. 飞书 Webhook ──────────────────────────────────────
    if FEISHU_WEBHOOK:
        try:
            import requests as _req
            payload = {
                "msg_type": "text",
                "content": {"text": f"{subject}\n\n{body}"},
            }
            r = _req.post(FEISHU_WEBHOOK, json=payload, timeout=10)
            if r.status_code == 200 and r.json().get("code") == 0:
                logger.info(f"✅ 飞书简报发送成功：{subject}")
                return
            logger.warning(f"飞书发送失败: {r.text[:200]}")
        except Exception as e:
            logger.warning(f"飞书发送异常: {e}")

    # ── 2. SMTP 邮件 ─────────────────────────────────────────
    if SMTP_USER and SMTP_PASS:
        try:
            import smtplib
            from scheduler.email_renderer import build_briefing_message
            msg = build_briefing_message(
                subject, body, today, BRIEFING_FROM_EMAIL or SMTP_USER, BRIEFING_TO_EMAIL,
            )
            with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=30) as s:
                s.login(SMTP_USER, SMTP_PASS)
                refused = s.send_message(msg)
            if refused:
                raise RuntimeError(f"SMTP refused {len(refused)} recipient(s)")
            logger.info(f"✅ SMTP 简报已发送：{subject} → {BRIEFING_TO_EMAIL}")
            return
        except Exception as e:
            logger.error(f"SMTP 发送失败: {e}")

    if os.environ.get("GITHUB_ACTIONS") == "true":
        raise RuntimeError("Daily briefing delivery failed")

    # ── 3. Apple Mail 草稿（macOS 降级）────────────────────────
    try:
        safe_body    = body.replace("\\", "\\\\").replace('"', '\\"')
        safe_subject = subject.replace('"', "'")
        safe_to      = BRIEFING_TO_EMAIL.replace('"', "")
        script = (
            'tell application "Mail"\n'
            '    set newMsg to make new outgoing message with properties {'
            f'subject:"{safe_subject}", content:"{safe_body}", visible:true}}\n'
            '    tell newMsg\n'
            f'        make new to recipient at end of to recipients '
            f'with properties {{address:"{safe_to}"}}\n'
            '    end tell\n'
            'end tell'
        )
        result = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True, text=True, timeout=30,
        )
        if result.returncode == 0:
            logger.info(f"✅ Apple Mail 草稿已创建：{subject}")
        else:
            logger.error(f"AppleScript 失败: {result.stderr.strip()}")
    except Exception as e:
        logger.error(f"创建邮件草稿失败: {e}")


def job_daily_briefing() -> None:
    """汇总重要新闻，逐份解析公司第一手披露并发送每日简报。"""
    with _no_sleep("每日简报"):
        _job_daily_briefing()


def _job_daily_briefing(*, preview_only: bool = False, report_date: str | None = None,
                        ledger=None, collection_complete: bool = True) -> None:
    logger.info("═" * 50)
    logger.info("📋 开始生成每日简报")
    from notion_sync.notion_client_wrapper import get_client
    from config.settings import NOTION_EVENTS_DB_ID
    from data_ingestion import disclosure_analysis
    from data_ingestion.ai_client import call_ai as _call_ai_briefing
    from scheduler.briefing import beijing_today, build_daily_briefing, fetch_briefing_events
    from data_ingestion.disclosure_analysis import (
        disclosure_key, group_primary_disclosures, is_primary_disclosure,
    )

    from notion_sync.notion_client_wrapper import notion_request_with_retry
    client = get_client()
    current_day = beijing_today()
    today = report_date or current_day

    # Include newly processed disclosures even when their publication date is earlier.
    try:
        events = fetch_briefing_events(
            lambda **kwargs: notion_request_with_retry(client.databases.query, **kwargs),
            NOTION_EVENTS_DB_ID, today, **({"late": True} if today < current_day else {}),
        )
    except Exception as e:
        logger.error(f"简报查询 Notion 失败: {e}")
        if preview_only or os.environ.get("GITHUB_ACTIONS") == "true":
            raise
        return

    if not events:
        if ledger is not None and not preview_only:
            from scheduler.briefing_delivery import mark_empty

            if not collection_complete:
                raise RuntimeError("Cannot confirm an empty briefing while collection is incomplete")
            mark_empty(today, ledger)
        logger.info(f"今日（{today}）无重要新闻或公司第一手披露，跳过简报")
        return

    primary_pages = [page for page in events if is_primary_disclosure(page)]
    primary_groups = group_primary_disclosures(primary_pages)
    primary_analyses = {}
    if primary_groups:
        worker_count = 4 if os.environ.get("GITHUB_ACTIONS") == "true" else 1
        logger.info(f"第一手披露 {len(primary_pages)} 条（合并为 {len(primary_groups)} 组），最多 {worker_count} 路同时解析")
        with ThreadPoolExecutor(max_workers=worker_count) as executor:
            pending = {
                executor.submit(
                    disclosure_analysis.analyze_disclosure if len(group) == 1 else disclosure_analysis.analyze_disclosure_group,
                    group[0] if len(group) == 1 else group,
                ): disclosure_key(group[0])
                for group in primary_groups
            }
            for completed in as_completed(pending):
                key = pending[completed]
                result = completed.result()
                primary_analyses[key] = result
                log = logger.info if result.status == "complete" else logger.warning
                log(f"第一手披露详解 [{key}]: {result.status}，{len(result.body)} 字")
    logger.info(f"简报事件 {len(events)} 条，第一手披露详解 {len(primary_analyses)} 组")

    # The overview cannot replace or truncate the independent disclosure sections.
    material = build_daily_briefing(events, today, primary_analyses)
    analysis = _call_ai_briefing(material.prompt, timeout=90)
    if analysis:
        logger.info("AI 简报生成成功")
    else:
        logger.warning("AI 生成简报失败，降级为原始事件列表")
    briefing_body = material.render(analysis)
    logger.info(f"每日简报正文长度：{len(briefing_body)} 字")

    if preview_only:
        logger.info("简报预览已生成，正文长度已核验")
        return

    # 3. 发送简报：Feishu → SMTP → Apple Mail（按优先级）
    event_total = getattr(material, "item_count", 0) or len(events)
    subject = f"📊 投研日报 {today}（{event_total} 条事件）"
    if ledger is None:
        _send_briefing(subject, briefing_body, today)
    else:
        _send_briefing(subject, briefing_body, today, ledger=ledger)


# ── 每日 08:15 — 个股新闻抓取 ───────────────────────────────

def job_daily_news() -> None:
    """每日 08:15 — 拉取所有 Active 股票的当日新闻，写入 Events DB"""
    with _no_sleep("每日新闻"):
        _job_daily_news()


def _job_daily_news() -> None:
    logger.info("═" * 50)
    logger.info("📰 开始每日新闻抓取")
    from data_ingestion.news_fetcher import fetch_news_for_ticker
    from notion_sync.sync_manager import create_event, event_exists, get_daily_tickers

    tickers = get_daily_tickers()
    written = 0
    skipped = 0
    failed = 0

    for ticker in tickers:
        try:
            news_list = fetch_news_for_ticker(ticker)
            for parsed_data in news_list:
                source_url = parsed_data.get("source_url", "")
                event_type = parsed_data.get("event_type", "新闻资讯")
                event_date = parsed_data.get("event_date", "")
                if event_exists(ticker, event_type, event_date, source_url):
                    logger.debug(f"[{ticker}] 新闻幂等跳过（写入前）: {source_url[:60]}")
                    skipped += 1
                    continue
                page_id = create_event(ticker, parsed_data)
                if page_id:
                    written += 1
                else:
                    skipped += 1
        except Exception as e:
            failed += 1
            logger.error(f"新闻抓取失败 [{ticker}]: {e}")

    logger.info(
        f"📰 新闻抓取完成：写入 {written} 条，幂等跳过 {skipped} 条，失败 {failed} 个 ticker"
    )
    # 所有当日数据已入库，触发每日简报
    job_daily_briefing()


def _job_daily_news_a_share(*, report_date: str | None = None) -> None:
    """仅抓取 A 股（AKShare）新闻，不触发简报，供 GitHub Actions 并行调用"""
    logger.info("═" * 50)
    logger.info("📰 开始 A 股新闻抓取（AKShare）")
    from data_ingestion.news_fetcher import fetch_news_for_ticker
    from notion_sync.sync_manager import create_event, event_exists, get_daily_tickers

    tickers = [t for t in get_daily_tickers() if t.endswith(".SH") or t.endswith(".SZ")]
    written = 0
    skipped = 0
    failed = 0

    for ticker in tickers:
        try:
            news_list = fetch_news_for_ticker(ticker, as_of=date.fromisoformat(report_date)) if report_date else fetch_news_for_ticker(ticker)
            for parsed_data in news_list:
                source_url = parsed_data.get("source_url", "")
                event_type = parsed_data.get("event_type", "新闻资讯")
                event_date = parsed_data.get("event_date", "")
                if event_exists(ticker, event_type, event_date, source_url):
                    skipped += 1
                    continue
                page_id = create_event(ticker, parsed_data)
                if page_id:
                    written += 1
                else:
                    skipped += 1
        except Exception as e:
            failed += 1
            logger.error(f"A 股新闻抓取失败 [{ticker}]: {e}")

    logger.info(f"📰 A 股新闻完成：写入 {written} 条，跳过 {skipped} 条，失败 {failed} 个 ticker")


def job_daily_news_us() -> None:
    """仅抓取美股（Finnhub）新闻 + 触发简报，供 GitHub Actions 独立调用"""
    with _no_sleep("美股新闻"):
        _job_daily_news_us()


def _job_daily_news_us(*, report_date: str | None = None) -> None:
    """仅跑美股 Finnhub 新闻（无 AKShare 依赖，适合境外云端运行）"""
    logger.info("═" * 50)
    logger.info("📰 开始美股新闻抓取（Finnhub）")
    from data_ingestion.news_fetcher import fetch_us_news
    from notion_sync.sync_manager import create_event, event_exists, get_daily_tickers

    tickers = get_daily_tickers()
    us_tickers = [
        t for t in tickers
        if not (t.endswith(".SH") or t.endswith(".SZ") or t.endswith(".BJ")
                or t.endswith(".HK"))
    ]
    written = skipped = failed = 0
    for ticker in us_tickers:
        try:
            news_list = fetch_us_news(ticker, as_of=date.fromisoformat(report_date)) if report_date else fetch_us_news(ticker)
            for parsed_data in news_list:
                source_url = parsed_data.get("source_url", "")
                event_type = parsed_data.get("event_type", "新闻资讯")
                event_date = parsed_data.get("event_date", "")
                if event_exists(ticker, event_type, event_date, source_url):
                    skipped += 1
                    continue
                page_id = create_event(ticker, parsed_data)
                if page_id:
                    written += 1
                else:
                    skipped += 1
        except Exception as e:
            failed += 1
            logger.error(f"美股新闻抓取失败 [{ticker}]: {e}")

    logger.info(
        f"📰 美股新闻完成：写入 {written} 条，幂等跳过 {skipped} 条，失败 {failed} 个 ticker"
    )
    # 注意：简报由 GitHub Actions workflow 独立触发，不在此处调用，避免与本机重复


# ── 周日批量更新财务快照 ─────────────────────────────────────

def job_weekly_financials() -> None:
    """每周日批量更新财务快照（需要 Tushare Pro）"""
    with _no_sleep("财务快照"):
        _job_weekly_financials()


def _job_weekly_financials() -> None:
    logger.info("📈 开始每周财务快照更新")
    try:
        from data_ingestion.tushare_fetcher import batch_update_financials
        batch_update_financials()
    except Exception as e:
        logger.error(f"每周财务快照更新失败: {e}")


# ── 每周日 21:30 — A股情绪指标检查 ──────────────────────────

def job_weekly_sentiment_check() -> None:
    """每周日 21:30 — 拉取 Active A股情绪指标，记录到日志供 Research Pipeline 使用"""
    with _no_sleep("情绪指标"):
        _job_weekly_sentiment_check()


def _job_weekly_sentiment_check() -> None:
    logger.info("📊 开始每周情绪指标检查")
    from notion_sync.sync_manager import get_daily_tickers
    from data_ingestion.tushare_sentiment import get_sentiment_snapshot, format_sentiment_for_prompt

    tickers = get_daily_tickers()
    a_shares = [t for t in tickers if t.endswith((".SH", ".SZ", ".BJ"))]
    if not a_shares:
        logger.info("无 Active A股，跳过情绪检查")
        return

    for ticker in a_shares:
        try:
            sentiment = get_sentiment_snapshot(ticker)
            if sentiment:
                summary = format_sentiment_for_prompt(sentiment)
                logger.info(f"[{ticker}] 情绪快照:\n{summary}")
        except Exception as e:
            logger.error(f"情绪快照失败 [{ticker}]: {e}")

    logger.info("📊 每周情绪指标检查完成")


# ── 手动触发：处理单个 PDF ───────────────────────────────────

def process_pdf(pdf_path: str, ticker: str, doc_type: str = "announcement") -> None:
    """
    手动处理单个 PDF 文件

    doc_type: "announcement" | "research"
    """
    logger.info(f"手动处理 PDF: {pdf_path} [{ticker}] type={doc_type}")
    path = Path(pdf_path)
    if not path.exists():
        logger.error(f"文件不存在: {pdf_path}")
        return

    if doc_type == "announcement":
        parsed = parse_announcement(pdf_path=path, ticker=ticker)
        if parsed:
            parsed["event_date"] = date.today().isoformat()
            create_event(ticker, parsed)
    elif doc_type == "research":
        parsed = parse_research_report(pdf_path=path, ticker=ticker)
        if parsed:
            create_research(ticker, parsed)
    else:
        logger.error(f"未知 doc_type: {doc_type}")


# ── 每周日 22:00 — 全量 Research Pipeline ───────────────────

def _research_already_done(ticker: str, week_date: str) -> bool:
    """检查 ResearchHistory DB 中是否已有该 ticker+week_date 的条目（避免重复写入）"""
    try:
        from notion_sync.notion_client_wrapper import get_client
        from config.settings import NOTION_RESEARCH_HISTORY_DB_ID
        if not NOTION_RESEARCH_HISTORY_DB_ID:
            return False
        client = get_client()
        res = client.databases.query(
            database_id=NOTION_RESEARCH_HISTORY_DB_ID,
            filter={
                "and": [
                    {"property": "Ticker", "rich_text": {"equals": ticker}},
                    {"property": "WeekDate", "date": {"equals": week_date}},
                ]
            },
            page_size=1,
        )
        return len(res.get("results", [])) > 0
    except Exception:
        return False


def _get_latest_research_date(ticker: str) -> str | None:
    """查询该 ticker 最近一次 ResearchHistory 的 WeekDate，返回 ISO 日期或 None（从未分析过）"""
    try:
        from notion_sync.notion_client_wrapper import get_client
        from config.settings import NOTION_RESEARCH_HISTORY_DB_ID
        if not NOTION_RESEARCH_HISTORY_DB_ID:
            return None
        client = get_client()
        res = client.databases.query(
            database_id=NOTION_RESEARCH_HISTORY_DB_ID,
            filter={"property": "Ticker", "rich_text": {"equals": ticker}},
            sorts=[{"property": "WeekDate", "direction": "descending"}],
            page_size=1,
        )
        results = res.get("results", [])
        if not results:
            return None
        date_val = results[0]["properties"].get("WeekDate", {}).get("date")
        return date_val["start"] if date_val else None
    except Exception:
        return None


def _has_new_events_since(ticker: str, since_date: str) -> bool:
    """检查该 ticker 在 since_date 之后是否有新事件（任意 Importance）"""
    try:
        from notion_sync.notion_client_wrapper import get_client
        from config.settings import NOTION_EVENTS_DB_ID
        client = get_client()
        res = client.databases.query(
            database_id=NOTION_EVENTS_DB_ID,
            filter={"and": [
                {"property": "Ticker", "rich_text": {"equals": ticker}},
                {"property": "EventDate", "date": {"after": since_date}},
            ]},
            page_size=1,
        )
        return len(res.get("results", [])) > 0
    except Exception:
        return True  # 查询失败时保守策略：认为有新事件，照常分析


def job_weekly_research_all(week_date: str | None = None, skip_unchanged: bool = True) -> None:
    """每月第一个周日 22:00 — 全量 Active+Watch 股票 Research Pipeline → ResearchHistory DB
    week_date: 手动传入时跳过月度守卫（用于补跑历史日期）
    skip_unchanged: True=跳过上次分析后无新事件的 ticker（自动调度默认启用）；False=强制全量（补跑时用）
    """
    with _no_sleep("Research Pipeline"):
        _job_weekly_research_all(week_date=week_date, skip_unchanged=skip_unchanged)


def _job_weekly_research_all(week_date: str | None = None, skip_unchanged: bool = True) -> None:
    import concurrent.futures
    logger.info("═" * 50)
    logger.info("🔬 开始月度全量 Research Pipeline")
    from data_ingestion.research_pipeline import run_research_pipeline
    from notion_sync.sync_manager import create_research_history, get_daily_tickers
    from datetime import date

    # 月度守卫：自动调度时只在每月第一个周日执行（手动传入 week_date 则跳过守卫）
    if week_date is None:
        today = date.today()
        if today.weekday() != 6 or today.day > 7:
            logger.info("非本月第一个周日，跳过 Research Pipeline")
            return

    week_date = week_date or date.today().isoformat()
    all_tickers = get_daily_tickers()

    # 过滤本周已完成
    tickers = [t for t in all_tickers if not _research_already_done(t, week_date)]
    skipped = len(all_tickers) - len(tickers)
    if skipped:
        logger.info(f"⏭️  已跳过 {skipped} 只（ResearchHistory 已存在）")

    # 增量过滤：跳过上次分析后无新事件的 ticker（手动补跑时可关闭）
    if skip_unchanged and tickers:
        tickers_to_run = []
        skipped_no_change = 0
        for t in tickers:
            last_date = _get_latest_research_date(t)
            if last_date is None:
                tickers_to_run.append(t)  # 从未分析过，必须跑
            elif _has_new_events_since(t, last_date):
                tickers_to_run.append(t)  # 有新事件，需要重新分析
            else:
                skipped_no_change += 1
                logger.info(f"⏭️  [{t}] 上次分析（{last_date}）后无新事件，跳过")
        tickers = tickers_to_run
        if skipped_no_change:
            logger.info(f"📊 增量跳过 {skipped_no_change} 只（无新事件）")

    written = 0
    failed = 0

    # Per-ticker timeout: 20 minutes max
    TICKER_TIMEOUT = 1200
    MAX_PARALLEL = 3  # 同时处理 3 只，避免 Gemini 免费版限流

    for i in range(0, len(tickers), MAX_PARALLEL):
        batch = tickers[i:i + MAX_PARALLEL]
        logger.info(f"Research Pipeline 批次 {i // MAX_PARALLEL + 1}：{batch}")
        with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_PARALLEL) as ex:
            futures = {ex.submit(run_research_pipeline, t): t for t in batch}
            for fut in concurrent.futures.as_completed(futures, timeout=TICKER_TIMEOUT):
                ticker = futures[fut]
                try:
                    result = fut.result()
                    if result:
                        # 二次幂等检查（防并发/多进程重复写入）
                        if _research_already_done(ticker, week_date):
                            logger.info(f"⏭️  二次检查：{ticker} 已存在，跳过写入")
                            skipped += 1
                        else:
                            page_id = create_research_history(ticker, result, week_date)
                            if page_id:
                                written += 1
                            else:
                                failed += 1
                                logger.warning(f"ResearchHistory 写入失败 [{ticker}]")
                    else:
                        failed += 1
                        logger.warning(f"Research Pipeline 返回空结果 [{ticker}]")
                except concurrent.futures.TimeoutError:
                    failed += 1
                    logger.error(f"Research Pipeline 超时（>{TICKER_TIMEOUT}s）[{ticker}]，跳过")
                except Exception as e:
                    failed += 1
                    logger.error(f"Weekly Research 失败 [{ticker}]: {e}")

    logger.info(
        f"📊 月度 Research 完成，写入 {written}/{len(all_tickers)} 条，"
        f"失败 {failed} 条，已跳过 {skipped} 条"
    )


# ── 启动调度器 ───────────────────────────────────────────────

def start_scheduler() -> None:
    """启动定时任务调度器（阻塞运行），同时在后台启动 monitor agent"""
    import threading
    from scripts.monitor_agent import run_monitor

    logger.info("🚀 启动调度器")

    # 启动 monitor agent 守护线程
    monitor_thread = threading.Thread(target=run_monitor, daemon=True, name="monitor-agent")
    monitor_thread.start()
    logger.info("🔍 Monitor agent 已启动（后台守护线程）")

    schedule.every().day.at("07:30").do(job_fetch_and_parse)
    schedule.every().day.at("07:45").do(job_fetch_filings)
    schedule.every().day.at("08:15").do(job_daily_news)
    # 每日简报不单独调度，由 job_daily_news 完成后自动触发
    schedule.every().sunday.at("22:00").do(job_weekly_financials)
    schedule.every().sunday.at("21:30").do(job_weekly_sentiment_check)
    schedule.every().sunday.at("22:00").do(job_weekly_research_all)

    logger.info("定时任务已注册：")
    logger.info("  每天 07:30 — A股公告 + AI 解析 + 写入 Notion")
    logger.info("  每天 07:45 — HK/US 文件抓取 + 写入 Notion")
    logger.info("  每天 08:15 — 个股新闻抓取 + 写入 Notion → 触发每日简报（GLM+邮件草稿）")
    logger.info("  每周日 22:00 — 财务快照批量更新")
    logger.info("  每周日 21:30 — A股情绪指标检查")
    logger.info("  每周日 22:00 — Research Pipeline 守卫检查（仅第一个周日实际执行）")

    while True:
        schedule.run_pending()
        time.sleep(30)
