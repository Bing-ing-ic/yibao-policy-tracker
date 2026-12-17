# -*- coding: utf-8 -*-
"""定时调度：按设置每日 / 每周自动抓取。"""
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from . import database, crawler

_scheduler: BackgroundScheduler | None = None
JOB_ID = "policy_crawl"


def _norm_weekday(raw):
    """设置/前端存的是 1=周一 … 7=周日；APScheduler day_of_week 为 0=周一 … 6=周日。
    这里统一归一到调度器语义；兼容旧库可能已存入的 0（按调度器语义保留），非法值回退周一。"""
    try:
        n = int(raw)
    except (TypeError, ValueError):
        n = 1
    if 1 <= n <= 7:
        n -= 1
    return max(0, min(6, n))


def _trigger():
    schedule = database.get_setting("schedule", "daily")
    if schedule == "weekly":
        weekday = _norm_weekday(database.get_setting("weekly_weekday", "1"))
        hour = int(database.get_setting("weekly_hour", "6"))
        return CronTrigger(day_of_week=weekday, hour=hour, minute=0)
    hour = int(database.get_setting("daily_hour", "6"))
    return CronTrigger(hour=hour, minute=0)


def start_scheduler():
    global _scheduler
    if _scheduler is not None:
        return _scheduler
    _scheduler = BackgroundScheduler(timezone="Asia/Shanghai")
    _scheduler.add_job(crawler.run_all, trigger=_trigger(), id=JOB_ID, replace_existing=True,
                       misfire_grace_time=3600)
    _scheduler.start()
    return _scheduler


def reload_scheduler():
    """设置变更后重建触发器。"""
    global _scheduler
    if _scheduler is None:
        start_scheduler()
        return
    if _scheduler.get_job(JOB_ID):
        _scheduler.remove_job(JOB_ID)
    _scheduler.add_job(crawler.run_all, trigger=_trigger(), id=JOB_ID, replace_existing=True,
                       misfire_grace_time=3600)


def next_run_time():
    if _scheduler is None:
        return None
    job = _scheduler.get_job(JOB_ID)
    return job.next_run_time.strftime("%Y-%m-%d %H:%M:%S") if job and job.next_run_time else None
