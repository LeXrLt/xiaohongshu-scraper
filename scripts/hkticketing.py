"""HKT 香港快達票演唱會抓取器。

网站是动态 SPA，列表和详情数据由公开 JSON GET 接口提供。浏览器上下文只用于
完成站点的 Baxia 校验并共享必要的会话状态；本模块不会登录、调用购票流程或发送
任何写请求。

常用命令::

    python scripts/hkticketing.py crawl --max-pages 20
    python scripts/hkticketing.py crawl --restart
    python scripts/hkticketing.py list --limit 100

抓取进度保存在 ``xhs_crawl_state`` 的 ``hkticketing:concerts`` 任务中。HKT 数据写入
独立的 ``hkticketing_concerts`` / ``hkticketing_concert_occurrences`` 表，再由统一视图
提供给 API、MCP 和推送模块。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import shutil
import sys
import time
import unicodedata
from collections.abc import Collection, Sequence
from datetime import datetime, timezone
from html import unescape
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urljoin
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
load_dotenv(ROOT / ".env", encoding="utf-8")

import xhs_storage  # noqa: E402
from concert_storage import (  # noqa: E402
    ConcertDetail,
    mark_started_occurrences as _mark_started_occurrences,
    upsert_concert as _upsert_concert,
)
from database import Connection, connect  # noqa: E402

SITE_BASE_URL = "https://hkt.hkticketing.com"
SITE_ALL_EVENTS_URL = f"{SITE_BASE_URL}/#/allEvents/index"
# 保留首页常量供已有调用方兼容；抓取入口使用全量演出页。
SITE_HOME_URL = f"{SITE_BASE_URL}/hant/#/home"
SITE_DETAIL_URL = f"{SITE_BASE_URL}/hant/#/allEvents/detail?projectId={{project_token}}"
SITE_NEWS_DETAIL_URL = f"{SITE_BASE_URL}/hant/#/news/detail/0/{{news_id}}"
TICKET_URL = f"{SITE_BASE_URL}/hant/#/allEvents/detail/selectTicket?activityId={{project_token}}"
API_BASE_URL = os.getenv("HKTICKETING_API_BASE_URL", "https://rest-sig.imaitix.com").rstrip("/")
LANG_TYPE = "3"
NEWS_TEMPLATE_ID = "176"
CONCERT_CATEGORY_NAME = "演唱會"
CONCERT_CATEGORY_NAMES = {"演唱會", "演唱会"}
SOURCE = "hkt.hkticketing.com"
TASK_ID = "hkticketing:concerts"
TASK_TYPE = "hkticketing_concerts"
TARGET_ID = "concerts"
CONCERTS_TABLE = "hkticketing_concerts"
OCCURRENCES_TABLE = "hkticketing_concert_occurrences"
HONG_KONG_TZ = ZoneInfo("Asia/Hong_Kong")

_SIGNATURE_EXCLUDED_PARAMS = {"langType"}
_COEUS_SPECIAL_PATHS = (
    "/user/loginUser",
    "/pro/projects",
    "/pro/eventDiscount",
    "/pro/prices",
    "/order/detail",
    "/user/userCenter",
    "/user/getDis",
    "/region/getRegionsByParentId",
    "/user/addBearer",
    "/user/modifyDis",
    "/user/modifyUser",
    "/user/userInfoGroupDesensitization",
    "/user/modifyUserBrief",
)


def _collapse(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _normalize_title(value: Any) -> str:
    title = unicodedata.normalize("NFKC", _collapse(value)).casefold()
    return "".join(c for c in title if not c.isspace() and not unicodedata.category(c).startswith("P"))


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        value = value.replace(tzinfo=HONG_KONG_TZ)
    return value.astimezone(timezone.utc)


def _html_text(value: Any) -> str:
    """将 HKT 项目详情 HTML 转成可搜索的正文，去除脚本和样式。"""
    text = str(value or "")
    text = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", " ", text, flags=re.I | re.S)
    text = re.sub(
        r"<(?:br|hr|/p|/div|/li|/pre|/h[1-6])\b[^>]*>",
        "\n",
        text,
        flags=re.I,
    )
    text = re.sub(r"<[^>]+>", " ", text)
    text = unescape(text).replace("\xa0", " ")
    lines = [_collapse(line) for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def _parse_timestamp(value: Any) -> datetime | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        stamp = float(value)
    else:
        text = _collapse(value)
        if not re.fullmatch(r"\d{9,}(?:\.\d+)?", text):
            return None
        stamp = float(text)
    if stamp > 10_000_000_000:
        stamp /= 1000
    try:
        return datetime.fromtimestamp(stamp, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


_TIME_RANGE_SEPARATOR = re.compile(r"至|\s+to\s+|\s+-\s+|[–—]", re.IGNORECASE)
_DISPLAY_CLOCK = re.compile(
    r"(?P<period>上午|下午|中午|晚上|凌晨)?\s*(?P<hour>\d{1,2})"
    r"(?:\s*[時时](?:\s*(?:(?P<cn_minute>\d{1,2})\s*分?|正))?"
    r"|:\s*(?P<minute>\d{1,2})|(?=\s*(?:AM|PM)))"
    r"(?:\s*(?P<meridiem>AM|PM))?",
    re.IGNORECASE,
)


def _parse_chinese_datetime(value: Any, *, require_time: bool = False) -> datetime | None:
    """解析 HKT 中英文演出时间，未标注时区时使用香港时间。"""
    timestamp = _parse_timestamp(value)
    if timestamp is not None:
        return timestamp
    if value is None:
        return None
    text = _TIME_RANGE_SEPARATOR.split(unicodedata.normalize("NFKC", _collapse(value)), maxsplit=1)[0]
    text = re.sub(r"\s*\((?:星期.|[a-z]{3,9})\)\s*", " ", text, flags=re.IGNORECASE).strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if require_time and len(text) <= 10:
            return None
        return _utc(parsed)
    except ValueError:
        pass

    date_match = re.search(
        r"(?P<year>\d{4})\s*(?:年|[-/.])\s*(?P<month>\d{1,2})\s*(?:月|[-/.])\s*"
        r"(?P<day>\d{1,2})\s*(?:日)?",
        text,
    )
    if not date_match:
        clock = "%H:%M"
        if text.upper().endswith(("AM", "PM")):
            text = re.sub(r"(?<=\d)([AP]M)$", r" \1", text, flags=re.IGNORECASE)
            clock = "%I:%M %p" if ":" in text else "%I %p"
        for date in ("%d %b %Y", "%d %B %Y", "%b %d, %Y", "%B %d, %Y"):
            try:
                return _utc(datetime.strptime(text, f"{date} {clock}"))
            except ValueError:
                continue
        return None
    year = int(date_match.group("year"))
    month = int(date_match.group("month"))
    day = int(date_match.group("day"))
    clock = text[date_match.end():].strip()
    if require_time:
        # CMS 的日期栏目有时写着“演出时间待定”，不能补成午夜场次。
        time_match = _DISPLAY_CLOCK.fullmatch(clock)
        if date_match.start() != 0 or not time_match:
            return None
    else:
        time_match = _DISPLAY_CLOCK.search(clock)
    hour = 0
    minute = 0
    if time_match:
        hour = int(time_match.group("hour"))
        minute = int(time_match.group("minute") or time_match.group("cn_minute") or 0)
        period = (time_match.group("period") or time_match.group("meridiem") or "").upper()
        if period and hour > 12:
            return None
        if period in {"下午", "晚上", "PM"} and hour < 12:
            hour += 12
        elif period in {"上午", "凌晨", "AM"} and hour == 12:
            hour = 0
        elif period == "中午" and hour == 0:
            hour = 12
    try:
        local = datetime(year, month, day, hour, minute, tzinfo=HONG_KONG_TZ)
    except ValueError:
        return None
    return local.astimezone(timezone.utc)


def _parse_event_start(event: dict[str, Any], project: dict[str, Any]) -> datetime | None:
    for key in ("eventCaption", "eventStartTime", "eventOriginalStartTime", "startTime"):
        parsed = _parse_chinese_datetime(event.get(key))
        if parsed is not None:
            return parsed
    return _parse_chinese_datetime(project.get("startTime"))


def _parse_event_end(event: dict[str, Any], start_at: datetime) -> datetime | None:
    for key in ("eventEndTime", "eventOriginalEndTime"):
        parsed = _parse_chinese_datetime(event.get(key))
        if parsed is not None and parsed > start_at:
            return parsed
    return None


def _occurrence_id(concert_id: str, source_event_id: str) -> str:
    raw = "\0".join((concert_id, source_event_id))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _promoter(project_detail: str) -> str:
    text = _html_text(project_detail)
    for line in text.splitlines():
        match = re.match(r"^\s*(?:主辦|主办)\s*[:：﹕]\s*(.+?)\s*$", line)
        if match:
            return _collapse(match.group(1))
    match = re.search(r"(?:主辦|主办)\s*[:：﹕]\s*([^\n]+)", text)
    return _collapse(match.group(1)) if match else ""


def _ticket_status(event: dict[str, Any]) -> str:
    prices = event.get("priceVoList") or []
    sell_out_values = [p.get("sellOut") for p in prices if isinstance(p, dict) and isinstance(p.get("sellOut"), bool)]
    if event.get("sellOut") is True or sell_out_values and all(sell_out_values):
        return "unavailable"
    if event.get("sellOut") is False or any(value is False for value in sell_out_values):
        return "available"
    return "unknown"


def _json_hash(value: Any) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _signature_value(value: Any) -> Any:
    """按 HKT 前端 hecate 签名器的规则规范化参数。"""
    if isinstance(value, dict):
        return {
            str(key): _signature_value(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
        }
    if isinstance(value, list):
        return [_signature_value(item) for item in value]
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _hkt_signature(params: dict[str, Any], timestamp_ms: int) -> str:
    """生成页面请求使用的 hecate MD5 签名。

    HKT 的请求封装会在签名之后再把 langType 注入 URL，因此该参数不参与
    签名。其余参数先按键排序并转成字符串，再追加 epeius 时间戳。
    """
    normalized = _signature_value({
        key: value
        for key, value in params.items()
        if key not in _SIGNATURE_EXCLUDED_PARAMS and value is not None
    })
    if not isinstance(normalized, dict):
        raise TypeError("HKT 请求签名参数必须是对象")
    normalized["epeius"] = str(timestamp_ms)
    encoded = json.dumps(normalized, ensure_ascii=False, separators=(",", ":"))
    return hashlib.md5(encoded.encode("utf-8")).hexdigest()


_VOLATILE_HASH_KEYS = {
    "systemTime",
    "countDownEndTime",
    "countDownEndTimeMillis",
    "countDownShowDay",
    "countDownState",
    "saleCount",
    "goodCount",
    "marginCount",
}


def _stable_for_hash(value: Any) -> Any:
    """去掉接口中的倒计时/库存计数，避免每次抓取产生伪变化。"""
    if isinstance(value, dict):
        return {
            key: _stable_for_hash(item)
            for key, item in value.items()
            if key not in _VOLATILE_HASH_KEYS
        }
    if isinstance(value, list):
        return [_stable_for_hash(item) for item in value]
    return value


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return _collapse(value).casefold() in {"1", "true", "yes", "y"}


def is_concert_project(project: dict[str, Any]) -> bool:
    """校验分类筛选结果，显式排除停车场等已知非演唱会项目。"""
    type_name = _collapse(project.get("projectTypeName"))
    return type_name not in {"停車場", "停车场", "停车場", "停車场"}


def parse_project_list(payload: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        raise ValueError("HKT 项目列表响应缺少 data 对象")
    rows = data.get("dataList")
    if not isinstance(rows, list):
        raise ValueError("HKT 项目列表响应缺少 dataList 数组")
    projects = [row for row in rows if isinstance(row, dict) and row.get("projectToken") and is_concert_project(row)]
    return projects, data


def resolve_concert_category(payload: dict[str, Any]) -> str:
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise ValueError("HKT 分类响应缺少 data 数组")
    for row in rows:
        if isinstance(row, dict) and _collapse(row.get("projectTypeName")) in CONCERT_CATEGORY_NAMES:
            category_id = _collapse(row.get("projectTypeId"))
            if category_id:
                return category_id
    raise RuntimeError(f"HKT 分类列表中未找到 {CONCERT_CATEGORY_NAME}，已停止抓取")


def _category_project_count(payload: dict[str, Any], category_id: str) -> int | None:
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return None
    for row in rows:
        if not isinstance(row, dict) or _collapse(row.get("projectTypeId")) != category_id:
            continue
        value = row.get("saleProjectCount")
        try:
            count = int(value)
        except (TypeError, ValueError):
            return None
        return max(0, count)
    return None


def _validate_project_page(
    projects: list[dict[str, Any]],
    metadata: dict[str, Any],
    *,
    expected_total: int | None,
    page: int,
) -> None:
    """阻止被风控降级的短列表被误判为完整结果。"""
    total_row = metadata.get("totalRow")
    try:
        total_row_value = int(total_row) if total_row is not None else None
    except (TypeError, ValueError):
        total_row_value = None
    if expected_total is not None and total_row_value is not None and total_row_value != expected_total:
        raise RuntimeError(
            "HKT 演唱會列表总数校验失败："
            f"分类声明 {expected_total} 场，项目接口返回 {total_row_value} 场"
        )

    next_page = _as_bool(metadata.get("nextPage"))
    try:
        total_page = max(1, int(metadata.get("totalPage") or page))
    except (TypeError, ValueError):
        total_page = page
    if next_page and page >= total_page:
        raise RuntimeError(
            f"HKT 项目列表分页字段不一致：第 {page} 页已达到 totalPage={total_page}，"
            "但 nextPage 仍为 true"
        )
    if not next_page and page < total_page:
        raise RuntimeError(
            f"HKT 项目列表分页字段不一致：第 {page} 页未声明下一页，但 totalPage={total_page}"
        )
    raw_count = len(metadata.get("dataList", projects))
    if (
        page == 1
        and not next_page
        and expected_total is not None
        and expected_total != raw_count
    ):
        raise RuntimeError(
            "HKT 演唱會列表首屏数据不完整："
            f"分类声明 {expected_total} 场，首屏返回 {raw_count} 条"
        )


def parse_project_detail(
    project: dict[str, Any],
    *,
    now: datetime | None = None,
) -> ConcertDetail:
    token = _collapse(project.get("projectToken"))
    if not token:
        raise ValueError("HKT 项目详情缺少 projectToken")
    now_utc = _utc(now or datetime.now(timezone.utc))

    event_url = SITE_DETAIL_URL.format(project_token=token)
    ticket_url = TICKET_URL.format(project_token=token)
    venue = _collapse(project.get("siteName"))
    city = _collapse(project.get("cityName")) or "Hong Kong"
    description = _html_text(project.get("projectDetail"))
    occurrences: list[dict[str, Any]] = []
    seen_event_ids: set[str] = set()
    events = project.get("eventVoList") or []
    if not isinstance(events, list):
        raise ValueError("HKT 项目详情的 eventVoList 不是数组")
    for raw_event in events:
        if not isinstance(raw_event, dict):
            continue
        source_event_id = _collapse(raw_event.get("eventToken"))
        if not source_event_id or source_event_id in seen_event_ids:
            continue
        start_at = _parse_event_start(raw_event, project)
        if start_at is None or start_at <= now_utc:
            continue
        seen_event_ids.add(source_event_id)
        end_at = _parse_event_end(raw_event, start_at)
        occurrences.append({
            "occurrence_id": _occurrence_id(f"hkt:{token}", source_event_id),
            "source_event_id": source_event_id,
            "start_at": start_at,
            "end_at": end_at,
            "display_date": _collapse(raw_event.get("eventCaption")),
            "venue_name": venue,
            "ticket_url": ticket_url,
            "ticket_status": _ticket_status(raw_event),
            "status": "upcoming",
            "raw_data": raw_event,
        })

    raw_data = {
        "project": project,
        "source_url": event_url,
    }
    return ConcertDetail(
        concert_id=f"hkt:{token}",
        title=_collapse(project.get("projectName") or project.get("aliasName")) or f"hkt:{token}",
        artist_name="",
        artist_id="",
        promoter=_promoter(project.get("projectDetail")),
        category_name="Concerts",
        venue_name=venue,
        city=city,
        country="HK",
        event_url=event_url,
        image_url=(urljoin(SITE_BASE_URL, _collapse(project.get("imgUrl")))
                   if _collapse(project.get("imgUrl")) else ""),
        description=description,
        occurrences=tuple(occurrences),
        source_hash=_json_hash(_stable_for_hash(raw_data)),
        raw_data=raw_data,
    )


def parse_news_list(payload: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    data = payload.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("dataList"), list):
        raise ValueError("HKT 公告列表响应缺少 data.dataList 数组")
    return [row for row in data["dataList"] if isinstance(row, dict) and row.get("newsId")], data


_NOTICE_KEYWORDS = (
    "取消", "退票", "退款", "延期", "補場", "补场", "特別公告", "特别公告",
    "cancellation", "refund", "postponed", "rescheduled",
)
_NON_CONCERT_KEYWORDS = (
    "泊車", "泊车", "停車場", "停车场", "取票機", "取票机", "等候區", "等候区",
    "購票指南", "购票指南", "攻略", "指南", "parking", "kiosk", "waiting room", "guide",
    "馬術", "马术", "寵物", "宠物", "籃球", "篮球", "乒乓球", "馬拉松", "马拉松",
    "市集", "工作坊", "增運班", "horse show", "pet fest", "basketball", "workshop",
)


def is_concert_news(news: dict[str, Any], *, excluded_titles: Collection[str] = ()) -> bool:
    """按公告标题与开头排除非演出内容，具体场地、未来场次由详情解析校验。"""
    title = _collapse(news.get("newsTitle") or news.get("shareTitle")).casefold()
    normalized = _normalize_title(title)
    if not normalized or any(keyword in title for keyword in _NON_CONCERT_KEYWORDS):
        return False
    if normalized in excluded_titles or any(_normalize_title(other) == normalized for other in excluded_titles):
        return False
    opening = _html_text(news.get("newsContent")).casefold().splitlines()[:3]
    return not any(keyword in line for line in (title, *opening) for keyword in _NOTICE_KEYWORDS)


_NEWS_HEADING = re.compile(
    r"^(?:(?P<dates>(?:節目|节目)?演出日期(?:及時間|及时间)?|Date\s*&\s*Time|Show Dates?)"
    r"|(?P<venue>(?:(?:節目|节目)?演出)?地[點点]|Venue)"
    r"|(?P<sale>(?:公開發售|公开发售)(?:日期)?|Public Sale(?: Date)?)"
    r"|(?P<other>票價|票价|節目介紹|节目介绍|節目簡介|节目简介|購票須知|购票须知|取票方式"
    r"|入場安排|入场安排|座位圖|座位图|主辦|主办|Ticket Prices?))"
    r"(?:\s*[:：﹕]\s*|\s+|$)",
    re.IGNORECASE,
)


def _news_sections(description: str) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {"dates": [], "venue": [], "sale": []}
    section = None
    for line in description.splitlines():
        heading = _NEWS_HEADING.match(line)
        if heading:
            section = heading.lastgroup
            line = line[heading.end():].strip()
        elif re.match(r"^[^\d:：﹕]{1,40}[:：﹕]", line):
            # 其余有标题的栏目（如其他发售安排）同样结束上一段。
            section = None
        if section in sections and line:
            sections[section].append(line)
    return sections


def _news_occurrences(
    lines: list[str], news_id: str, venue: str, sale_date: str, now_utc: datetime,
) -> tuple[dict[str, Any], ...]:
    occurrences = {}
    for line in lines:
        parts = _TIME_RANGE_SEPARATOR.split(line, maxsplit=1)
        start_at = _parse_chinese_datetime(parts[0], require_time=True)
        if start_at is None or start_at <= now_utc:
            continue
        source_event_id = f"news:{news_id}:{start_at:%Y%m%dT%H%MZ}"
        if source_event_id in occurrences:
            continue
        end_at = None
        if len(parts) == 2 and parts[1].strip():
            end_text = parts[1].strip()
            end_at = _parse_chinese_datetime(end_text, require_time=True)
            if end_at is None:
                local_date = start_at.astimezone(HONG_KONG_TZ).date()
                end_at = _parse_chinese_datetime(f"{local_date} {end_text}", require_time=True)
            if end_at is not None and end_at <= start_at:
                end_at = None
        occurrences[source_event_id] = {
            "occurrence_id": _occurrence_id(f"hkt:news:{news_id}", source_event_id),
            "source_event_id": source_event_id,
            "start_at": start_at,
            "end_at": end_at,
            "display_date": line,
            "venue_name": venue,
            "ticket_url": "",
            "ticket_status": "coming_soon",
            "status": "upcoming",
            "raw_data": {"news_id": news_id, "display_date": line, "public_sale_date": sale_date},
        }
    return tuple(occurrences.values())


def parse_news_detail(
    news: dict[str, Any], *, now: datetime | None = None, excluded_titles: Collection[str] = (),
) -> ConcertDetail | None:
    news_id = _collapse(news.get("newsId"))
    if not news_id or not is_concert_news(news, excluded_titles=excluded_titles):
        return None
    content = news.get("newsContent")
    description = _html_text(content)
    sections = _news_sections(description)
    if not sections["venue"]:
        return None
    venue = sections["venue"][0]
    sale_date = sections["sale"][0] if sections["sale"] else ""
    now_utc = _utc(now or datetime.now(timezone.utc))
    occurrences = _news_occurrences(sections["dates"], news_id, venue, sale_date, now_utc)
    if not occurrences:
        return None

    title = _collapse(news.get("newsTitle") or news.get("shareTitle"))
    event_url = SITE_NEWS_DETAIL_URL.format(news_id=news_id)
    image = _collapse(news.get("imgUrl"))
    raw_data = {"news": news, "source_url": event_url, "source_kind": "cms_news", "public_sale_date": sale_date}
    return ConcertDetail(
        concert_id=f"hkt:news:{news_id}",
        title=title,
        artist_name="",
        artist_id="",
        promoter=_promoter(content),
        category_name="Concerts",
        venue_name=venue,
        city="澳門" if re.search(r"澳門|澳门|macau|macao", f"{title} {venue}", re.IGNORECASE) else "Hong Kong",
        country="HK",
        event_url=event_url,
        image_url=urljoin(SITE_BASE_URL, image) if image else "",
        description=description,
        occurrences=occurrences,
        source_hash=_json_hash(_stable_for_hash(raw_data)),
        raw_data=raw_data,
    )


class HkticketingBrowser:
    """使用项目独立的持久化 Chromium Profile 读取 HKT 公开接口。"""

    def __init__(
        self,
        *,
        headed: bool = False,
        timeout_ms: int = 60_000,
        request_delay_ms: tuple[int, int] = (1_000, 2_500),
    ) -> None:
        low, high = request_delay_ms
        if low < 0 or high < low:
            raise ValueError("request_delay_ms 必须是非负的 (最小值, 最大值) 区间")
        self.headed = headed
        self.timeout_ms = timeout_ms
        self.request_delay_ms = request_delay_ms
        self._pw = None
        self._context = None
        self.page = None
        self._user_agent = ""
        self._time_diff_ms = 0.0
        self._xsrf_token = ""
        self._xsrf_expires_at = 0.0
        self._mz_session = ""
        self._cna = ""

    def __enter__(self) -> "HkticketingBrowser":
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise RuntimeError("HKT 抓取需要 Playwright；请安装依赖并执行 playwright install chromium") from exc
        self._pw = sync_playwright().start()
        profile = Path(os.getenv("HKTICKETING_PROFILE_DIR", str(ROOT / "data" / "pw_profile_hkticketing")))
        profile.mkdir(parents=True, exist_ok=True)
        kwargs: dict[str, Any] = {
            "user_data_dir": str(profile),
            "headless": not self.headed,
            "locale": "zh-HK",
            "timezone_id": "Asia/Hong_Kong",
            "viewport": {"width": 1280, "height": 900},
        }
        executable = os.getenv("HKTICKETING_CHROMIUM_PATH", "").strip()
        if not executable:
            executable = shutil.which("chromium") or shutil.which("google-chrome") or ""
        if executable:
            kwargs["executable_path"] = executable
        if os.name != "nt":
            kwargs["args"] = ["--no-sandbox", "--disable-dev-shm-usage"]
        self._context = self._pw.chromium.launch_persistent_context(**kwargs)
        self._user_agent = ""
        self.page = self._context.pages[0] if self._context.pages else self._context.new_page()
        self.page.set_default_timeout(self.timeout_ms)
        try:
            self.page.goto(SITE_ALL_EVENTS_URL, wait_until="domcontentloaded", timeout=self.timeout_ms)
        except Exception:
            # Baxia 通过重导航完成验证；请求阶段会再次检查响应并重试。
            pass
        try:
            self.page.wait_for_timeout(3_000)
            self._refresh_request_context()
        except BaseException:
            self.__exit__(*sys.exc_info())
            raise
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._context is not None:
            self._context.close()
        if self._pw is not None:
            self._pw.stop()

    def _base_headers(self) -> dict[str, str]:
        if self.page is None:
            raise RuntimeError("浏览器尚未启动")
        if not self._user_agent:
            for attempt in range(3):
                try:
                    self._user_agent = self.page.evaluate("navigator.userAgent")
                    break
                except Exception as exc:
                    if attempt == 2 or "execution context was destroyed" not in str(exc).casefold():
                        raise
                    self.page.wait_for_timeout(1_500)
        referer = self.page.url.split("#", 1)[0]
        if not referer.startswith(SITE_BASE_URL):
            referer = f"{SITE_BASE_URL}/hant/"
        return {
            "Accept": "application/json, text/plain, */*",
            "Origin": SITE_BASE_URL,
            "Referer": referer,
            "User-Agent": self._user_agent,
        }

    def _refresh_request_context(self) -> None:
        """同步 HKT 页面使用的服务器时间、CSRF 和会话上下文。"""
        if self._context is None:
            raise RuntimeError("浏览器尚未启动")
        base_headers = self._base_headers()
        time_url = f"{API_BASE_URL}/system/time?_t={int(time.time() * 1000)}"
        time_response = self._context.request.get(
            time_url,
            headers=base_headers,
            timeout=self.timeout_ms,
        )
        if time_response.status >= 400:
            raise RuntimeError(f"HKT 服务器时间接口 HTTP {time_response.status}")
        try:
            server_seconds = float(time_response.text().strip())
        except (TypeError, ValueError) as exc:
            raise RuntimeError("HKT 服务器时间接口响应无效") from exc
        self._time_diff_ms = server_seconds * 1000 - time.time() * 1000

        csrf_response = self._context.request.get(
            f"{API_BASE_URL}/api/getCsrfToken",
            headers=base_headers,
            timeout=self.timeout_ms,
        )
        if csrf_response.status >= 400:
            raise RuntimeError(f"HKT CSRF 接口 HTTP {csrf_response.status}")
        try:
            csrf_payload = csrf_response.json()
        except Exception as exc:
            raise RuntimeError("HKT CSRF 接口响应不是 JSON") from exc
        csrf_data = csrf_payload.get("data") if isinstance(csrf_payload, dict) else None
        if not isinstance(csrf_data, dict):
            csrf_data = csrf_payload if isinstance(csrf_payload, dict) else {}
        token = _collapse(csrf_data.get("xsrfToken"))
        if not token:
            raise RuntimeError("HKT CSRF 接口未返回 xsrfToken")
        self._xsrf_token = token
        try:
            expire_seconds = max(1.0, float(csrf_data.get("expireTime") or 60))
        except (TypeError, ValueError):
            expire_seconds = 60.0
        self._xsrf_expires_at = time.time() + max(1.0, expire_seconds - 5.0)
        self._mz_session = _collapse(csrf_response.headers.get("x-mz-session")) or self._mz_session
        cookies = self._context.cookies(SITE_BASE_URL)
        self._cna = next(
            (
                _collapse(cookie.get("value"))
                for cookie in cookies
                if cookie.get("name") == "cna"
            ),
            "",
        )

    def _ensure_request_context(self) -> None:
        if not self._xsrf_token or time.time() >= self._xsrf_expires_at:
            self._refresh_request_context()

    def _signed_headers(
        self,
        path: str,
        params: dict[str, Any],
        *,
        project_token: str = "",
    ) -> dict[str, str]:
        self._ensure_request_context()
        timestamp_ms = int(time.time() * 1000 + self._time_diff_ms)
        headers = self._base_headers()
        headers.update({
            "_r": str(random.randrange(100)),
            "epeius": str(timestamp_ms),
            "hecate": _hkt_signature(params, timestamp_ms),
            "Site": "m",
            "coeus": (
                "10010"
                if any(marker in path for marker in _COEUS_SPECIAL_PATHS)
                else "10086"
            ),
        })
        if self._cna:
            headers["cna"] = self._cna
        if self._xsrf_token:
            headers["X-XSRF-TOKEN"] = self._xsrf_token
        if self._mz_session:
            headers["X-Mz-Session"] = self._mz_session
        if project_token:
            headers["project-id"] = project_token
        return headers

    def _request(self, path: str, params: dict[str, Any], *, attempt: int = 0) -> dict[str, Any]:
        if self._context is None or self.page is None:
            raise RuntimeError("浏览器尚未启动")
        query = urlencode({key: value for key, value in params.items() if value is not None})
        url = f"{API_BASE_URL}{path}?{query}" if query else f"{API_BASE_URL}{path}"
        project_token = _collapse(params.get("projectToken")) if path == "/api/pro/project" else ""
        headers = self._signed_headers(path, params, project_token=project_token)
        try:
            response = self._context.request.get(url, headers=headers, timeout=self.timeout_ms)
            if response.status >= 400:
                raise RuntimeError(f"HKT 接口 HTTP {response.status}: {path}")
            self._mz_session = _collapse(response.headers.get("x-mz-session")) or self._mz_session
            payload = response.json()
        except Exception as exc:
            if attempt < 2:
                self.page.wait_for_timeout(1_000)
                self._refresh_request_context()
                return self._request(path, params, attempt=attempt + 1)
            raise RuntimeError(f"HKT 接口请求失败: {path}: {exc}") from exc
        if not isinstance(payload, dict):
            raise RuntimeError(f"HKT 接口响应不是 JSON 对象: {path}")
        if payload.get("data") is None or "非法请求" in _collapse(payload.get("msg")):
            if attempt < 2:
                try:
                    self.page.goto(SITE_ALL_EVENTS_URL, wait_until="domcontentloaded", timeout=self.timeout_ms)
                except Exception:
                    pass
                self.page.wait_for_timeout(2_000)
                self._refresh_request_context()
                return self._request(path, params, attempt=attempt + 1)
            raise RuntimeError(f"HKT 接口未通过站点校验: {path}")
        return payload

    def fetch_categories(self) -> dict[str, Any]:
        return self._request("/api/proType/getProjectTypeList", {"langType": LANG_TYPE})

    def _wait_for_request(self) -> None:
        if self.request_delay_ms[1] > 0:
            self.page.wait_for_timeout(random.randint(*self.request_delay_ms))

    def fetch_projects(self, *, page: int, page_size: int, category_id: str) -> dict[str, Any]:
        self._wait_for_request()
        return self._request(
            "/api/pro/customizableProjects",
            {
                "page": page,
                "pageSize": page_size,
                "projectClass": category_id,
                "city": "",
                "startTime": "",
                "endTime": "",
                "projectName": "",
                "areaId": "",
                "langType": LANG_TYPE,
            },
        )

    def fetch_project(self, project_token: str) -> dict[str, Any]:
        self._wait_for_request()
        payload = self._request(
            "/api/pro/project",
            {"projectToken": project_token, "reqType": 1, "langType": LANG_TYPE},
        )
        data = payload.get("data")
        if not isinstance(data, dict):
            raise ValueError(f"HKT 项目详情缺少 data 对象: {project_token}")
        return data

    def fetch_news_list(self, *, page: int, template_id: str = NEWS_TEMPLATE_ID) -> dict[str, Any]:
        self._wait_for_request()
        return self._request(
            "/api/cms/queryMultiNewsPagerByTemplateId",
            {"page": page, "templateId": template_id, "langType": LANG_TYPE},
        )

    def fetch_news_detail(self, news_id: str) -> dict[str, Any]:
        self._wait_for_request()
        payload = self._request("/api/cms/queryMultiNews", {"newsId": news_id, "langType": LANG_TYPE})
        data = payload.get("data")
        if not isinstance(data, dict):
            raise ValueError(f"HKT 公告详情缺少 data 对象: {news_id}")
        return data


def _cursor_value(value: Any) -> dict[str, Any]:
    default = {"phase": "projects", "page": 1, "index": 0}
    try:
        parsed = json.loads(value or "{}")
        if not isinstance(parsed, dict):
            return default
        cursor = {
            "phase": "news" if parsed.get("phase") == "news" else "projects",
            "page": max(1, int(parsed.get("page") or 1)),
            "index": max(0, int(parsed.get("index") or 0)),
        }
        if isinstance(parsed.get("project_titles"), list):
            cursor["project_titles"] = parsed["project_titles"]
        return cursor
    except (TypeError, ValueError):
        return default


def _save_state(
    conn: Connection, *, phase: str = "projects", page: int, index: int,
    status: str, error: str = "", project_titles: set[str] | None = None,
) -> None:
    position: dict[str, Any] = {"phase": phase, "page": page, "index": index}
    if project_titles:
        position["project_titles"] = sorted(project_titles)
    cursor = "" if status == "completed" else json.dumps(position, ensure_ascii=False, separators=(",", ":"))
    xhs_storage.update_crawl_state(conn, TASK_ID, TASK_TYPE, TARGET_ID, cursor, status, error)


def mark_started_occurrences(conn: Connection) -> int:
    return _mark_started_occurrences(
        conn,
        concerts_table=CONCERTS_TABLE,
        occurrences_table=OCCURRENCES_TABLE,
    )


def reconcile_superseded_news_concerts(conn: Connection, title: str) -> None:
    """在调用方事务内撤下同名公告及其仍待演出的场次。"""
    normalized = _normalize_title(title)
    if not normalized:
        return
    rows = conn.execute(
        """SELECT concert_id, title FROM hkticketing_concerts
           WHERE status='active' AND concert_id LIKE 'hkt:news:%' FOR UPDATE"""
    ).fetchall()
    ids = [row["concert_id"] for row in rows if _normalize_title(row["title"]) == normalized]
    if ids:
        conn.execute(
            """UPDATE hkticketing_concerts SET status='ended', updated_at=CURRENT_TIMESTAMP
               WHERE concert_id = ANY(%s)""", (ids,),
        )
        conn.execute(
            """UPDATE hkticketing_concert_occurrences SET status='cancelled', updated_at=CURRENT_TIMESTAMP
               WHERE concert_id = ANY(%s) AND status='upcoming'""", (ids,),
        )


def upsert_concert(conn: Connection, detail: ConcertDetail) -> tuple[int, int]:
    if not detail.occurrences:
        return 0, 0
    autocommit = conn.autocommit
    if autocommit:
        conn.autocommit = False
    try:
        if not detail.concert_id.startswith("hkt:news:"):
            reconcile_superseded_news_concerts(conn, detail.title)
        # 共用存储函数提交当前事务，公告状态和正式项目在同一次提交中生效。
        return _upsert_concert(
            conn, detail, concerts_table=CONCERTS_TABLE, occurrences_table=OCCURRENCES_TABLE, source=SOURCE,
        )
    except BaseException:
        conn.rollback()
        raise
    finally:
        if autocommit:
            conn.autocommit = True


def _news_exclusions(conn: Connection, client: HkticketingBrowser) -> set[str]:
    rows = conn.execute(
        """SELECT title FROM hkticketing_concerts
           WHERE status='active' AND concert_id NOT LIKE 'hkt:news:%'"""
    ).fetchall()
    titles = {_normalize_title(row["title"]) for row in rows}
    try:
        payload = client.fetch_projects(page=1, page_size=100, category_id="")
        _, metadata = parse_project_list(payload)
        # 全分类列表中的演唱会和非演唱会都已由正式项目池覆盖。
        titles.update(
            _normalize_title(row.get("projectName") or row.get("aliasName"))
            for row in metadata["dataList"] if isinstance(row, dict) and row.get("projectToken")
        )
    except Exception as exc:
        print(f"[WARN] HKT 全分类项目列表不可用: {exc}", file=sys.stderr)
    return titles


def _save_project(
    conn: Connection, client: HkticketingBrowser, item: dict[str, Any],
    now: datetime | None, project_titles: set[str],
) -> tuple[int, int]:
    detail = parse_project_detail(client.fetch_project(_collapse(item["projectToken"])), now=now)
    project_titles.add(_normalize_title(detail.title))
    return upsert_concert(conn, detail)


def _save_news(
    conn: Connection, client: HkticketingBrowser, item: dict[str, Any],
    now: datetime | None, excluded_titles: set[str],
) -> tuple[int, int]:
    if (item.get("newsTitle") or item.get("shareTitle")) and not is_concert_news(
        item, excluded_titles=excluded_titles,
    ):
        return 0, 0
    news_id = _collapse(item["newsId"])
    news = {"newsId": item["newsId"], **client.fetch_news_detail(news_id)}
    if _collapse(news["newsId"]) != news_id:
        raise ValueError(f"HKT 公告列表与详情的 newsId 不一致: {news_id}")
    detail = parse_news_detail(news, now=now, excluded_titles=excluded_titles)
    return upsert_concert(conn, detail) if detail else (0, 0)


def crawl(
    conn: Connection,
    client: HkticketingBrowser,
    *,
    max_pages: int = 20,
    page_size: int = 12,
    restart: bool = False,
    now: datetime | None = None,
) -> dict[str, int | str]:
    """按项目、公告顺序发现演出，两阶段共享本次页数预算。"""
    if max_pages < 1:
        raise ValueError("max_pages 必须是正整数")
    if page_size < 1 or page_size > 100:
        raise ValueError("page_size 必须在 1 到 100 之间")
    conn.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))", (TASK_ID,))
    try:
        mark_started_occurrences(conn)
        state = None if restart else xhs_storage.get_crawl_state(conn, TASK_ID)
        cursor = _cursor_value(state["cursor"] if state and state["status"] != "completed" else "")
        phase, page, index = cursor["phase"], cursor["page"], cursor["index"]
        # 保留本轮发现的标题，以便公告阶段跨进程恢复时也能排除别名和没有未来场次的项目。
        project_titles = set(cursor.get("project_titles", []))

        def checkpoint(status: str, error: str = "") -> None:
            _save_state(conn, phase=phase, page=page, index=index, status=status,
                        error=error, project_titles=project_titles)

        pages = events_found = events_saved = occurrences_saved = news_checked = news_saved = 0
        seen_tokens: set[str] = set()
        excluded_titles = None
        supports_news = hasattr(client, "fetch_news_list") and hasattr(client, "fetch_news_detail")
        status = "paused"
        checkpoint("running")
        try:
            if phase == "projects":
                categories = client.fetch_categories()
                category_id = resolve_concert_category(categories)
                expected_total = _category_project_count(categories, category_id)
            while pages < max_pages:
                if phase == "projects":
                    payload = client.fetch_projects(page=page, page_size=page_size, category_id=category_id)
                    items, metadata = parse_project_list(payload)
                    _validate_project_page(items, metadata, expected_total=expected_total, page=page)
                    events_found += len(items)
                    for item in items:
                        title = _normalize_title(item.get("projectName") or item.get("aliasName"))
                        if title:
                            project_titles.add(title)
                else:
                    if not supports_news:
                        status = "completed"
                        break
                    if excluded_titles is None:
                        excluded_titles = project_titles | _news_exclusions(conn, client)
                    items, metadata = parse_news_list(client.fetch_news_list(page=page))
                pages += 1
                if index > len(items):
                    index = 0
                while index < len(items):
                    item = items[index]
                    saved = occurrences = 0
                    if phase == "projects":
                        token = _collapse(item["projectToken"])
                        if token and token not in seen_tokens:
                            saved, occurrences = _save_project(conn, client, item, now, project_titles)
                            seen_tokens.add(token)
                    else:
                        saved, occurrences = _save_news(conn, client, item, now, excluded_titles)
                        events_found += saved
                        news_saved += saved
                        news_checked += 1
                    events_saved += saved
                    occurrences_saved += occurrences
                    index += 1
                    checkpoint("running")

                index = 0
                has_next = (_as_bool(metadata["nextPage"]) if "nextPage" in metadata
                            else page < int(metadata.get("totalPage") or page))
                if has_next:
                    page += 1
                elif phase == "projects" and supports_news:
                    phase, page = "news", 1
                else:
                    status = "completed"
                    break
                checkpoint("running")
        except Exception as exc:
            conn.rollback()
            checkpoint("failed", str(exc)[:1000])
            raise
        checkpoint(status)
        return {
            "pages": pages,
            "events_found": events_found,
            "events_saved": events_saved,
            "occurrences_saved": occurrences_saved,
            "news_checked": news_checked,
            "news_saved": news_saved,
            "status": status,
        }
    finally:
        conn.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", (TASK_ID,))


def get_upcoming_concerts(conn: Connection, limit: int = 100) -> list[dict[str, Any]]:
    limit = max(1, min(int(limit), 1000))
    rows = conn.execute(
        """SELECT c.concert_id, c.title, c.artist_name, c.artist_id, c.promoter,
                  c.venue_name, c.city, c.event_url, c.image_url,
                  o.occurrence_id, o.start_at, o.display_date, o.ticket_url,
                  o.ticket_status, o.status
           FROM hkticketing_concerts c
           JOIN hkticketing_concert_occurrences o ON o.concert_id = c.concert_id
           WHERE c.status='active' AND o.status='upcoming' AND o.start_at > CURRENT_TIMESTAMP
           ORDER BY o.start_at ASC, c.title ASC, c.concert_id ASC
           LIMIT %s""",
        (limit,),
    ).fetchall()
    return [dict(row) for row in rows]


def cmd_crawl(args: argparse.Namespace) -> int:
    conn = connect(initialize=True)
    try:
        with HkticketingBrowser(headed=args.headed) as client:
            result = crawl(
                conn,
                client,
                max_pages=args.max_pages,
                page_size=args.page_size,
                restart=args.restart,
            )
    except Exception as exc:
        print(f"[ERR] HKT 抓取失败: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    conn = connect(initialize=True)
    try:
        rows = get_upcoming_concerts(conn, args.limit)
    finally:
        conn.close()
    if not rows:
        print("没有找到尚未开始的 HKT 演唱会。")
        return 0
    for row in rows:
        start_at = row["start_at"].astimezone(HONG_KONG_TZ).strftime("%Y-%m-%d %H:%M")
        ticket = row["ticket_url"] or "（暂无购票链接）"
        print(f"{start_at} | {row['title']} | {row['venue_name']} | {ticket}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="hkticketing", description="HKT 香港快達票演唱会抓取器")
    sub = parser.add_subparsers(dest="command", required=True)
    crawl_parser = sub.add_parser("crawl", help="抓取演唱会列表和详情")
    crawl_parser.add_argument("--max-pages", type=int, default=20, help="本次最多抓取列表页数（默认 20）")
    crawl_parser.add_argument("--page-size", type=int, default=12, help="每页项目数（默认 12，最大 100）")
    crawl_parser.add_argument("--restart", action="store_true", help="忽略已保存断点，从第一页重新发现活动")
    crawl_parser.add_argument("--headed", action="store_true", help="显示浏览器窗口，便于排查 Baxia 验证")
    crawl_parser.set_defaults(func=cmd_crawl)
    list_parser = sub.add_parser("list", help="列出数据库中尚未开始的 HKT 演唱会")
    list_parser.add_argument("--limit", type=int, default=100)
    list_parser.set_defaults(func=cmd_list)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
