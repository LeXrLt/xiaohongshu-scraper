"""数据推送 Agent (Push Agent)。

职责：
1. 扫描数据库中尚未推送的商户、演唱会等增量数据。
2. 调用大模型 Agent，用亲切、生动、“说人话”的语气汇总成一份精炼的情报简报。
3. 通过飞书 / Lark 自定义机器人 Webhook 推送富文本卡片。
4. 推送成功后自动在 push_records 中标记推送状态与快照。
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

load_dotenv(ROOT / ".env", encoding="utf-8")

from database import Connection, connect
import concert_push
import push_records


@dataclass(frozen=True)
class PushAgentConfig:
    """推送 Agent 配置；优先读取通用 AGENT_* 配置，并补充推送相关参数。"""

    provider: str
    api_key: str
    base_url: str
    model: str
    timeout_s: int
    retries: int
    lark_webhook_url: str
    lark_webhook_secret: str
    channel: str
    max_items: int
    concert_lark_webhook_url: str = ""
    concert_lark_webhook_secret: str = ""

    def resolve_concert_webhook(self) -> tuple[str, str]:
        """解析演唱会卡片 Webhook；配置独立地址时不继承商户 Webhook 的签名密钥。"""
        if self.concert_lark_webhook_url:
            return self.concert_lark_webhook_url, self.concert_lark_webhook_secret
        return self.lark_webhook_url, self.lark_webhook_secret

    @classmethod
    def from_env(cls) -> "PushAgentConfig":
        def value(name: str, fallback: str = "") -> str:
            return os.getenv(name, fallback).strip()

        def integer(name: str, fallback: int, minimum: int = 1) -> int:
            raw = value(name, str(fallback))
            try:
                return max(minimum, int(raw))
            except ValueError as exc:
                raise ValueError(f"{name} 必须是整数，当前值为 {raw!r}") from exc

        provider = value("PUSH_AGENT_PROVIDER", value("AGENT_PROVIDER", "openai"))
        api_key = value(
            "PUSH_AGENT_API_KEY",
            value("AGENT_API_KEY", value("MERCHANT_AGENT_API_KEY", value("OPENAI_API_KEY"))),
        )
        base_url = value(
            "PUSH_AGENT_BASE_URL",
            value("AGENT_BASE_URL", value("MERCHANT_AGENT_BASE_URL", value("OPENAI_BASE_URL", "https://api.openai.com/v1"))),
        )
        model = value(
            "PUSH_AGENT_MODEL",
            value("AGENT_MODEL", value("MERCHANT_AGENT_MODEL", value("OPENAI_MODEL", "gpt-4o-mini"))),
        )
        timeout_s = integer("PUSH_AGENT_TIMEOUT_S", integer("AGENT_TIMEOUT_S", 60))
        retries = integer("PUSH_AGENT_RETRIES", integer("AGENT_RETRIES", 2, minimum=0), minimum=0)
        lark_webhook_url = value("LARK_WEBHOOK_URL", value("AGENT_LARK_WEBHOOK_URL"))
        lark_webhook_secret = value("LARK_WEBHOOK_SECRET", value("AGENT_LARK_WEBHOOK_SECRET"))
        concert_lark_webhook_url = value("CONCERT_LARK_WEBHOOK_URL")
        concert_lark_webhook_secret = value("CONCERT_LARK_WEBHOOK_SECRET")
        channel = value("PUSH_AGENT_CHANNEL", "feishu")
        max_items = integer("PUSH_AGENT_MAX_ITEMS", 30)

        return cls(
            provider=provider,
            api_key=api_key,
            base_url=base_url.rstrip("/"),
            model=model,
            timeout_s=timeout_s,
            retries=retries,
            lark_webhook_url=lark_webhook_url,
            lark_webhook_secret=lark_webhook_secret,
            channel=channel,
            max_items=max_items,
            concert_lark_webhook_url=concert_lark_webhook_url,
            concert_lark_webhook_secret=concert_lark_webhook_secret,
        )


def fetch_unpushed_merchants(
    conn: Connection,
    channel: str = "feishu",
    limit: int = 30,
) -> list[dict[str, Any]]:
    """查询未推送的商户，并附带分类与标签信息。"""
    raw_merchants = push_records.find_unpushed_entities(
        conn,
        entity_type=push_records.ENTITY_TYPE_MERCHANT,
        channel=channel,
        limit=limit,
    )
    enriched_merchants: list[dict[str, Any]] = []
    if raw_merchants:
        merchant_ids = [m["merchant_id"] for m in raw_merchants]
        cur = conn.execute(
            """SELECT cl.merchant_id, c.name AS category_name
               FROM merchant_category_links cl
               JOIN merchant_categories c ON c.category_id = cl.category_id
               WHERE cl.merchant_id = ANY(%s)""",
            (merchant_ids,),
        )
        categories_map: dict[str, list[str]] = {}
        for row in cur.fetchall():
            categories_map.setdefault(row["merchant_id"], []).append(row["category_name"])

        cur = conn.execute(
            """SELECT tl.merchant_id, t.name AS tag_name
               FROM merchant_tag_links tl
               JOIN merchant_tags t ON t.tag_id = tl.tag_id
               WHERE tl.merchant_id = ANY(%s)""",
            (merchant_ids,),
        )
        tags_map: dict[str, list[str]] = {}
        for row in cur.fetchall():
            tags_map.setdefault(row["merchant_id"], []).append(row["tag_name"])

        for m in raw_merchants:
            mid = m["merchant_id"]
            price_text = ""
            if m.get("price_min") and m.get("price_max"):
                price_text = f"{m.get('currency', 'HKD')} {m['price_min']} - {m['price_max']}"
            elif m.get("price_min"):
                price_text = f"约 {m.get('currency', 'HKD')} {m['price_min']}"

            enriched_merchants.append({
                "merchant_id": mid,
                "name": m.get("canonical_name") or "未命名商户",
                "city": m.get("city") or "",
                "district": m.get("district") or "",
                "cuisine": m.get("cuisine") or [],
                "price": price_text,
                "reservation_info": m.get("reservation_info") or "",
                "categories": categories_map.get(mid, []),
                "tags": tags_map.get(mid, []),
                "updated_at": m.get("updated_at"),
            })
    return enriched_merchants


def fetch_unpushed_data(
    conn: Connection,
    channel: str = "feishu",
    limit: int = 30,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """查询未推送的商户与演唱会，并附带关联信息（分类、标签、演出场次）。"""
    enriched_merchants = fetch_unpushed_merchants(conn, channel=channel, limit=limit)

    # 2. 查询未推送演唱会
    raw_concerts = push_records.find_unpushed_entities(
        conn,
        entity_type=push_records.ENTITY_TYPE_CONCERT,
        channel=channel,
        limit=limit,
    )
    enriched_concerts: list[dict[str, Any]] = []
    if raw_concerts:
        concert_ids = [c["concert_id"] for c in raw_concerts]
        cur = conn.execute(
            """SELECT concert_id, start_at, display_date, venue_name, ticket_url, ticket_status
               FROM concert_occurrences_unified
               WHERE concert_id = ANY(%s)
               ORDER BY start_at ASC""",
            (concert_ids,),
        )
        occurrences_map: dict[str, list[dict[str, Any]]] = {}
        for row in cur.fetchall():
            occurrences_map.setdefault(row["concert_id"], []).append({
                "display_date": row.get("display_date") or str(row.get("start_at") or ""),
                "venue_name": row.get("venue_name") or "",
                "ticket_status": row.get("ticket_status") or "",
                "ticket_url": row.get("ticket_url") or "",
            })

        for c in raw_concerts:
            cid = c["concert_id"]
            enriched_concerts.append({
                "concert_id": cid,
                "source": c.get("source") or "",
                "title": c.get("title") or "演出",
                "artist_name": c.get("artist_name") or "",
                "venue_name": c.get("venue_name") or "",
                "city": c.get("city") or "Singapore",
                "event_url": c.get("event_url") or "",
                "image_url": c.get("image_url") or "",
                "source_hash": c.get("source_hash") or "",
                "occurrences": occurrences_map.get(cid, []),
                "updated_at": c.get("updated_at"),
            })

    return enriched_merchants, enriched_concerts


def _group_concerts_by_region(
    concerts: list[dict[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    """按票务平台来源归类演唱会，未知来源保留在其他演出中。"""
    groups = {"香港": [], "新加坡": [], "其他演出": []}
    source_to_region = {
        "hkt.hkticketing.com": "香港",
        "ticketmaster.sg": "新加坡",
    }
    for concert in concerts:
        source = str(concert.get("source") or "").strip().lower()
        groups[source_to_region.get(source, "其他演出")].append(concert)
    return groups


def _build_agent_prompt(
    merchants: list[dict[str, Any]],
    concerts: list[dict[str, Any]],
) -> tuple[str, str]:
    """生成给 Agent 的系统提示词与输入上下文。"""
    system_prompt = (
        "你是一位品味在线、亲切风趣的生活与演出情报官（重点关注香港、澳门与新加坡三地）。\n"
        "你的职责是将数据库最新入库的商户（美食玩乐）和演唱会/演出信息，汇总成一份精炼、说人话、有温度的数据情报简报。\n\n"
        "【撰写核心准则】\n"
        "1. 说人话：像一位热爱生活的朋友在群聊里热情分享新鲜发现，语气生动、自然，拒绝干瘪、死板的机器表格罗列。\n"
        "2. 突出精炼亮点：\n"
        "   - 商户：重点说清店名、城市/商圈位置、主营特色、招牌/标签（如米其林、适合约会、海景、需提前预约等）以及价格。\n"
        "   - 演唱会：重点说清演出艺人/主题、时间场次、场馆地点，以及购票建议或抢票提示。\n"
        "3. 结构分明（使用飞书友好易读的 Markdown 语法）：\n"
        "   - 导语：1~2句话热情概括本次更新亮点；\n"
        "   - 🍽️ 新增精选商户（如有）：每家店用 2~3 行精炼推荐；\n"
        "   - 🎤 演出与演唱会动态（如有）：必须按地区分组，依次使用“## 香港”“## 新加坡”标题；没有数据的地区不要输出空标题；未知来源放在“## 其他演出”下。每组突出重点艺人与场次时间；\n"
        "   - 💡 情报官贴士：1~2条贴心的游玩/预约/抢票建议。\n"
        "4. 篇幅精炼：控制整体长度，切忌冗长罗嗦。如果某一类别数据为空，则不需要展示对应模块。"
    )

    context_parts: list[str] = []
    if merchants:
        context_parts.append(f"### 最新收录商户（共 {len(merchants)} 家）：")
        context_parts.append(json.dumps(merchants, ensure_ascii=False, indent=2, default=str))

    if concerts:
        concert_groups = _group_concerts_by_region(concerts)
        context_parts.append("### 最新收录演唱会/演出（按地区分组）：")
        for region in ("香港", "新加坡", "其他演出"):
            region_concerts = concert_groups[region]
            if not region_concerts:
                continue
            context_parts.append(f"#### {region}（共 {len(region_concerts)} 场）")
            context_parts.append(json.dumps(region_concerts, ensure_ascii=False, indent=2, default=str))

    user_prompt = (
        "以下是本次数据库新增的未推送数据，请按照要求生成一份精美、接地气的 Markdown 情报简报：\n\n"
        + "\n\n".join(context_parts)
    )
    return system_prompt, user_prompt


def call_llm(
    config: PushAgentConfig,
    messages: list[dict[str, str]],
    temperature: float = 0.7,
) -> str:
    """调用 OpenAI 兼容的 LLM 接口，带重试与超时控制。"""
    if not config.api_key:
        raise RuntimeError("未配置 AGENT_API_KEY（或 PUSH_AGENT_API_KEY / OPENAI_API_KEY）")

    url = f"{config.base_url}/chat/completions"
    data = json.dumps(
        {
            "model": config.model,
            "messages": messages,
            "temperature": temperature,
        },
        ensure_ascii=False,
    ).encode("utf-8")

    req = Request(
        url,
        data=data,
        headers={
            "Authorization": f"Bearer {config.api_key}",
            "Content-Type": "application/json; charset=utf-8",
        },
        method="POST",
    )

    last_error: Exception | None = None
    for attempt in range(config.retries + 1):
        try:
            with urlopen(req, timeout=config.timeout_s) as resp:
                raw = resp.read().decode("utf-8")
                payload = json.loads(raw)
                choices = payload.get("choices") or []
                if not choices:
                    raise ValueError(f"LLM 响应缺少 choices: {raw[:200]}")
                content = (choices[0].get("message") or {}).get("content", "")
                return str(content).strip()
        except HTTPError as exc:
            try:
                detail = exc.read().decode("utf-8", errors="replace").strip()
            except Exception:
                detail = ""
            detail = detail[:400]
            last_error = RuntimeError(f"LLM HTTP {exc.code} {exc.reason}: {detail}")
            if attempt < config.retries:
                time.sleep(min(2 ** attempt, 8))
                continue
            break
        except (URLError, TimeoutError, json.JSONDecodeError, ValueError) as exc:
            last_error = exc
            if attempt < config.retries:
                time.sleep(min(2 ** attempt, 8))

    raise RuntimeError(f"推送 Agent LLM 生成失败: {last_error}") from last_error


def generate_push_report(
    config: PushAgentConfig,
    merchants: list[dict[str, Any]],
    concerts: list[dict[str, Any]],
) -> str:
    """调用 Agent 生成精简人话数据报告。"""
    system_prompt, user_prompt = _build_agent_prompt(merchants, concerts)
    return call_llm(
        config,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        temperature=0.7,
    )


def generate_concert_intro(
    config: PushAgentConfig,
    mode: str,
    summary_payload: dict[str, Any],
) -> str:
    """为演唱会卡片生成 1~2 句简短导语；失败时返回空串以静默回退确定性导语。"""
    if not config.api_key:
        return ""
    mode_desc = "每周 30 天港新演出日历" if mode == "weekly" else "今日演唱会关键节点快讯"
    system_prompt = (
        f"你是一位干练、亲切的港新演出情报官，请为「{mode_desc}」写 1~2 句开场导语。\n"
        "要求：\n"
        "1. 严格不超过 90 个汉字，纯自然文本，不要使用标题、列表或链接；\n"
        "2. 只依据提供的 JSON 摘要说话，严禁编造日期、艺人或票态；\n"
        "3. 不要复述完整清单，只点出最值得关注的看点。"
    )
    user_prompt = json.dumps(summary_payload, ensure_ascii=False, default=str)
    try:
        text = call_llm(
            config,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.6,
        )
        return " ".join(text.splitlines()).strip()
    except Exception as exc:
        print(f"[PUSH WARN] 演唱会导语生成失败，已回退默认导语: {exc}", file=sys.stderr)
        return ""


def build_lark_card(
    content_markdown: str,
    title: str = "📢 本地生活与演出情报速递",
    item_stats: str = "",
    template: str = "blue",
) -> dict[str, Any]:
    """构造飞书 / Lark 交互式消息卡片。"""
    elements: list[dict[str, Any]] = [
        {
            "tag": "markdown",
            "content": content_markdown,
        },
        {"tag": "hr"},
        {
            "tag": "note",
            "elements": [
                {
                    "tag": "plain_text",
                    "content": f"🤖 智能生活情报 Agent | {item_stats} | {datetime.now().strftime('%Y-%m-%d %H:%M')}",
                }
            ],
        },
    ]

    return {
        "msg_type": "interactive",
        "card": {
            "config": {
                "wide_screen_mode": True,
                "enable_forward": True,
            },
            "header": {
                "title": {
                    "tag": "plain_text",
                    "content": title,
                },
                "template": template,
            },
            "elements": elements,
        },
    }


def send_to_lark(
    webhook_url: str,
    card_payload: dict[str, Any],
    secret: str = "",
) -> dict[str, Any]:
    """通过飞书自定义机器人 Webhook 发送卡片消息。"""
    if not webhook_url:
        raise ValueError("未配置飞书 Webhook 地址 (LARK_WEBHOOK_URL)")

    payload = dict(card_payload)
    if secret:
        timestamp = str(int(time.time()))
        string_to_sign = f"{timestamp}\n{secret}"
        hmac_code = hmac.new(
            string_to_sign.encode("utf-8"),
            digestmod=hashlib.sha256,
        ).digest()
        sign = base64.b64encode(hmac_code).decode("utf-8")
        payload["timestamp"] = timestamp
        payload["sign"] = sign

    req = Request(
        webhook_url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )

    with urlopen(req, timeout=15) as resp:
        raw = resp.read().decode("utf-8")
        res_data = json.loads(raw)

    # 飞书成功返回通常为 {"StatusCode": 0} 或 {"code": 0}
    code = res_data.get("code", res_data.get("StatusCode"))
    if code != 0 and code is not None:
        raise RuntimeError(f"飞书 Webhook 返回错误: {raw}")

    return res_data


def _run_merchant_push(
    conn: Connection,
    config: PushAgentConfig,
    *,
    dry_run: bool,
    actual_limit: int,
) -> dict[str, Any]:
    merchants = fetch_unpushed_merchants(conn, channel=config.channel, limit=actual_limit)
    if not merchants:
        print("[PUSH] 暂无未推送的新商户。")
        return {"status": "empty", "count": 0, "report": "", "sent": False}

    print(f"[PUSH] 发现待推送商户: {len(merchants)} 家。正在调用 Agent 总结...")
    report_markdown = generate_push_report(config, merchants, [])
    card = build_lark_card(
        report_markdown,
        title="🍽️ 本地生活商户情报速递",
        item_stats=f"本次上新: 商户 {len(merchants)} 家",
        template="blue",
    )

    if dry_run:
        print("\n================ [DRY RUN 商户卡片预览] ================")
        print(report_markdown)
        print("========================================================\n")
        return {"status": "dry_run", "count": len(merchants), "report": report_markdown, "sent": False}

    if not config.lark_webhook_url:
        raise RuntimeError("未在 .env 中配置 LARK_WEBHOOK_URL，无法发送商户推送。")

    print("[PUSH] 正在向飞书 Webhook 投递商户卡片...")
    try:
        send_to_lark(config.lark_webhook_url, card, secret=config.lark_webhook_secret)
        print("[PUSH] 商户卡片投递成功！正在更新推送状态...")
        for m in merchants:
            push_records.mark_push_success(
                conn,
                entity_type=push_records.ENTITY_TYPE_MERCHANT,
                entity_id=m["merchant_id"],
                channel=config.channel,
                entity_updated_at=m.get("updated_at"),
                payload_snapshot={"name": m.get("name")},
                commit=False,
            )
        conn.commit()
        print(f"[PUSH] 成功完成 {len(merchants)} 条商户推送记录登记。")
        return {"status": "success", "count": len(merchants), "report": report_markdown, "sent": True}
    except Exception as exc:
        print(f"[PUSH ERROR] 商户推送失败: {exc}", file=sys.stderr)
        err_msg = str(exc)
        for m in merchants:
            push_records.mark_push_failed(
                conn,
                entity_type=push_records.ENTITY_TYPE_MERCHANT,
                entity_id=m["merchant_id"],
                error_message=err_msg,
                channel=config.channel,
                commit=False,
            )
        conn.commit()
        raise


def _run_concert_daily_push(
    conn: Connection,
    config: PushAgentConfig,
    *,
    dry_run: bool,
    actual_limit: int,
    no_llm: bool,
    now: datetime | None,
) -> dict[str, Any]:
    bundle = concert_push.collect_daily_concert_alerts(
        conn,
        channel=config.channel,
        limit=actual_limit,
        now=now,
    )
    breakdown = {
        "new": len(bundle["new"]),
        "onsale_soon": len(bundle["onsale_soon"]),
        "remind_14d": len(bundle["remind_14d"]),
        "cancelled": len(bundle["cancelled"]),
        "extra_show": len(bundle["extra_show"]),
        "back_on_sale": len(bundle["back_on_sale"]),
    }

    if bundle["total_alerts"] == 0:
        if not dry_run and bundle["baseline_updates"]:
            seeded = concert_push.sync_concert_baselines(
                conn,
                bundle["baseline_updates"],
                channel=config.channel,
            )
            print(f"[PUSH] 暂无待推送演唱会动态；已静默同步 {seeded} 条基线快照。")
        else:
            print("[PUSH] 暂无待推送演唱会动态。")
        return {"status": "empty", "count": 0, "breakdown": breakdown, "report": "", "sent": False}

    summary_payload = {
        "counts": breakdown,
        "highlights": {
            "cancelled": [c["short_title"] for c in bundle["cancelled"][:3]],
            "extra_show": [c["short_title"] for c in bundle["extra_show"][:3]],
            "onsale_soon": [c["short_title"] for c in bundle["onsale_soon"][:3]],
            "new": [c["short_title"] for c in bundle["new"][:3]],
            "remind_14d": [c["short_title"] for c in bundle["remind_14d"][:3]],
        },
    }
    intro = "" if no_llm else generate_concert_intro(config, "daily", summary_payload)
    report_markdown = concert_push.render_daily_concert_markdown(bundle, intro=intro)
    card = build_lark_card(
        report_markdown,
        title="🎤 港新演唱会动态速递",
        item_stats=concert_push.format_daily_concert_stats(bundle),
        template="purple",
    )

    if dry_run:
        print("\n================ [DRY RUN 演唱会动态卡片预览] ================")
        print(report_markdown)
        print("==============================================================\n")
        return {
            "status": "dry_run",
            "count": bundle["total_alerts"],
            "breakdown": breakdown,
            "report": report_markdown,
            "sent": False,
        }

    webhook_url, webhook_secret = config.resolve_concert_webhook()
    if not webhook_url:
        raise RuntimeError("未在 .env 中配置 CONCERT_LARK_WEBHOOK_URL 或 LARK_WEBHOOK_URL，无法发送演唱会推送。")

    print(f"[PUSH] 发现待推送演唱会动态 {bundle['total_alerts']} 条，正在投递卡片...")
    try:
        send_to_lark(webhook_url, card, secret=webhook_secret)
        print("[PUSH] 演唱会动态卡片投递成功！正在更新推送状态...")
        concert_push.record_daily_concert_push_success(conn, bundle, channel=config.channel)
        print(f"[PUSH] 成功完成 {bundle['total_alerts']} 条演唱会动态记录登记。")
        return {
            "status": "success",
            "count": bundle["total_alerts"],
            "breakdown": breakdown,
            "report": report_markdown,
            "sent": True,
        }
    except Exception as exc:
        print(f"[PUSH ERROR] 演唱会动态推送失败: {exc}", file=sys.stderr)
        concert_push.record_daily_concert_push_failed(conn, bundle, str(exc), channel=config.channel)
        raise


def _run_concert_weekly_push(
    conn: Connection,
    config: PushAgentConfig,
    *,
    dry_run: bool,
    force: bool,
    no_llm: bool,
    now: datetime | None,
) -> dict[str, Any]:
    digest = concert_push.collect_weekly_concert_digest(
        conn,
        channel=config.channel,
        force=force,
        now=now,
    )
    if digest["already_pushed"] and not force:
        print(f"[PUSH] 本周演出日历 ({digest['digest_id']}) 已推送过，跳过（如需重推请加 --force）。")
        return {
            "status": "skipped",
            "count": 0,
            "digest_id": digest["digest_id"],
            "report": "",
            "sent": False,
        }

    if digest["total_30d"] == 0 and not digest["upcoming_sales"] and digest["beyond_30d_count"] == 0:
        print("[PUSH] 暂无未开始演唱会可生成周报。")
        return {
            "status": "empty",
            "count": 0,
            "digest_id": digest["digest_id"],
            "report": "",
            "sent": False,
        }

    summary_payload = {
        "window": f"{digest['window_start']} – {digest['window_end']}",
        "total_30d": digest["total_30d"],
        "available_30d": digest["available_30d"],
        "upcoming_sales_count": len(digest["upcoming_sales"]),
        "upcoming_sales_titles": [c["short_title"] for c in digest["upcoming_sales"][:3]],
        "by_region": {region: len(items) for region, items in digest["groups"].items() if items},
        "beyond_30d_count": digest["beyond_30d_count"],
    }
    intro = "" if no_llm else generate_concert_intro(config, "weekly", summary_payload)
    report_markdown = concert_push.render_weekly_concert_markdown(digest, intro=intro)
    title = f"📅 港新演出日历（{digest['window_start']} – {digest['window_end']}）"
    item_stats = f"未来30天: {digest['total_30d']} 场（可购 {digest['available_30d']} 场）| 周期 {digest['digest_id']}"
    card = build_lark_card(report_markdown, title=title, item_stats=item_stats, template="turquoise")

    if dry_run:
        print("\n================ [DRY RUN 演唱会周报卡片预览] ================")
        print(report_markdown)
        print("==============================================================\n")
        return {
            "status": "dry_run",
            "count": digest["total_30d"],
            "digest_id": digest["digest_id"],
            "report": report_markdown,
            "sent": False,
        }

    webhook_url, webhook_secret = config.resolve_concert_webhook()
    if not webhook_url:
        raise RuntimeError("未在 .env 中配置 CONCERT_LARK_WEBHOOK_URL 或 LARK_WEBHOOK_URL，无法发送演唱会周报。")

    print(f"[PUSH] 正在向飞书 Webhook 投递演出日历周报 ({digest['digest_id']})...")
    try:
        send_to_lark(webhook_url, card, secret=webhook_secret)
        push_records.mark_push_success(
            conn,
            entity_type=push_records.ENTITY_TYPE_CONCERT_WEEKLY_DIGEST,
            entity_id=digest["digest_id"],
            channel=config.channel,
            payload_snapshot={
                "window_start": digest["window_start"],
                "window_end": digest["window_end"],
                "total_30d": digest["total_30d"],
                "upcoming_sales": len(digest["upcoming_sales"]),
            },
            commit=True,
        )
        print(f"[PUSH] 演出日历周报 ({digest['digest_id']}) 投递成功！")
        return {
            "status": "success",
            "count": digest["total_30d"],
            "digest_id": digest["digest_id"],
            "report": report_markdown,
            "sent": True,
        }
    except Exception as exc:
        print(f"[PUSH ERROR] 演出日历周报推送失败: {exc}", file=sys.stderr)
        push_records.mark_push_failed(
            conn,
            entity_type=push_records.ENTITY_TYPE_CONCERT_WEEKLY_DIGEST,
            entity_id=digest["digest_id"],
            error_message=str(exc),
            channel=config.channel,
            commit=True,
        )
        raise


def run_push_pipeline(
    conn: Connection,
    config: PushAgentConfig,
    dry_run: bool = False,
    limit: int | None = None,
    scope: str = "all",
    concert_mode: str = "daily",
    force: bool = False,
    no_llm: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """执行分卡推送流程：商户卡片与演唱会卡片独立渲染、独立投递、独立提交事务。"""
    if scope not in ("all", "merchants", "concerts"):
        raise ValueError(f"不支持的 scope: {scope}")
    if concert_mode not in ("daily", "weekly"):
        raise ValueError(f"不支持的 concert_mode: {concert_mode}")

    actual_limit = limit or config.max_items
    merchant_res: dict[str, Any] | None = None
    concert_res: dict[str, Any] | None = None

    if scope in ("all", "merchants"):
        merchant_res = _run_merchant_push(conn, config, dry_run=dry_run, actual_limit=actual_limit)

    if scope in ("all", "concerts"):
        if concert_mode == "weekly":
            concert_res = _run_concert_weekly_push(
                conn,
                config,
                dry_run=dry_run,
                force=force,
                no_llm=no_llm,
                now=now,
            )
        else:
            concert_res = _run_concert_daily_push(
                conn,
                config,
                dry_run=dry_run,
                actual_limit=actual_limit,
                no_llm=no_llm,
                now=now,
            )

    merchants_count = merchant_res["count"] if merchant_res else 0
    concerts_count = concert_res["count"] if concert_res else 0
    cards_sent = int(bool(merchant_res and merchant_res["sent"])) + int(bool(concert_res and concert_res["sent"]))

    reports = [
        res["report"]
        for res in (merchant_res, concert_res)
        if res and res.get("report")
    ]
    statuses = [res["status"] for res in (merchant_res, concert_res) if res]
    if dry_run and ("dry_run" in statuses):
        overall_status = "dry_run"
    elif "success" in statuses:
        overall_status = "success"
    elif statuses and all(s == "skipped" for s in statuses):
        overall_status = "skipped"
    else:
        overall_status = "empty"

    if dry_run and reports:
        print("[PUSH] dry-run 模式已开启，跳过真实飞书发送与数据库记录写入。")

    result: dict[str, Any] = {
        "status": overall_status,
        "merchants": merchants_count,
        "concerts": concerts_count,
        "cards_sent": cards_sent,
    }
    if concert_res and "breakdown" in concert_res:
        result["concert_breakdown"] = concert_res["breakdown"]
    if concert_res and "digest_id" in concert_res:
        result["digest_id"] = concert_res["digest_id"]
    if dry_run:
        result["report"] = "\n\n---\n\n".join(reports)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="数据推送 Agent（飞书/Lark 商户与演唱会分卡简报）")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="演练模式：生成卡片内容并打印，不发送 Webhook 也不写入 push_records",
    )
    parser.add_argument(
        "--channel",
        type=str,
        default=None,
        help="指定推送渠道（默认读取 PUSH_AGENT_CHANNEL 或 'feishu'）",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="限制每种实体/分桶查询的最大条数",
    )
    parser.add_argument(
        "--scope",
        choices=("all", "merchants", "concerts"),
        default="all",
        help="推送范围：all（商户+演唱会分卡，默认）、merchants（仅商户）、concerts（仅演唱会）",
    )
    parser.add_argument(
        "--concert-mode",
        choices=("daily", "weekly"),
        default="daily",
        help="演唱会推送模式：daily（日常4类关键节点，默认）、weekly（每周30天演出日历）",
    )
    parser.add_argument(
        "--no-llm",
        action="store_true",
        help="演唱会卡片跳过 AI 导语生成，仅使用确定性模板（商户卡片不受影响）",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="忽略周报当周去重限制，强制重新推送本周演出日历",
    )
    args = parser.parse_args()

    config = PushAgentConfig.from_env()
    if args.channel:
        # 允许 CLI 临时覆盖渠道
        config = PushAgentConfig(
            provider=config.provider,
            api_key=config.api_key,
            base_url=config.base_url,
            model=config.model,
            timeout_s=config.timeout_s,
            retries=config.retries,
            lark_webhook_url=config.lark_webhook_url,
            lark_webhook_secret=config.lark_webhook_secret,
            channel=args.channel,
            max_items=config.max_items,
            concert_lark_webhook_url=config.concert_lark_webhook_url,
            concert_lark_webhook_secret=config.concert_lark_webhook_secret,
        )

    conn = connect(initialize=True)
    try:
        run_push_pipeline(
            conn,
            config,
            dry_run=args.dry_run,
            limit=args.limit,
            scope=args.scope,
            concert_mode=args.concert_mode,
            force=args.force,
            no_llm=args.no_llm,
        )
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
