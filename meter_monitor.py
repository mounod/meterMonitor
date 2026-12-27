#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""宿舍电费余量监控。Python 标准库实现，兼容旧版 meter 表和 state 表。"""
from __future__ import annotations

import argparse
import json
import logging
from logging.handlers import RotatingFileHandler
import math
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG = BASE_DIR / "config.json"
TS_FMT = "%Y-%m-%d %H:%M:%S"
DAY_FMT = "%Y-%m-%d"
EPS = 1e-6
UA = "DormMeterMonitor/2.0 (+Python urllib)"


def now_text(dt=None):
    return (dt or datetime.now()).strftime(TS_FMT)


def parse_ts(text):
    """解析库中时间戳：旧版只精确到分钟，新版精确到秒，两种都要兼容。"""
    for fmt in (TS_FMT, "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text, fmt)
        except (TypeError, ValueError):
            continue
    raise ValueError(f"无法解析时间戳：{text!r}")


def resolve(value):
    p = Path(value)
    return p if p.is_absolute() else BASE_DIR / p


def load_dotenv(path=BASE_DIR / ".env"):
    """读取简单 KEY=VALUE 文件，不覆盖系统环境变量。"""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def load_config(path):
    with open(path, "r", encoding="utf-8-sig") as f:
        cfg = json.load(f)
    validate_config(cfg)
    return cfg


def validate_config(cfg):
    required = ("base_url", "groups", "run_window")
    missing = [k for k in required if k not in cfg]
    if missing:
        raise ValueError("配置缺少字段：" + ", ".join(missing))
    win = cfg["run_window"]
    start, end = int(win["start_hour"]), int(win["end_hour"])
    if not (0 <= start <= 23 and 1 <= end <= 24 and start < end):
        raise ValueError("run_window 必须满足 0 <= start_hour < end_hour <= 24")
    interval_minutes = int(cfg.get("interval_minutes", round(float(cfg.get("interval_hours", 2)) * 60)))
    if not 5 <= interval_minutes <= 1440:
        raise ValueError("interval_minutes 必须在 5 到 1440 之间")
    names = set()
    for group in cfg["groups"]:
        if not group.get("name") or group["name"] in names:
            raise ValueError("每个宿舍组必须有唯一且非空的 name")
        names.add(group["name"])
        if not group.get("targets"):
            raise ValueError(f"宿舍组 {group['name']} 没有 targets")
        target_names = set()
        for target in group["targets"]:
            for key in ("name", "lh", "fj"):
                if not target.get(key):
                    raise ValueError(f"{group['name']} 的电表配置缺少 {key}")
            if target["name"] in target_names:
                raise ValueError(f"{group['name']} 存在重复电表名称：{target['name']}")
            target_names.add(target["name"])
            if float(target.get("threshold_kwh", 0)) < 0:
                raise ValueError("threshold_kwh 不能为负数")


def setup_logging(log_path, cfg):
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=getattr(logging, str(cfg.get("log_level", "INFO")).upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[
            RotatingFileHandler(log_path, maxBytes=int(cfg.get("log_max_bytes", 2_000_000)),
                                backupCount=int(cfg.get("log_backup_count", 5)), encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ], force=True,
    )


def in_window(now, win):
    return int(win["start_hour"]) <= now.hour < int(win["end_hour"])


def connect_db(path, readonly=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    if readonly and path.exists():
        uri = "file:" + urllib.parse.quote(str(path.resolve()).replace('\\', '/')) + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5)
    elif readonly:
        conn = sqlite3.connect(":memory:")
    else:
        conn = sqlite3.connect(path, timeout=5)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
    conn.row_factory = sqlite3.Row
    return conn


def init_db(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS meter (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL, group_name TEXT NOT NULL, name TEXT NOT NULL,
            lh TEXT NOT NULL, fj TEXT NOT NULL, kwh REAL, ok INTEGER NOT NULL, err TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_meter_lookup ON meter(group_name, name, ts);
        CREATE TABLE IF NOT EXISTS state (
            key TEXT NOT NULL, group_name TEXT NOT NULL, value TEXT NOT NULL,
            ts TEXT NOT NULL, PRIMARY KEY (key, group_name)
        );
    """)
    conn.commit()


def table_exists(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def get_state(conn, key, group_name):
    if not table_exists(conn, "state"):
        return None
    row = conn.execute("SELECT value, ts FROM state WHERE key=? AND group_name=?", (key, group_name)).fetchone()
    return (row["value"], row["ts"]) if row else None


def set_state(conn, key, group_name, value, ts=None):
    conn.execute("INSERT OR REPLACE INTO state(key,group_name,value,ts) VALUES(?,?,?,?)",
                 (key, group_name, str(value), ts or now_text()))


def save_record(conn, ts, group, target, kwh, ok, err):
    conn.execute("INSERT INTO meter(ts,group_name,name,lh,fj,kwh,ok,err) VALUES(?,?,?,?,?,?,?,?)",
                 (ts, group["name"], target["name"], target["lh"], target["fj"],
                  kwh, 1 if ok else 0, err))


def post_form(url, data, timeout):
    body = urllib.parse.urlencode(data).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        "X-Requested-With": "XMLHttpRequest", "User-Agent": UA,
        "Referer": url.rsplit("/", 1)[0] + "/pre.shtml",
        "Origin": urllib.parse.urlsplit(url).scheme + "://" + urllib.parse.urlsplit(url).netloc,
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def parse_kwh(text):
    match = re.search(r"剩余电量[：:]\s*([0-9]+(?:\.[0-9]+)?)", text)
    return float(match.group(1)) if match else None


def webhook_for(group):
    # 兼容旧配置，但建议迁移到环境变量；不在日志中输出 URL。
    return os.environ.get(group.get("webhook_env", ""), "") or group.get("webhook", "")


def send_feishu(webhook, message, timeout=15):
    if not webhook:
        logging.error("未配置飞书 Webhook，消息未发送")
        return False
    payload = json.dumps({"msg_type": "text", "content": {"text": message}}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(webhook, data=payload, method="POST",
                                 headers={"Content-Type": "application/json; charset=utf-8", "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            if not 200 <= resp.status < 300:
                logging.error("飞书 HTTP 状态异常：%s", resp.status)
                return False
        try:
            result = json.loads(body)
        except json.JSONDecodeError:
            logging.error("飞书响应不是有效 JSON")
            return False
        # 飞书自定义机器人存在两种常见响应字段格式。
        code = result.get("code", result.get("StatusCode"))
        if code != 0:
            logging.error("飞书业务返回失败：code=%s msg=%s", code,
                          result.get("msg", result.get("StatusMessage", "未知错误")))
            return False
        logging.info("飞书推送成功")
        return True
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        logging.error("飞书推送失败：%s", exc)
        return False


def notify(group, message, dry_run=False, timeout=15):
    logging.info("通知预览 [%s]：\n%s", group["name"], message)
    if dry_run:
        return False
    return send_feishu(webhook_for(group), message, timeout)


def last_ok_row(conn, group_name, name):
    if not table_exists(conn, "meter"):
        return None
    return conn.execute("SELECT ts,kwh FROM meter WHERE group_name=? AND name=? AND ok=1 ORDER BY id DESC LIMIT 1",
                        (group_name, name)).fetchone()


def previous_ok_row(conn, group_name, name):
    rows = conn.execute("SELECT ts,kwh FROM meter WHERE group_name=? AND name=? AND ok=1 ORDER BY id DESC LIMIT 2",
                        (group_name, name)).fetchall()
    return rows[1] if len(rows) > 1 else None


def consecutive_failures(conn, group_name, name):
    if not table_exists(conn, "meter"):
        return 0
    rows = conn.execute("SELECT ok FROM meter WHERE group_name=? AND name=? ORDER BY id DESC LIMIT 100",
                        (group_name, name)).fetchall()
    count = 0
    for row in rows:
        if row["ok"]:
            break
        count += 1
    return count


def infer_charge(delta, price):
    """旧版兼容的充值量推测；报告明确标注为推测值。"""
    if price <= 0:
        return delta
    candidates = [float(max(1, math.ceil(delta - EPS))),
                  max(1, math.ceil(delta * price - EPS)) / price]
    valid = [v for v in candidates if v >= delta - EPS]
    return min(valid) if valid else max(candidates)


def compute_daily(conn, group_name, name, start_str, end_str, price):
    """按每次成功读数计算相邻差值，识别日内电量上升对应的推测充值。

    窗口起点前最后一条成功读数会作为期初基准带入，否则首日只能统计到
    窗口内两条读数之间的差值，首日用电会明显偏小。
    """
    baseline = conn.execute(
        "SELECT ts,kwh FROM meter WHERE group_name=? AND name=? AND ok=1 AND ts<? "
        "ORDER BY ts DESC, id DESC LIMIT 1", (group_name, name, start_str)).fetchone()
    rows = conn.execute(
        "SELECT ts,kwh FROM meter WHERE group_name=? AND name=? AND ok=1 AND ts>=? AND ts<=? ORDER BY ts ASC, id ASC",
        (group_name, name, start_str, end_str)).fetchall()
    if not rows:
        return [], 0.0, 0.0, [], {}, 0
    series = ([baseline] if baseline else []) + list(rows)
    by_day = {}
    daily_map = {}
    total_used = total_charged = 0.0
    first_day = series[0]["ts"][:10]
    for row in series:
        day = row["ts"][:10]
        value = float(row["kwh"])
        if day == first_day:
            by_day.setdefault(day, value)  # 期初取首日第一条读数
        else:
            by_day[day] = value            # 后续日期取当日最后一条读数
        daily_map.setdefault(day, {"day": day, "used": 0.0, "charged": 0.0, "gap": 1})
    for prev, cur in zip(series, series[1:]):
        prev_value, cur_value = float(prev["kwh"]), float(cur["kwh"])
        diff = prev_value - cur_value
        day = cur["ts"][:10]
        item = daily_map[day]
        if diff >= 0:
            used, charged = diff, 0.0
        else:
            charged = infer_charge(-diff, price)
            # 相邻读数间发生充值时，充值前后的具体耗电无法完全还原；
            # 先将电量上升单独记为推测充值，后续下降会计入用电。
            used = 0.0
        item["used"] += used
        item["charged"] += charged
        total_used += used
        total_charged += charged
        gap = (datetime.strptime(day, DAY_FMT) - datetime.strptime(prev["ts"][:10], DAY_FMT)).days
        item["gap"] = max(item["gap"], gap)
    days = sorted(by_day)
    span = ((datetime.strptime(days[-1], DAY_FMT) - datetime.strptime(days[0], DAY_FMT)).days
            if len(days) >= 2 else 0)
    coverage = len(days) / (span + 1) if span >= 0 and days else 0
    start_day = start_str[:10]
    daily = [daily_map[d] for d in sorted(daily_map) if d >= start_day]
    return daily, total_used, total_charged, days, by_day, coverage


def build_report(group, rep, conn, now, price):
    start = now - timedelta(days=int(rep["period_days"]))
    lines = [f"【{rep['name']} {start:%Y-%m-%d} ~ {now:%Y-%m-%d}】{group['name']}",
             "注：充值量为根据电量变化推测值.", ""]
    for target in group["targets"]:
        daily, used, charged, days, by_day, coverage = compute_daily(
            conn, group["name"], target["name"], start.strftime(TS_FMT), now.strftime(TS_FMT), price)
        lines.append(target["name"])
        if len(days) < 2:
            lines.extend([f"  数据不足（{len(days)} 个自然日有成功记录）", ""])
            continue
        first, last = by_day[days[0]], by_day[days[-1]]
        span = (datetime.strptime(days[-1], DAY_FMT) - datetime.strptime(days[0], DAY_FMT)).days
        avg = used / span if span else 0
        remain = f"预计可用 {last / avg:.1f} 天" if avg > 0 else "日均消耗为 0"
        lines.append(f"  期初 {first:.2f} → 期末 {last:.2f} 度")
        lines.append(f"  期间用电 {used:.2f} 度，充值 {charged:.2f} 度")
        lines.append(f"  日均 {avg:.2f} 度，{remain}")
        lines.append(f"  数据覆盖：{len(days)}/{span + 1} 天（{coverage:.0%}）")
        lines.append("  每日统计：")
        for item in daily:
            tags = []
            if item["charged"] > 0:
                tags.append(f"充值 {item['charged']:.2f} 度")
            if item["gap"] > 1:
                tags.append(f"跨 {item['gap']} 天合计")
            suffix = f"（{'；'.join(tags)}）" if tags else ""
            lines.append(f"    {item['day'][5:]}：{item['used']:.2f} 度{suffix}")
        lines.append("")
    return "\n".join(lines).rstrip()


def recent_prediction(conn, group_name, name, lookback_days, min_valid_days):
    """与报告共用同一套日均口径，避免简报和报告出现两个不同的日均值。"""
    end = datetime.now()
    start = (end - timedelta(days=lookback_days + 2)).strftime(TS_FMT)
    _daily, used, _charged, days, by_day, _coverage = compute_daily(
        conn, group_name, name, start, end.strftime(TS_FMT), 0.0)
    if len(days) < max(2, min_valid_days):
        return None
    span = (datetime.strptime(days[-1], DAY_FMT) - datetime.strptime(days[0], DAY_FMT)).days
    if span <= 0:
        return None
    avg = used / span
    latest = by_day[days[-1]]
    return (latest / avg if avg > 0 else None, avg, latest)


def alert_raise(conn, group, cfg, now, key, state_value, message, dry_run):
    """推送激活类告警，推送成功后记录状态；失败则保持原状态等待下次重试。"""
    if not notify(group, message, dry_run, int(cfg.get("timeout_seconds", 15))):
        return False
    if not dry_run:
        set_state(conn, key, group["name"], state_value, now_text(now))
    return True


def alert_resolve(conn, group, cfg, now, key, message, dry_run, notify_enabled=True):
    """解除告警：开启恢复通知时先推送、成功后再落状态；关闭时直接落状态。"""
    if notify_enabled and not notify(group, message, dry_run, int(cfg.get("timeout_seconds", 15))):
        return False
    if not dry_run:
        set_state(conn, key, group["name"], "ok", now_text(now))
    return True


def maybe_digest(cfg, conn, now, group, results, dry_run):
    notify_cfg = cfg.get("notify", {})
    if not notify_cfg.get("digest_enabled", False):
        return
    key, st = "__digest__", get_state(conn, "__digest__", group["name"])
    interval = max(1, min(30, int(notify_cfg.get("digest_interval_days", 2))))
    if st and (now - parse_ts(st[1])).total_seconds() < interval * 86400:
        return
    lines = [f"【简报 {now:%Y-%m-%d %H:%M}】{group['name']}"]
    pred_cfg = cfg.get("prediction", {})
    for result in results:
        if not result["ok"]:
            lines.append(f"{result['name']}：采集失败")
            continue
        threshold = result["threshold_kwh"]
        flag = "（余量偏低）" if result["kwh"] < threshold else ""
        line = f"{result['name']}：剩余 {result['kwh']:.2f} 度{flag}"
        if pred_cfg.get("enabled", True):
            prediction = recent_prediction(conn, group["name"], result["name"],
                                           int(pred_cfg.get("lookback_days", 7)),
                                           int(pred_cfg.get("min_valid_days", 3)))
            if prediction and prediction[0] is not None:
                line += f"；近期日均 {prediction[1]:.2f} 度，预计可用 {prediction[0]:.1f} 天"
        lines.append(line)
    if notify(group, "\n".join(lines), dry_run, int(cfg.get("timeout_seconds", 15))):
        set_state(conn, key, group["name"], "sent", now_text(now))


def maybe_threshold_alert(cfg, conn, now, group, results, dry_run):
    ncfg = cfg.get("notify", {})
    if not ncfg.get("threshold_alert_enabled", False):
        return
    hysteresis = max(0.0, float(ncfg.get("threshold_hysteresis_kwh", 0)))
    for r in results:
        if not r["ok"]:
            continue
        key = f"threshold:{r['name']}"
        st = get_state(conn, key, group["name"])
        was_low = bool(st and st[0] == "low")
        now_low = r["kwh"] < r["threshold_kwh"] if not was_low else r["kwh"] < r["threshold_kwh"] + hysteresis
        if now_low and not was_low:
            message = (f"【电量不足告警 {now:%Y-%m-%d %H:%M}】{group['name']}\n"
                       f"{r['name']}：剩余 {r['kwh']:.2f} 度，预警阈值 {r['threshold_kwh']:.2f} 度")
            alert_raise(conn, group, cfg, now, key, "low", message, dry_run)
        elif was_low and r["kwh"] >= r["threshold_kwh"] + hysteresis:
            message = f"【电量恢复通知】{group['name']}\n{r['name']}：当前剩余 {r['kwh']:.2f} 度，已恢复至安全区间。"
            alert_resolve(conn, group, cfg, now, key, message, dry_run,
                          ncfg.get("threshold_recovery_enabled", True))


def maybe_failure_alert(cfg, conn, now, group, results, dry_run):
    ncfg = cfg.get("notify", {})
    limit = max(1, int(ncfg.get("fail_alert_after", 2)))
    repeat_h = max(0, float(ncfg.get("fail_repeat_hours", 12)))
    for r in results:
        key = f"failure:{r['name']}"
        st = get_state(conn, key, group["name"])
        if not r["ok"]:
            streak = r["fail_streak"]
            should_send = streak >= limit and (not st or st[0] != "active" or
                          (repeat_h and (now - parse_ts(st[1])).total_seconds() >= repeat_h * 3600))
            if should_send:
                message = f"【采集失败告警】{group['name']}\n{r['name']}：连续失败 {streak} 次。最近错误：{r['err']}"
                alert_raise(conn, group, cfg, now, key, "active", message, dry_run)
        elif st and st[0] == "active":
            message = f"【采集恢复通知】{group['name']}\n{r['name']}：已恢复采集，当前剩余 {r['kwh']:.2f} 度。"
            alert_resolve(conn, group, cfg, now, key, message, dry_run,
                          ncfg.get("recovery_alert_enabled", True))


def maybe_anomaly_alert(cfg, conn, now, group, results, dry_run):
    acfg = cfg.get("anomaly", {})
    if not acfg.get("enabled", False):
        return
    max_rate = float(acfg.get("max_usage_per_hour", 2.0))
    for r in results:
        if not r["ok"]:
            continue
        key = f"anomaly:{r['name']}"
        st = get_state(conn, key, group["name"])
        prev = previous_ok_row(conn, group["name"], r["name"])
        reasons = []
        if r["kwh"] == 0 and acfg.get("notify_on_zero", True):
            reasons.append("剩余电量为 0")
        if prev:
            prev_dt = parse_ts(prev["ts"])
            hours = (now - prev_dt).total_seconds() / 3600
            delta = float(prev["kwh"]) - r["kwh"]
            if delta < -EPS and acfg.get("notify_on_sudden_increase", True):
                reasons.append(f"电量增加 {abs(delta):.2f} 度，可能发生充值或数据修正")
            elif hours > 0 and delta / hours > max_rate:
                reasons.append(f"用电速率约 {delta / hours:.2f} 度/小时，超过配置阈值 {max_rate:.2f}")
        if reasons and (not st or st[0] != "active"):
            message = f"【用电数据异常提醒】{group['name']}\n{r['name']}：" + "；".join(reasons)
            alert_raise(conn, group, cfg, now, key, "active", message, dry_run)
        elif not reasons and st and st[0] == "active":
            message = f"【用电异常解除通知】{group['name']}\n{r['name']}：本次采集未发现此前异常，当前剩余 {r['kwh']:.2f} 度。"
            alert_resolve(conn, group, cfg, now, key, message, dry_run,
                          acfg.get("recovery_alert_enabled", True))


def check_stale(cfg, conn, now, dry_run):
    """同时监控有过成功记录和从未成功过的电表。"""
    stale_h = float(cfg.get("notify", {}).get("stale_hours", 48))
    if stale_h <= 0:
        return
    for group in cfg["groups"]:
        messages, stale_targets = [], []
        for target in group["targets"]:
            name = target["name"]
            row = last_ok_row(conn, group["name"], name)
            key = f"stale:{name}"
            st = get_state(conn, key, group["name"])
            if row:
                reference_ts = row["ts"]
                gap = (now - parse_ts(reference_ts)).total_seconds() / 3600
                if gap <= stale_h:
                    if st and st[0] == "active" and parse_ts(reference_ts) > parse_ts(st[1]) and not dry_run:
                        set_state(conn, key, group["name"], "recovered", now_text(now))
                    continue
            else:
                first_key = f"first_seen:{name}"
                first = get_state(conn, first_key, group["name"])
                if not first:
                    if not dry_run:
                        set_state(conn, first_key, group["name"], "watching", now_text(now))
                    continue
                reference_ts = first[1]
                gap = (now - parse_ts(reference_ts)).total_seconds() / 3600
                if gap <= stale_h:
                    continue
            if st and st[0] == "active" and parse_ts(st[1]) >= parse_ts(reference_ts):
                continue
            status = "从未成功采集" if not row else f"最后成功 {reference_ts}"
            messages.append(f"{name}：已 {gap:.1f} 小时未成功采集，{status}")
            stale_targets.append(name)
        if messages:
            msg = f"【监控中断告警】{group['name']}\n" + "\n".join(messages)
            if notify(group, msg, dry_run, int(cfg.get("timeout_seconds", 15))):
                for name in stale_targets:
                    set_state(conn, f"stale:{name}", group["name"], "active", now_text(now))


def maybe_send_reports(cfg, conn, now, dry_run):
    report_dir = resolve(cfg.get("report_dir", "reports"))
    price = float(cfg.get("charge_price_per_kwh", 0.55))
    for report in cfg.get("reports", []):
        if not report.get("enabled", True):
            continue
        for group in cfg["groups"]:
            key = f"report:{report['name']}"
            st = get_state(conn, key, group["name"])
            if not st:
                # 新安装先建立周期起点，避免第一天就发送只有零散数据的周报/月报。
                if not dry_run:
                    set_state(conn, key, group["name"], "waiting", now_text(now))
                logging.info("%s尚未到首个统计周期，已记录起始时间", report["name"])
                continue
            due = (now - parse_ts(st[1])).total_seconds() >= int(report["period_days"]) * 86400
            if not due:
                continue
            message = build_report(group, report, conn, now, price)
            if not dry_run:
                report_dir.mkdir(parents=True, exist_ok=True)
                filename = f"{report['name']}_{group['name']}_{now:%Y%m%d_%H%M%S}.txt"
                (report_dir / filename).write_text(message, encoding="utf-8")
            if notify(group, message, dry_run, int(cfg.get("timeout_seconds", 15))):
                set_state(conn, key, group["name"], "sent", now_text(now))


def backup_database(conn, db_path, cfg, now, dry_run):
    bcfg = cfg.get("database", {})
    if dry_run or not bcfg.get("backup_enabled", True) or not db_path.exists():
        return
    interval = max(1, int(bcfg.get("backup_interval_hours", 24)))
    st = get_state(conn, "__backup__", "__system__")
    if st and (now - parse_ts(st[1])).total_seconds() < interval * 3600:
        return
    backup_dir = resolve(bcfg.get("backup_dir", "backups"))
    backup_dir.mkdir(parents=True, exist_ok=True)
    target = backup_dir / f"meter_{now:%Y%m%d_%H%M%S}.db"
    dest = sqlite3.connect(target)
    try:
        conn.backup(dest)
    finally:
        dest.close()
    keep = max(1, int(bcfg.get("backup_keep", 14)))
    backups = sorted(backup_dir.glob("meter_*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in backups[keep:]:
        old.unlink(missing_ok=True)
    set_state(conn, "__backup__", "__system__", str(target.name), now_text(now))
    logging.info("数据库备份完成：%s", target)


def fetch_kwh(url, target, timeout, attempts=3, delay=2.0):
    """查询单个电表；502、超时等瞬时错误自动重试，返回 (电量, 最后错误)。"""
    err = "未执行"
    for i in range(max(1, attempts)):
        try:
            response = post_form(url, {"lh": target["lh"], "fj": target["fj"]}, timeout)
            kwh = parse_kwh(response)
            if kwh is not None:
                return kwh, None
            err = f"响应无法解析：{response[:100]!r}"
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
        if i + 1 < attempts:
            logging.warning("%s 第 %d 次采集失败（%s），%g 秒后重试",
                            target.get("name", "未知电表"), i + 1, err, delay)
            time.sleep(delay)
    return None, err


def collect_group(cfg, conn, group, now, dry_run):
    url = cfg["base_url"].rstrip("/") + "/SJ/sydl.shtml"
    timeout = int(cfg.get("timeout_seconds", 15))
    attempts = max(1, int(cfg.get("retry_attempts", 3)))
    delay = max(0.0, float(cfg.get("retry_delay_seconds", 2)))
    results = []
    for target in group["targets"]:
        kwh, err = fetch_kwh(url, target, timeout, attempts, delay)
        ok = kwh is not None
        if not dry_run:
            save_record(conn, now_text(now), group, target, kwh, ok, err)
        streak = consecutive_failures(conn, group["name"], target["name"]) if not ok else 0
        if not dry_run and ok:
            streak = 0
        logging.info("[%s] %s：%s", group["name"], target["name"],
                     f"{kwh:.2f} 度" if ok else f"采集失败：{err}")
        results.append({"name": target["name"], "kwh": kwh, "ok": ok, "err": err,
                        "fail_streak": streak, "threshold_kwh": float(target.get("threshold_kwh", 0))})
    return results


def log_health(cfg, conn, now):
    total = success = 0
    stale_h = float(cfg.get("notify", {}).get("stale_hours", 48))
    for group in cfg["groups"]:
        for target in group["targets"]:
            total += 1
            row = last_ok_row(conn, group["name"], target["name"])
            if row:
                success += 1
                age = (now - parse_ts(row["ts"])).total_seconds() / 3600
                if age > stale_h:
                    logging.warning("健康检查：%s/%s 最近成功采集距今 %.1f 小时", group["name"], target["name"], age)
    logging.info("健康检查：监控组 %d，电表 %d，已有成功历史 %d；数据库连接正常",
                 len(cfg["groups"]), total, success)


def run_once(cfg, dry_run=False, preview_report=False):
    now = datetime.now()
    db_path = resolve(cfg.get("db_path", "meter.db"))
    conn = connect_db(db_path, readonly=dry_run and db_path.exists())
    try:
        if not dry_run:
            init_db(conn)
        elif not table_exists(conn, "meter"):
            init_db(conn)  # 仅在内存数据库中初始化
        if not dry_run and not preview_report:
            backup_database(conn, db_path, cfg, now, dry_run)
        collecting = in_window(now, cfg["run_window"]) and not preview_report
        if collecting:
            for group in cfg["groups"]:
                results = collect_group(cfg, conn, group, now, dry_run)
                maybe_failure_alert(cfg, conn, now, group, results, dry_run)
                maybe_threshold_alert(cfg, conn, now, group, results, dry_run)
                maybe_anomaly_alert(cfg, conn, now, group, results, dry_run)
                maybe_digest(cfg, conn, now, group, results, dry_run)
        else:
            logging.info("当前不在采集窗口，跳过采集；继续执行周期任务和中断检查")
        if preview_report:
            for report in cfg.get("reports", []):
                for group in cfg["groups"]:
                    print("\n" + build_report(group, report, conn, now,
                                                float(cfg.get("charge_price_per_kwh", 0.55))))
        else:
            check_stale(cfg, conn, now, dry_run)
            maybe_send_reports(cfg, conn, now, dry_run)
        if not dry_run:
            conn.commit()
        log_health(cfg, conn, now)
    finally:
        conn.close()


def send_report_now(cfg, name, dry_run=False):
    """手动推送指定报告：立即按当前数据生成并发送，成功后重置该报告的周期起点。"""
    now = datetime.now()
    report = next((r for r in cfg.get("reports", []) if r.get("name") == name), None)
    if report is None:
        names = "、".join(str(r.get("name", "")) for r in cfg.get("reports", [])) or "（未配置）"
        logging.error("没有名为「%s」的报告，当前可用：%s", name, names)
        return 1
    db_path = resolve(cfg.get("db_path", "meter.db"))
    conn = connect_db(db_path, readonly=dry_run and db_path.exists())
    try:
        if not table_exists(conn, "meter"):
            init_db(conn)
        price = float(cfg.get("charge_price_per_kwh", 0.55))
        report_dir = resolve(cfg.get("report_dir", "reports"))
        sent = failed = 0
        for group in cfg["groups"]:
            message = build_report(group, report, conn, now, price)
            if not dry_run:
                report_dir.mkdir(parents=True, exist_ok=True)
                filename = f"{name}_{group['name']}_{now:%Y%m%d_%H%M%S}.txt"
                (report_dir / filename).write_text(message, encoding="utf-8")
            if notify(group, message, dry_run, int(cfg.get("timeout_seconds", 15))):
                set_state(conn, f"report:{name}", group["name"], "sent", now_text(now))
                sent += 1
            else:
                failed += 1
        if dry_run:
            logging.info("预演完成：未推送、未写文件、未重置周期")
            return 0
        conn.commit()
        logging.info("「%s」手动推送完成：成功 %d 组，失败 %d 组", name, sent, failed)
        return 0 if failed == 0 else 1
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser(description="宿舍电费余量监控")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG))
    parser.add_argument("--dry-run", action="store_true", help="只预览，不写数据库、不推送")
    parser.add_argument("--preview-report", action="store_true", help="打印报告，不推送、不更新状态")
    parser.add_argument("--send-report", nargs="?", const="周报", metavar="名称",
                        help="立即推送指定报告（默认周报），成功后重置该报告周期")
    parser.add_argument("--test-feishu", action="store_true", help="向各组发送测试消息")
    parser.add_argument("--check-config", action="store_true", help="检查配置并退出")
    args = parser.parse_args()
    load_dotenv()
    cfg = load_config(Path(args.config))
    setup_logging(resolve(cfg.get("log_path", "meter_monitor.log")), cfg)
    if args.check_config:
        for group in cfg["groups"]:
            logging.info("配置正常：%s，%d 个电表", group["name"], len(group["targets"]))
            if not webhook_for(group):
                logging.warning("宿舍组 %s 尚未配置飞书 Webhook", group["name"])
        return
    if args.test_feishu:
        for group in cfg["groups"]:
            send_feishu(webhook_for(group), f"【电费监控】测试消息 {group['name']} {now_text()}",
                        int(cfg.get("timeout_seconds", 15)))
        return
    if args.send_report:
        sys.exit(send_report_now(cfg, args.send_report, args.dry_run))
    run_once(cfg, dry_run=args.dry_run, preview_report=args.preview_report)


if __name__ == "__main__":
    main()
