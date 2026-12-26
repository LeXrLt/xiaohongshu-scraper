"""演唱会生命周期推送逻辑（日常事件快讯 + 每周 30 天演出日历）。

职责：
1. 从 concerts_unified / concert_occurrences_unified 及 raw_data 提取结构化信号：
   - 是否取消（状态或标题标注）
   - 预售/公售开票时间（Ticketmaster presales / onSale、HKT 倒计时字段）
   - 票务状态分级（available / upcoming_sale / sold_out / cancelled / unknown）
2. 日常 4 类事件触发收集（无 T-3d 提醒，零改表复用 push_records 幂等去重）：
   - new: 新官宣未取消活动
   - onsale_soon: 未来 48h 内即将开票
   - remind_14d: 开演前 (7d, 14d] 窗口、仍有可购票且非近期新官宣
   - anomalies: 取消 / 加场 / 回流可购（兼容旧版无快照的 push_records，避免冷启动误报）
3. 每周 30 天演出日历收集（按 ISO 周去重，保留暂售罄并过滤已取消，折叠远期演出）。
4. 确定性 Markdown 模板渲染（可选顶部 1~2 句 AI 导语，失败静默回退）。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
from typing import Any
from zoneinfo import ZoneInfo

import push_records

DISPLAY_TZ = ZoneInfo("Asia/Shanghai")
SG_TZ = ZoneInfo("Asia/Singapore")
HK_TZ = ZoneInfo("Asia/Hong_Kong")

ONSALE_SOON_HOURS = 48
REMIND_14D_MIN_DAYS = 7
REMIND_14D_MAX_DAYS = 14
NEW_TO_REMIND_COOLDOWN_DAYS = 5
LEGACY_EXTRA_SHOW_LOOKBACK_DAYS = 3
WEEKLY_WINDOW_DAYS = 30
WEEKLY_SALES_WINDOW_DAYS = 14

REGION_HK_MO = "香港 / 澳门"
REGION_SG = "新加坡"
REGION_OTHER = "其他演出"
REGION_ORDER = (REGION_HK_MO, REGION_SG, REGION_OTHER)

_REGION_HEADERS = {
    REGION_HK_MO: "### 🇭🇰 香港 / 澳门",
    REGION_SG: "### 🇸🇬 新加坡",
    REGION_OTHER: "### 🌏 其他地区",
}

_SOURCE_TO_REGION = {
    "hkt.hkticketing.com": REGION_HK_MO,
    "ticketmaster.sg": REGION_SG,
}

_CANCELLED_TITLE_RE = re.compile(
    r"(\[\s*cancell?ed\s*\]|\bcancell?ed\b|已取消|演出取消|演唱會取消|演唱会取消)",
    re.IGNORECASE,
)

_TM_SALE_START_RE = re.compile(
    r"Sale\s+starts?\s+on\s+(\d{1,2}\s+[A-Za-z]{3}\s+\d{4}\s*(?:\([^)]+\))?\s*\d{1,2}:\d{2}\s*(?:am|pm))",
    re.IGNORECASE,
)


def _normalize_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _as_utc(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    return _parse_datetime_utc(value)


def _parse_raw_data(raw_data: Any) -> dict[str, Any]:
    if isinstance(raw_data, dict):
        return raw_data
    if isinstance(raw_data, str) and raw_data.strip():
        try:
            parsed = json.loads(raw_data)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


def _parse_datetime_utc(value: Any, default_tz: ZoneInfo = DISPLAY_TZ) -> datetime | None:
    """解析 ISO 8601、Unix 秒/毫秒时间戳或 Ticketmaster 开售文案为 UTC datetime。"""
    if value is None or isinstance(value, bool):
        return None

    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=default_tz).astimezone(timezone.utc)
        return value.astimezone(timezone.utc)

    if isinstance(value, (int, float)):
        ts = float(value)
        if ts >= 1e12:
            ts /= 1000.0
        if ts >= 1e9:
            try:
                return datetime.fromtimestamp(ts, tz=timezone.utc)
            except (OverflowError, OSError, ValueError):
                return None
        return None

    text = str(value).strip()
    if not text:
        return None

    # 纯数字字符串时间戳
    if re.fullmatch(r"\d{10,13}(?:\.\d+)?", text):
        try:
            return _parse_datetime_utc(float(text), default_tz=default_tz)
        except ValueError:
            return None

    # ISO 8601（兼容尾随 Z）
    iso_candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(iso_candidate)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=default_tz)
        return dt.astimezone(timezone.utc)
    except ValueError:
        pass

    # Ticketmaster 倒计时文案日期，如 "05 Jan 2027 (Tue.) 12:00 pm"
    cleaned = re.sub(r"\([^)]*\)", " ", text)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    for fmt in ("%d %b %Y %I:%M %p", "%d %b %Y %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(cleaned, fmt).replace(tzinfo=default_tz).astimezone(timezone.utc)
        except ValueError:
            continue
    return None


def _short_title(title: str, max_len: int = 42) -> str:
    compact = re.sub(r"\s+", " ", title or "").strip()
    if len(compact) <= max_len:
        return compact
    return compact[: max_len - 1].rstrip() + "…"


def _format_date_summary(upcoming_occurrences: list[dict[str, Any]]) -> str:
    if not upcoming_occurrences:
        return ""
    dts = [
        dt.astimezone(DISPLAY_TZ)
        for o in upcoming_occurrences
        if (dt := _as_utc(o.get("start_at"))) is not None
    ]
    if not dts:
        return ""
    dts.sort()
    first = dts[0]
    last = dts[-1]
    count = len(dts)
    if count == 1:
        return first.strftime("%m-%d")
    if first.date() == last.date():
        return f"{first.strftime('%m-%d')} ({count}场)"
    date_range = f"{first.strftime('%m-%d')} ~ {last.strftime('%m-%d')}"
    if count > 3:
        return f"{date_range} ({count}场)"
    return date_range


def _region_for_source(source: str) -> str:
    return _SOURCE_TO_REGION.get(str(source or "").strip().lower(), REGION_OTHER)


def _best_link(
    concert: dict[str, Any],
    upcoming_occurrences: list[dict[str, Any]],
) -> tuple[str, str]:
    for occ in upcoming_occurrences:
        ticket_status = str(occ.get("ticket_status") or "").strip().lower()
        ticket_url = str(occ.get("ticket_url") or "").strip()
        if ticket_status == "available" and ticket_url:
            return ticket_url, "购票"
    event_url = str(concert.get("event_url") or "").strip()
    if event_url:
        return event_url, "详情"
    for occ in upcoming_occurrences:
        ticket_url = str(occ.get("ticket_url") or "").strip()
        if ticket_url:
            return ticket_url, "详情"
    return "", ""


def is_concert_cancelled(
    concert: dict[str, Any],
    occurrences: list[dict[str, Any]] | None = None,
) -> bool:
    """判断演出是否已取消（依据主表状态、标题标记或全部场次取消；排除被正式项目替代的旧 HKT 预热公告）。"""
    status = str(concert.get("status") or "").strip().lower()
    concert_id = str(concert.get("concert_id") or "").strip()
    if status == "cancelled":
        return True
    title = str(concert.get("title") or "")
    if _CANCELLED_TITLE_RE.search(title):
        return True
    # HKT 预热公告在正式项目上线后会被 reconcile_superseded_news_concerts 标记为 ended + 场次 cancelled，不属于真实取消。
    if concert_id.startswith("hkt:news:") and status == "ended":
        return False
    occs = occurrences or []
    if status != "ended" and occs and all(str(o.get("status") or "").strip().lower() == "cancelled" for o in occs):
        return True
    return False


def extract_sale_windows(
    concert: dict[str, Any],
    now: datetime | None = None,
) -> dict[str, Any]:
    """从raw_data提取预售/公售开票时间窗口，返回所有去重后的开票点及下一个未来开票点。"""
    current_now = _normalize_now(now)
    source = str(concert.get("source") or "").strip().lower()
    raw = _parse_raw_data(concert.get("raw_data"))
    candidates: list[dict[str, Any]] = []

    if source == "ticketmaster.sg":
        data_layer = raw.get("data_layer") if isinstance(raw.get("data_layer"), dict) else {}
        games = data_layer.get("games") if isinstance(data_layer.get("games"), list) else []
        for game in games:
            if not isinstance(game, dict):
                continue
            presales = game.get("presales") if isinstance(game.get("presales"), list) else []
            for sale in presales:
                if not isinstance(sale, dict):
                    continue
                dt = _parse_datetime_utc(sale.get("presaleStartDatetime"), default_tz=SG_TZ)
                if dt is None:
                    continue
                label = str(sale.get("presaleName") or "开售").strip() or "开售"
                candidates.append({"start_at": dt, "label": label})

        # Fallback：从 calendar_events.events[].onSale 的倒计时文本提取
        if not candidates:
            cal = raw.get("calendar_events") if isinstance(raw.get("calendar_events"), dict) else {}
            events = cal.get("events") if isinstance(cal.get("events"), list) else []
            for ev in events:
                if not isinstance(ev, dict):
                    continue
                onsale_html = str(ev.get("onSale") or "")
                match = _TM_SALE_START_RE.search(onsale_html)
                if not match:
                    continue
                dt = _parse_datetime_utc(match.group(1), default_tz=SG_TZ)
                if dt is not None:
                    candidates.append({"start_at": dt, "label": "开售"})

    elif source == "hkt.hkticketing.com":
        project = raw.get("project") if isinstance(raw.get("project"), dict) else {}
        events = raw.get("events") if isinstance(raw.get("events"), list) else None
        if events is None:
            events = project.get("eventVoList") if isinstance(project.get("eventVoList"), list) else []

        field_specs = (
            ("privilegeCodeStartTime", "优先购票"),
            ("waitingroomOnSaleTime", "候补室/开售"),
            ("countDownEndTimeMillis", "开售"),
            ("countDownEndTime", "开售"),
            ("saleStartTime", "开售"),
        )
        containers = [project, *[ev for ev in events if isinstance(ev, dict)]]
        for container in containers:
            for key, label in field_specs:
                val = container.get(key)
                if val in (None, "", 0, "0"):
                    continue
                dt = _parse_datetime_utc(val, default_tz=HK_TZ)
                if dt is not None:
                    candidates.append({"start_at": dt, "label": label})

    # 去重并按时间升序排列
    seen: set[tuple[datetime, str]] = set()
    all_sales: list[dict[str, Any]] = []
    for item in candidates:
        key = (item["start_at"], item["label"])
        if key in seen:
            continue
        seen.add(key)
        all_sales.append(item)
    all_sales.sort(key=lambda x: (x["start_at"], x["label"]))

    future_sales = [item for item in all_sales if item["start_at"] > current_now]
    return {
        "all_sales": all_sales,
        "next_sale": future_sales[0] if future_sales else None,
    }


def classify_ticket_state(
    concert: dict[str, Any],
    upcoming_occurrences: list[dict[str, Any]],
    now: datetime | None = None,
) -> dict[str, Any]:
    """根据取消状态、未来场次票态与开票时间分级，避免把待开票误标为暂售罄。"""
    current_now = _normalize_now(now)
    sale_info = extract_sale_windows(concert, now=current_now)
    next_sale = sale_info["next_sale"]
    total_upcoming = len(upcoming_occurrences)
    available_count = sum(
        1
        for occ in upcoming_occurrences
        if str(occ.get("ticket_status") or "").strip().lower() == "available"
    )

    if is_concert_cancelled(concert, upcoming_occurrences):
        return {
            "state": "cancelled",
            "badge": "已取消",
            "available_count": 0,
            "total_upcoming": total_upcoming,
            "next_sale": next_sale,
        }

    if total_upcoming == 0:
        return {
            "state": "unknown",
            "badge": "待更新",
            "available_count": 0,
            "total_upcoming": 0,
            "next_sale": next_sale,
        }

    if available_count > 0:
        badge = "🟢部分有票" if available_count < total_upcoming else "🟢有票"
        return {
            "state": "available",
            "badge": badge,
            "available_count": available_count,
            "total_upcoming": total_upcoming,
            "next_sale": next_sale,
        }

    if next_sale is not None:
        local_sale = next_sale["start_at"].astimezone(DISPLAY_TZ)
        return {
            "state": "upcoming_sale",
            "badge": f"🟡待开票({local_sale.strftime('%m-%d %H:%M')})",
            "available_count": 0,
            "total_upcoming": total_upcoming,
            "next_sale": next_sale,
        }

    return {
        "state": "sold_out",
        "badge": "⚪暂售罄",
        "available_count": 0,
        "total_upcoming": total_upcoming,
        "next_sale": None,
    }


def build_concert_snapshot(
    concert: dict[str, Any],
    upcoming_occurrences: list[dict[str, Any]],
    ticket_info: dict[str, Any],
) -> dict[str, Any]:
    """构造写入 push_records.payload_snapshot 的确定性基线快照（不依赖易抖动的 source_hash）。"""
    return {
        "title": str(concert.get("title") or ""),
        "occurrence_ids": sorted(
            str(occ["occurrence_id"])
            for occ in upcoming_occurrences
            if occ.get("occurrence_id")
        ),
        "ticket_state": str(ticket_info.get("state") or "unknown"),
        "cancelled": ticket_info.get("state") == "cancelled",
    }


def _load_concerts_with_occurrences(
    conn,
    now: datetime,
) -> list[dict[str, Any]]:
    cur = conn.execute(
        """SELECT concert_id, source, title, artist_name, venue_name, city, country,
                  event_url, image_url, source_hash, raw_data, status,
                  first_seen_at, last_seen_at, updated_at
           FROM concerts_unified
           ORDER BY updated_at DESC"""
    )
    concerts = [dict(row) for row in cur.fetchall()]
    if not concerts:
        return []

    concert_ids = [c["concert_id"] for c in concerts]
    cur = conn.execute(
        """SELECT occurrence_id, concert_id, start_at, display_date, venue_name,
                  ticket_url, ticket_status, status, first_seen_at
           FROM concert_occurrences_unified
           WHERE concert_id = ANY(%s)
           ORDER BY start_at ASC""",
        (concert_ids,),
    )
    occ_map: dict[str, list[dict[str, Any]]] = {}
    for row in cur.fetchall():
        occ = dict(row)
        occ_map.setdefault(occ["concert_id"], []).append(occ)

    enriched: list[dict[str, Any]] = []
    for c in concerts:
        cid = c["concert_id"]
        all_occs = occ_map.get(cid, [])
        upcoming_occs = [
            occ
            for occ in all_occs
            if str(occ.get("status") or "").strip().lower() == "upcoming"
            and (dt := _as_utc(occ.get("start_at"))) is not None
            and dt > now
        ]
        future_occs = [
            occ
            for occ in all_occs
            if (dt := _as_utc(occ.get("start_at"))) is not None and dt > now
        ]
        first_upcoming_start = _as_utc(upcoming_occs[0]["start_at"]) if upcoming_occs else None
        cancelled = is_concert_cancelled(c, all_occs)
        ticket_info = classify_ticket_state(c, upcoming_occs, now=now)
        best_url, link_label = _best_link(c, upcoming_occs)
        region = _region_for_source(c.get("source") or "")

        enriched.append({
            **c,
            "all_occurrences": all_occs,
            "upcoming_occurrences": upcoming_occs,
            "future_occurrences": future_occs,
            "first_upcoming_start": first_upcoming_start,
            "cancelled": cancelled,
            "ticket_info": ticket_info,
            "snapshot": build_concert_snapshot(c, upcoming_occs, ticket_info),
            "region": region,
            "best_url": best_url,
            "link_label": link_label,
            "date_summary": _format_date_summary(upcoming_occs),
            "short_title": _short_title(c.get("title") or "演出"),
        })

    return enriched


def _is_success_record(rec: dict[str, Any] | None) -> bool:
    return bool(rec and rec.get("push_status") == push_records.STATUS_SUCCESS)


def _snapshot_of(rec: dict[str, Any] | None) -> dict[str, Any]:
    if not rec:
        return {}
    snap = rec.get("payload_snapshot")
    if isinstance(snap, dict):
        return snap
    if isinstance(snap, str) and snap.strip():
        try:
            parsed = json.loads(snap)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


def collect_daily_concert_alerts(
    conn,
    channel: str = "feishu",
    limit: int | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """收集日常 4 类演唱会推送事件及待同步的基线快照。"""
    current_now = _normalize_now(now)
    today_local = current_now.astimezone(DISPLAY_TZ).strftime("%Y-%m-%d")
    concerts = _load_concerts_with_occurrences(conn, now=current_now)

    base_records = push_records.get_push_records_by_type(conn, push_records.ENTITY_TYPE_CONCERT, channel=channel)
    onsale_records = push_records.get_push_records_by_type(conn, push_records.ENTITY_TYPE_CONCERT_ONSALE, channel=channel)
    remind_records = push_records.get_push_records_by_type(conn, push_records.ENTITY_TYPE_CONCERT_REMIND_14D, channel=channel)
    cancelled_records = push_records.get_push_records_by_type(conn, push_records.ENTITY_TYPE_CONCERT_CANCELLED, channel=channel)
    extra_records = push_records.get_push_records_by_type(conn, push_records.ENTITY_TYPE_CONCERT_EXTRA_SHOW, channel=channel)
    back_records = push_records.get_push_records_by_type(conn, push_records.ENTITY_TYPE_CONCERT_BACK_ON_SALE, channel=channel)

    new_items: list[dict[str, Any]] = []
    onsale_soon_items: list[dict[str, Any]] = []
    remind_14d_items: list[dict[str, Any]] = []
    cancelled_items: list[dict[str, Any]] = []
    extra_show_items: list[dict[str, Any]] = []
    back_on_sale_items: list[dict[str, Any]] = []
    baseline_updates: list[tuple[str, dict[str, Any]]] = []

    unpushed_new_ids: set[str] = set()
    for c in concerts:
        cid = c["concert_id"]
        base_rec = base_records.get(cid)
        status = str(c.get("status") or "").strip().lower()
        has_upcoming = bool(c["upcoming_occurrences"])
        has_any_occ = bool(c["all_occurrences"])
        if (base_rec is None or base_rec.get("push_status") == push_records.STATUS_PENDING) and status != "ended" and not c["cancelled"] and (has_upcoming or not has_any_occ):
            unpushed_new_ids.add(cid)
            new_items.append(c)

    # new 按 updated_at DESC
    new_items.sort(key=lambda x: _as_utc(x.get("updated_at")) or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    if limit is not None:
        new_items = new_items[:limit]

    for c in concerts:
        cid = c["concert_id"]
        base_rec = base_records.get(cid)
        is_base_pushed = _is_success_record(base_rec)
        snap = _snapshot_of(base_rec)
        ticket_info = c["ticket_info"]
        current_snap = c["snapshot"]
        has_upcoming = bool(c["upcoming_occurrences"])
        has_future = bool(c["future_occurrences"])
        next_sale = ticket_info.get("next_sale")
        first_start = c["first_upcoming_start"]

        # 2. 即将开票（48 小时内）
        if cid not in unpushed_new_ids and not c["cancelled"] and has_upcoming and next_sale is not None:
            delta_sale = next_sale["start_at"] - current_now
            if timedelta(0) < delta_sale <= timedelta(hours=ONSALE_SOON_HOURS):
                sale_date_local = next_sale["start_at"].astimezone(DISPLAY_TZ).strftime("%Y-%m-%d")
                dedup_id = f"{cid}:{sale_date_local}"
                if not _is_success_record(onsale_records.get(dedup_id)):
                    onsale_soon_items.append({
                        **c,
                        "alert_entity_id": dedup_id,
                        "sale_start_at": next_sale["start_at"],
                        "sale_label": next_sale["label"],
                    })

        # 3. 开演前 14 天提醒（严格 > 7d 且 <= 14d，无 T-3d）
        if (
            cid not in unpushed_new_ids
            and not c["cancelled"]
            and has_upcoming
            and ticket_info["state"] == "available"
            and first_start is not None
        ):
            delta_show = first_start - current_now
            last_pushed = _as_utc(base_rec.get("last_pushed_at")) if base_rec else None
            cooldown_ok = last_pushed is None or (current_now - last_pushed) >= timedelta(days=NEW_TO_REMIND_COOLDOWN_DAYS)
            if (
                timedelta(days=REMIND_14D_MIN_DAYS) < delta_show <= timedelta(days=REMIND_14D_MAX_DAYS)
                and cooldown_ok
                and not _is_success_record(remind_records.get(cid))
            ):
                remind_14d_items.append({
                    **c,
                    "alert_entity_id": cid,
                    "days_until_show": max(1, int((delta_show.total_seconds() + 86399) // 86400)),
                })

        # 4. 关键异动（仅针对已成功推送过的演出）
        if is_base_pushed:
            triggered_anomaly = False

            # 4a. 取消（仅针对仍有未来场次的演出）
            if c["cancelled"] and has_future:
                if not _is_success_record(cancelled_records.get(cid)):
                    cancelled_items.append({
                        **c,
                        "alert_entity_id": cid,
                    })
                    triggered_anomaly = True

            # 4b. 加场（新增未来场次）
            if not c["cancelled"] and has_upcoming:
                baseline_occ_ids = snap.get("occurrence_ids")
                if isinstance(baseline_occ_ids, list):
                    known_ids = {str(x) for x in baseline_occ_ids}
                    added_occs = [
                        occ for occ in c["upcoming_occurrences"]
                        if str(occ.get("occurrence_id")) not in known_ids
                    ]
                else:
                    # 旧版记录没有 occurrence_ids 快照，冷启动仅认可近期新增场次以防历史误报
                    last_pushed = _as_utc(base_rec.get("last_pushed_at")) if base_rec else None
                    lookback_cutoff = current_now - timedelta(days=LEGACY_EXTRA_SHOW_LOOKBACK_DAYS)
                    cutoff = max(last_pushed + timedelta(minutes=5), lookback_cutoff) if last_pushed else lookback_cutoff
                    added_occs = [
                        occ for occ in c["upcoming_occurrences"]
                        if (seen_at := _as_utc(occ.get("first_seen_at"))) is not None and seen_at > cutoff
                    ]

                if added_occs:
                    added_ids = sorted(str(occ["occurrence_id"]) for occ in added_occs)
                    added_hash = hashlib.sha1(",".join(added_ids).encode("utf-8")).hexdigest()[:12]
                    dedup_id = f"{cid}:{added_hash}"
                    if not _is_success_record(extra_records.get(dedup_id)):
                        extra_show_items.append({
                            **c,
                            "alert_entity_id": dedup_id,
                            "added_occurrences": added_occs,
                        })
                        triggered_anomaly = True

            # 4c. 回流可购（由 sold_out / upcoming_sale 转为 available）
            if not c["cancelled"] and has_upcoming:
                prev_state = snap.get("ticket_state")
                if prev_state in ("sold_out", "upcoming_sale") and ticket_info["state"] == "available":
                    dedup_id = f"{cid}:{today_local}"
                    if not _is_success_record(back_records.get(dedup_id)):
                        back_on_sale_items.append({
                            **c,
                            "alert_entity_id": dedup_id,
                            "prev_ticket_state": prev_state,
                        })
                        triggered_anomaly = True

            # 同步旧快照或非告警状态变化（如 available -> sold_out）
            if not triggered_anomaly and (has_upcoming or (c["cancelled"] and has_future)):
                needs_seed = not isinstance(snap.get("occurrence_ids"), list) or "ticket_state" not in snap
                if needs_seed or snap != current_snap:
                    baseline_updates.append((cid, current_snap))

    # 各分桶排序与限流
    onsale_soon_items.sort(key=lambda x: x["sale_start_at"])
    remind_14d_items.sort(key=lambda x: x["first_upcoming_start"])
    cancelled_items.sort(key=lambda x: x["first_upcoming_start"] or _as_utc(x.get("updated_at")) or current_now)
    extra_show_items.sort(key=lambda x: x["first_upcoming_start"] or current_now)
    back_on_sale_items.sort(key=lambda x: x["first_upcoming_start"] or current_now)

    if limit is not None:
        onsale_soon_items = onsale_soon_items[:limit]
        remind_14d_items = remind_14d_items[:limit]
        cancelled_items = cancelled_items[:limit]
        extra_show_items = extra_show_items[:limit]
        back_on_sale_items = back_on_sale_items[:limit]

    total_alerts = (
        len(new_items)
        + len(onsale_soon_items)
        + len(remind_14d_items)
        + len(cancelled_items)
        + len(extra_show_items)
        + len(back_on_sale_items)
    )

    return {
        "now": current_now,
        "total_alerts": total_alerts,
        "new": new_items,
        "onsale_soon": onsale_soon_items,
        "remind_14d": remind_14d_items,
        "cancelled": cancelled_items,
        "extra_show": extra_show_items,
        "back_on_sale": back_on_sale_items,
        "baseline_updates": baseline_updates,
    }


def collect_weekly_concert_digest(
    conn,
    channel: str = "feishu",
    window_days: int = WEEKLY_WINDOW_DAYS,
    sales_window_days: int = WEEKLY_SALES_WINDOW_DAYS,
    force: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """收集每周 30 天港新演出日历数据（含未来 14 天即将开票远期演出）。"""
    current_now = _normalize_now(now)
    now_local = current_now.astimezone(DISPLAY_TZ)
    iso_year, iso_week, _ = now_local.isocalendar()
    digest_id = f"{iso_year}-W{iso_week:02d}"
    already_pushed = push_records.is_pushed(
        conn,
        push_records.ENTITY_TYPE_CONCERT_WEEKLY_DIGEST,
        digest_id,
        channel=channel,
    )

    window_end = current_now + timedelta(days=window_days)
    sales_end = current_now + timedelta(days=sales_window_days)
    concerts = _load_concerts_with_occurrences(conn, now=current_now)

    groups: dict[str, list[dict[str, Any]]] = {region: [] for region in REGION_ORDER}
    upcoming_sales: list[dict[str, Any]] = []
    beyond_30d: list[dict[str, Any]] = []

    for c in concerts:
        if c["cancelled"] or not c["upcoming_occurrences"]:
            continue
        first_start = c["first_upcoming_start"]
        if first_start is None:
            continue

        next_sale = c["ticket_info"].get("next_sale")
        if next_sale is not None and current_now < next_sale["start_at"] <= sales_end:
            upcoming_sales.append({
                **c,
                "sale_start_at": next_sale["start_at"],
                "sale_label": next_sale["label"],
            })

        if first_start <= window_end:
            groups[c["region"]].append(c)
        else:
            beyond_30d.append(c)

    for region in REGION_ORDER:
        groups[region].sort(key=lambda x: x["first_upcoming_start"])
    upcoming_sales.sort(key=lambda x: x["sale_start_at"])
    beyond_30d.sort(key=lambda x: x["first_upcoming_start"])

    all_30d = [c for region in REGION_ORDER for c in groups[region]]
    available_30d = sum(1 for c in all_30d if c["ticket_info"]["state"] == "available")

    beyond_samples: list[str] = []
    for c in beyond_30d[:5]:
        label = str(c.get("artist_name") or "").strip() or _short_title(c.get("title") or "", max_len=20)
        if label and label not in beyond_samples:
            beyond_samples.append(label)

    return {
        "now": current_now,
        "digest_id": digest_id,
        "already_pushed": already_pushed,
        "force": force,
        "window_days": window_days,
        "window_start": now_local.strftime("%m/%d"),
        "window_end": window_end.astimezone(DISPLAY_TZ).strftime("%m/%d"),
        "upcoming_sales": upcoming_sales,
        "groups": groups,
        "total_30d": len(all_30d),
        "available_30d": available_30d,
        "beyond_30d_count": len(beyond_30d),
        "beyond_30d_samples": beyond_samples,
    }


def default_daily_concert_intro(bundle: dict[str, Any]) -> str:
    parts: list[str] = []
    anomalies = len(bundle["cancelled"]) + len(bundle["extra_show"]) + len(bundle["back_on_sale"])
    if anomalies:
        parts.append(f"异动 {anomalies} 场")
    if bundle["onsale_soon"]:
        parts.append(f"即将开票 {len(bundle['onsale_soon'])} 场")
    if bundle["new"]:
        parts.append(f"新官宣 {len(bundle['new'])} 场")
    if bundle["remind_14d"]:
        parts.append(f"两周内开唱 {len(bundle['remind_14d'])} 场")
    return "今日演出关键节点：" + "、".join(parts) + "。"


def default_weekly_concert_intro(digest: dict[str, Any]) -> str:
    parts = [f"未来 {digest['window_days']} 天港新共有 **{digest['total_30d']}** 场演出（其中 **{digest['available_30d']}** 场可购票）"]
    if digest["upcoming_sales"]:
        parts.append(f"近期有 **{len(digest['upcoming_sales'])}** 场即将开票")
    return "，".join(parts) + "。"


def _format_link(url: str, label: str) -> str:
    if not url:
        return ""
    return f" · [{label or '详情'}]({url})"


def _format_venue(concert: dict[str, Any]) -> str:
    venue = str(concert.get("venue_name") or "").strip()
    city = str(concert.get("city") or "").strip()
    if venue:
        return venue
    return city or "待公布"


def _render_daily_concert_line(concert: dict[str, Any], prefix: str = "") -> str:
    date_part = f"`{concert['date_summary']}` " if concert.get("date_summary") else ""
    venue_part = f" · {_format_venue(concert)}" if concert.get("venue_name") or concert.get("city") else ""
    badge = concert["ticket_info"]["badge"]
    link = _format_link(concert.get("best_url") or "", concert.get("link_label") or "详情")
    return f"- {prefix}{date_part}**{concert['short_title']}**{venue_part} · {badge}{link}"


def render_daily_concert_markdown(bundle: dict[str, Any], intro: str = "") -> str:
    """渲染日常 4 类演唱会动态卡片 Markdown。"""
    lines: list[str] = [intro.strip() or default_daily_concert_intro(bundle)]

    has_anomalies = bool(bundle["cancelled"] or bundle["extra_show"] or bundle["back_on_sale"])
    if has_anomalies:
        lines.append("")
        lines.append("### 🚨 重要异动（取消 / 加场 / 开票）")
        for c in bundle["cancelled"]:
            link = _format_link(c.get("event_url") or c.get("best_url") or "", "详情")
            lines.append(f"- **[已取消]** `{c['region']}` {c['short_title']}{link}")
        for c in bundle["extra_show"]:
            added_dates = " / ".join(
                dt.astimezone(DISPLAY_TZ).strftime("%m-%d")
                for o in c["added_occurrences"]
                if (dt := _as_utc(o.get("start_at"))) is not None
            )
            extra_tag = f"加场 {added_dates}" if added_dates else f"新增 {len(c['added_occurrences'])} 场"
            link = _format_link(c.get("best_url") or "", c.get("link_label") or "详情")
            lines.append(f"- **[{extra_tag}]** `{c['region']}` **{c['short_title']}** · {_format_venue(c)} · {c['ticket_info']['badge']}{link}")
        for c in bundle["back_on_sale"]:
            link = _format_link(c.get("best_url") or "", c.get("link_label") or "购票")
            lines.append(f"- **[重新有票]** `{c['region']}` **{c['short_title']}** · {_format_venue(c)} · {c['ticket_info']['badge']}{link}")

    if bundle["onsale_soon"]:
        lines.append("")
        lines.append("### 🎟️ 即将开票（48 小时内开抢）")
        for c in bundle["onsale_soon"]:
            sale_str = c["sale_start_at"].astimezone(DISPLAY_TZ).strftime("%m-%d %H:%M")
            sale_label = c.get("sale_label") or "开售"
            show_date = f"（演出 {c['date_summary']}）" if c.get("date_summary") else ""
            link = _format_link(c.get("event_url") or c.get("best_url") or "", "查看")
            lines.append(f"- `{sale_str} {sale_label}` **{c['short_title']}** · {c['region']}{show_date}{link}")

    if bundle["new"]:
        lines.append("")
        lines.append("### 🆕 新官宣演唱会")
        for region in REGION_ORDER:
            region_items = [c for c in bundle["new"] if c["region"] == region]
            if not region_items:
                continue
            lines.append(f"**{region}**")
            for c in region_items:
                lines.append(_render_daily_concert_line(c))

    if bundle["remind_14d"]:
        lines.append("")
        lines.append("### ⏰ 两周内开唱（目前有票）")
        for c in bundle["remind_14d"]:
            lines.append(_render_daily_concert_line(c, prefix=f"`{c['days_until_show']}天后` "))

    return "\n".join(lines).strip()


def render_weekly_concert_markdown(digest: dict[str, Any], intro: str = "") -> str:
    """渲染每周 30 天港新演出日历 Markdown（确定性单行列表 + 可选导语）。"""
    lines: list[str] = [intro.strip() or default_weekly_concert_intro(digest)]

    if digest["upcoming_sales"]:
        lines.append("")
        lines.append("### 🎟️ 近期即将开票（记得定闹钟）")
        for c in digest["upcoming_sales"]:
            sale_str = c["sale_start_at"].astimezone(DISPLAY_TZ).strftime("%m-%d %H:%M")
            show_part = f" · 演出 {c['date_summary']}" if c.get("date_summary") else ""
            link = _format_link(c.get("event_url") or c.get("best_url") or "", "查看")
            lines.append(f"- `{sale_str} 开售` **{c['short_title']}**（{c['region']}{show_part}）{link}")

    for region in REGION_ORDER:
        region_items = digest["groups"].get(region) or []
        if not region_items:
            continue
        lines.append("")
        lines.append(f"{_REGION_HEADERS[region]}（未来 {digest['window_days']} 天 · {len(region_items)} 场）")
        for c in region_items:
            date_part = f"`{c['date_summary']}` " if c.get("date_summary") else ""
            link = _format_link(c.get("best_url") or "", c.get("link_label") or "详情")
            lines.append(f"- {date_part}**{c['short_title']}** · {_format_venue(c)} · {c['ticket_info']['badge']}{link}")

    if digest["beyond_30d_count"] > 0:
        sample_text = f"（如 {'、'.join(digest['beyond_30d_samples'])} 等）" if digest["beyond_30d_samples"] else ""
        lines.append("")
        lines.append(f"> 📌 {digest['window_days']} 天后还有 **{digest['beyond_30d_count']}** 场远期演出{sample_text}，临近或开票前再提醒。")

    return "\n".join(lines).strip()


def format_daily_concert_stats(bundle: dict[str, Any]) -> str:
    parts: list[str] = []
    if bundle["new"]:
        parts.append(f"新官宣 {len(bundle['new'])}")
    if bundle["onsale_soon"]:
        parts.append(f"将开票 {len(bundle['onsale_soon'])}")
    if bundle["remind_14d"]:
        parts.append(f"14天提醒 {len(bundle['remind_14d'])}")
    anomalies = len(bundle["cancelled"]) + len(bundle["extra_show"]) + len(bundle["back_on_sale"])
    if anomalies:
        parts.append(f"异动 {anomalies}")
    return "演唱会动态: " + " / ".join(parts) if parts else "演唱会动态: 0"


def sync_concert_baselines(
    conn,
    baseline_updates: list[tuple[str, dict[str, Any]]],
    channel: str = "feishu",
    commit: bool = True,
) -> int:
    """刷新已推送演出的基线快照（不改 last_pushed_at），用于旧数据平滑过渡。"""
    if not baseline_updates:
        return 0
    for concert_id, snapshot in baseline_updates:
        push_records.update_payload_snapshot(
            conn,
            entity_type=push_records.ENTITY_TYPE_CONCERT,
            entity_id=concert_id,
            payload_snapshot=snapshot,
            channel=channel,
            commit=False,
        )
    if commit:
        conn.commit()
    return len(baseline_updates)


def record_daily_concert_push_success(
    conn,
    bundle: dict[str, Any],
    channel: str = "feishu",
) -> None:
    """原子提交日常演唱会推送的各阶段记录与基线快照。"""
    snapshot_updates: dict[str, dict[str, Any]] = {}

    for c in bundle["new"]:
        push_records.mark_push_success(
            conn,
            entity_type=push_records.ENTITY_TYPE_CONCERT,
            entity_id=c["concert_id"],
            channel=channel,
            entity_updated_at=c.get("updated_at"),
            content_hash=c.get("source_hash") or "",
            payload_snapshot=c["snapshot"],
            commit=False,
        )

    for c in bundle["onsale_soon"]:
        push_records.mark_push_success(
            conn,
            entity_type=push_records.ENTITY_TYPE_CONCERT_ONSALE,
            entity_id=c["alert_entity_id"],
            channel=channel,
            entity_updated_at=c.get("updated_at"),
            payload_snapshot={"title": c.get("title") or "", "sale_start_at": c["sale_start_at"].isoformat()},
            commit=False,
        )

    for c in bundle["remind_14d"]:
        push_records.mark_push_success(
            conn,
            entity_type=push_records.ENTITY_TYPE_CONCERT_REMIND_14D,
            entity_id=c["alert_entity_id"],
            channel=channel,
            entity_updated_at=c.get("updated_at"),
            payload_snapshot={"title": c.get("title") or "", "date_summary": c.get("date_summary") or ""},
            commit=False,
        )

    for c in bundle["cancelled"]:
        push_records.mark_push_success(
            conn,
            entity_type=push_records.ENTITY_TYPE_CONCERT_CANCELLED,
            entity_id=c["alert_entity_id"],
            channel=channel,
            entity_updated_at=c.get("updated_at"),
            payload_snapshot={"title": c.get("title") or ""},
            commit=False,
        )
        snapshot_updates[c["concert_id"]] = c["snapshot"]

    for c in bundle["extra_show"]:
        push_records.mark_push_success(
            conn,
            entity_type=push_records.ENTITY_TYPE_CONCERT_EXTRA_SHOW,
            entity_id=c["alert_entity_id"],
            channel=channel,
            entity_updated_at=c.get("updated_at"),
            payload_snapshot={"title": c.get("title") or "", "added_count": len(c["added_occurrences"])},
            commit=False,
        )
        snapshot_updates[c["concert_id"]] = c["snapshot"]

    for c in bundle["back_on_sale"]:
        push_records.mark_push_success(
            conn,
            entity_type=push_records.ENTITY_TYPE_CONCERT_BACK_ON_SALE,
            entity_id=c["alert_entity_id"],
            channel=channel,
            entity_updated_at=c.get("updated_at"),
            payload_snapshot={"title": c.get("title") or "", "prev_state": c.get("prev_ticket_state") or ""},
            commit=False,
        )
        snapshot_updates[c["concert_id"]] = c["snapshot"]

    for cid, snap in bundle.get("baseline_updates", []):
        snapshot_updates.setdefault(cid, snap)

    for cid, snap in snapshot_updates.items():
        push_records.update_payload_snapshot(
            conn,
            entity_type=push_records.ENTITY_TYPE_CONCERT,
            entity_id=cid,
            payload_snapshot=snap,
            channel=channel,
            commit=False,
        )

    conn.commit()


def record_daily_concert_push_failed(
    conn,
    bundle: dict[str, Any],
    error_message: str,
    channel: str = "feishu",
) -> None:
    """记录日常演唱会推送失败状态。"""
    mapping = (
        ("new", push_records.ENTITY_TYPE_CONCERT, lambda c: c["concert_id"]),
        ("onsale_soon", push_records.ENTITY_TYPE_CONCERT_ONSALE, lambda c: c["alert_entity_id"]),
        ("remind_14d", push_records.ENTITY_TYPE_CONCERT_REMIND_14D, lambda c: c["alert_entity_id"]),
        ("cancelled", push_records.ENTITY_TYPE_CONCERT_CANCELLED, lambda c: c["alert_entity_id"]),
        ("extra_show", push_records.ENTITY_TYPE_CONCERT_EXTRA_SHOW, lambda c: c["alert_entity_id"]),
        ("back_on_sale", push_records.ENTITY_TYPE_CONCERT_BACK_ON_SALE, lambda c: c["alert_entity_id"]),
    )
    for bucket, entity_type, id_fn in mapping:
        for item in bundle.get(bucket, []):
            push_records.mark_push_failed(
                conn,
                entity_type=entity_type,
                entity_id=id_fn(item),
                error_message=error_message,
                channel=channel,
                commit=False,
            )
    conn.commit()
