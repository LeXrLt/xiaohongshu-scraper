"""推送 Agent (push_agent) 单元测试。"""

from datetime import datetime, timedelta, timezone
import json
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError
import pytest

from database import init_schema
import concert_push
import push_agent
import push_records


def test_push_agent_config_from_env(monkeypatch):
    """测试配置读取与优先级回退。"""
    monkeypatch.setenv("AGENT_PROVIDER", "openai")
    monkeypatch.setenv("AGENT_API_KEY", "sk-agent-common")
    monkeypatch.setenv("AGENT_BASE_URL", "https://api.common.com/v1")
    monkeypatch.setenv("AGENT_MODEL", "gpt-agent-common")
    monkeypatch.setenv("AGENT_TIMEOUT_S", "45")
    monkeypatch.setenv("AGENT_RETRIES", "3")
    monkeypatch.setenv("LARK_WEBHOOK_URL", "https://open.feishu.cn/hook/123")
    monkeypatch.setenv("LARK_WEBHOOK_SECRET", "secret-xyz")
    monkeypatch.setenv("PUSH_AGENT_CHANNEL", "feishu_test")
    monkeypatch.setenv("PUSH_AGENT_MAX_ITEMS", "25")

    cfg = push_agent.PushAgentConfig.from_env()
    assert cfg.provider == "openai"
    assert cfg.api_key == "sk-agent-common"
    assert cfg.base_url == "https://api.common.com/v1"
    assert cfg.model == "gpt-agent-common"
    assert cfg.timeout_s == 45
    assert cfg.retries == 3
    assert cfg.lark_webhook_url == "https://open.feishu.cn/hook/123"
    assert cfg.lark_webhook_secret == "secret-xyz"
    assert cfg.channel == "feishu_test"
    assert cfg.max_items == 25


def test_build_lark_card():
    """测试飞书卡片格式生成。"""
    card = push_agent.build_lark_card("### 测试简报", title="自定义标题", item_stats="上新 2 条")
    assert card["msg_type"] == "interactive"
    assert card["card"]["header"]["title"]["content"] == "自定义标题"
    elements = card["card"]["elements"]
    assert any(el.get("tag") == "markdown" and "测试简报" in el.get("content", "") for el in elements)
    assert any("上新 2 条" in el.get("elements", [{}])[0].get("content", "") for el in elements if el.get("tag") == "note")


def test_group_concerts_by_region_keeps_unknown_sources():
    concerts = [
        {"concert_id": "hk-1", "source": "hkt.hkticketing.com"},
        {"concert_id": "sg-1", "source": "ticketmaster.sg"},
        {"concert_id": "other-1", "source": "unknown.example"},
    ]

    groups = push_agent._group_concerts_by_region(concerts)

    assert [c["concert_id"] for c in groups["香港"]] == ["hk-1"]
    assert [c["concert_id"] for c in groups["新加坡"]] == ["sg-1"]
    assert [c["concert_id"] for c in groups["其他演出"]] == ["other-1"]


def test_build_agent_prompt_groups_concerts_by_region():
    _, user_prompt = push_agent._build_agent_prompt(
        [],
        [
            {"concert_id": "hk-1", "source": "hkt.hkticketing.com", "title": "香港场"},
            {"concert_id": "sg-1", "source": "ticketmaster.sg", "title": "新加坡场"},
        ],
    )

    assert "#### 香港（共 1 场）" in user_prompt
    assert "#### 新加坡（共 1 场）" in user_prompt
    assert user_prompt.index("#### 香港（共 1 场）") < user_prompt.index("#### 新加坡（共 1 场）")
    assert "其他演出" not in user_prompt


def test_send_to_lark_success(monkeypatch):
    """测试向飞书成功发送消息。"""
    mock_resp = MagicMock()
    mock_resp.read.return_value = json.dumps({"code": 0, "msg": "success"}).encode("utf-8")
    mock_resp.__enter__.return_value = mock_resp

    with patch("push_agent.urlopen", return_value=mock_resp):
        res = push_agent.send_to_lark(
            webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/mock",
            card_payload={"msg_type": "interactive", "card": {}},
            secret="test_secret",
        )
        assert res["code"] == 0


def test_send_to_lark_failure(monkeypatch):
    """测试飞书返回错误码时抛出异常。"""
    mock_resp = MagicMock()
    mock_resp.read.return_value = json.dumps({"code": 19001, "msg": "bad request"}).encode("utf-8")
    mock_resp.__enter__.return_value = mock_resp

    with patch("push_agent.urlopen", return_value=mock_resp):
        with pytest.raises(RuntimeError, match="飞书 Webhook 返回错误"):
            push_agent.send_to_lark(
                webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/mock",
                card_payload={"msg_type": "interactive"},
            )


def test_run_push_pipeline_dry_run(db_conn, monkeypatch):
    """测试 dry-run 模式：生成报告但不发 webhook，不写库。"""
    init_schema(db_conn)
    db_conn.execute("INSERT INTO merchants (merchant_id, canonical_name) VALUES ('m-mock', '测试干跑店')")
    db_conn.commit()

    config = push_agent.PushAgentConfig(
        provider="openai",
        api_key="sk-mock",
        base_url="https://api.openai.com/v1",
        model="mock-model",
        timeout_s=5,
        retries=0,
        lark_webhook_url="",
        lark_webhook_secret="",
        channel="feishu",
        max_items=10,
    )

    with patch("push_agent.generate_push_report", return_value="模拟报告内容"):
        result = push_agent.run_push_pipeline(db_conn, config, dry_run=True)
        assert result["status"] == "dry_run"
        assert result["merchants"] == 1
        assert "模拟报告内容" in result["report"]

    # 验证未写入 push_records
    assert not push_records.is_pushed(db_conn, push_records.ENTITY_TYPE_MERCHANT, "m-mock", channel="feishu")


def test_run_push_pipeline_live_success(db_conn, monkeypatch):
    """测试真实推送模式：成功投递并记录 push_records。"""
    init_schema(db_conn)
    db_conn.execute("INSERT INTO merchants (merchant_id, canonical_name) VALUES ('m-live', '正式推送商户')")
    db_conn.execute("INSERT INTO ticketmaster_concerts (concert_id, title) VALUES ('c-live', '正式演唱会')")
    db_conn.commit()

    config = push_agent.PushAgentConfig(
        provider="openai",
        api_key="sk-mock",
        base_url="https://api.openai.com/v1",
        model="mock-model",
        timeout_s=5,
        retries=0,
        lark_webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/mock",
        lark_webhook_secret="",
        channel="feishu",
        max_items=10,
    )

    with patch("push_agent.generate_push_report", return_value="模拟推送报告"), \
         patch("push_agent.send_to_lark", return_value={"code": 0}):
        result = push_agent.run_push_pipeline(db_conn, config, dry_run=False)
        assert result["status"] == "success"
        assert result["merchants"] == 1
        assert result["concerts"] == 1

    # 验证商户和演唱会均被标记为成功推送
    assert push_records.is_pushed(db_conn, push_records.ENTITY_TYPE_MERCHANT, "m-live", channel="feishu")
    assert push_records.is_pushed(db_conn, push_records.ENTITY_TYPE_CONCERT, "c-live", channel="feishu")

    # 再次查询待推送，两者均不再出现
    unpushed_m, unpushed_c = push_agent.fetch_unpushed_data(db_conn, channel="feishu")
    assert not any(m["merchant_id"] == "m-live" for m in unpushed_m)
    assert not any(c["concert_id"] == "c-live" for c in unpushed_c)


def _make_config(**overrides) -> push_agent.PushAgentConfig:
    defaults = dict(
        provider="openai",
        api_key="sk-mock",
        base_url="https://api.openai.com/v1",
        model="mock-model",
        timeout_s=5,
        retries=0,
        lark_webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/merchant",
        lark_webhook_secret="merchant-secret",
        channel="feishu",
        max_items=20,
        concert_lark_webhook_url="",
        concert_lark_webhook_secret="",
    )
    defaults.update(overrides)
    return push_agent.PushAgentConfig(**defaults)


def _insert_tm_concert(
    conn,
    concert_id: str,
    title: str,
    *,
    status: str = "active",
    raw_data: dict | None = None,
    artist_name: str = "",
    venue_name: str = "National Stadium",
    event_url: str | None = None,
    updated_at: datetime | None = None,
):
    url = event_url or f"https://ticketmaster.sg/activity/detail/{concert_id}"
    conn.execute(
        """INSERT INTO ticketmaster_concerts (
               concert_id, source, title, artist_name, venue_name, city, country,
               event_url, raw_data, status, updated_at
           ) VALUES (%s, 'ticketmaster.sg', %s, %s, %s, 'Singapore', 'SG', %s, %s, %s, COALESCE(%s, CURRENT_TIMESTAMP))""",
        (concert_id, title, artist_name, venue_name, url, json.dumps(raw_data or {}), status, updated_at),
    )
    conn.commit()


def _insert_hkt_concert(
    conn,
    concert_id: str,
    title: str,
    *,
    status: str = "active",
    raw_data: dict | None = None,
    venue_name: str = "啟德主場館",
    city: str = "九龙",
    event_url: str | None = None,
    updated_at: datetime | None = None,
):
    url = event_url or f"https://hkt.hkticketing.com/hant/#/allEvents/detail?projectId={concert_id}"
    conn.execute(
        """INSERT INTO hkticketing_concerts (
               concert_id, source, title, venue_name, city, country,
               event_url, raw_data, status, updated_at
           ) VALUES (%s, 'hkt.hkticketing.com', %s, %s, %s, 'HK', %s, %s, %s, COALESCE(%s, CURRENT_TIMESTAMP))""",
        (concert_id, title, venue_name, city, url, json.dumps(raw_data or {}), status, updated_at),
    )
    conn.commit()


def _insert_occurrence(
    conn,
    *,
    table: str,
    occurrence_id: str,
    concert_id: str,
    start_at: datetime,
    ticket_status: str = "available",
    status: str = "upcoming",
    ticket_url: str = "https://example.com/buy",
    first_seen_at: datetime | None = None,
):
    conn.execute(
        f"""INSERT INTO {table} (
                occurrence_id, concert_id, source_event_id, start_at, display_date,
                ticket_url, ticket_status, status, first_seen_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, COALESCE(%s, CURRENT_TIMESTAMP))""",
        (
            occurrence_id,
            concert_id,
            occurrence_id,
            start_at,
            start_at.strftime("%d %b %Y"),
            ticket_url,
            ticket_status,
            status,
            first_seen_at,
        ),
    )
    conn.commit()


def test_resolve_concert_webhook_secret_isolation():
    """配置独立演唱会 Webhook 时不应继承商户 Webhook 的签名密钥。"""
    fallback_cfg = _make_config()
    assert fallback_cfg.resolve_concert_webhook() == (
        "https://open.feishu.cn/open-apis/bot/v2/hook/merchant",
        "merchant-secret",
    )

    isolated_cfg = _make_config(
        concert_lark_webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/concert",
        concert_lark_webhook_secret="",
    )
    assert isolated_cfg.resolve_concert_webhook() == (
        "https://open.feishu.cn/open-apis/bot/v2/hook/concert",
        "",
    )

    signed_cfg = _make_config(
        concert_lark_webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/concert",
        concert_lark_webhook_secret="concert-secret",
    )
    assert signed_cfg.resolve_concert_webhook() == (
        "https://open.feishu.cn/open-apis/bot/v2/hook/concert",
        "concert-secret",
    )


def test_is_concert_cancelled():
    assert concert_push.is_concert_cancelled({"title": "[CANCELLED] Gareth Gates Live", "status": "active"})
    assert concert_push.is_concert_cancelled({"title": "正常标题", "status": "cancelled"})
    assert concert_push.is_concert_cancelled({"title": "某歌手演唱会演出取消公告", "status": "active"})
    assert concert_push.is_concert_cancelled(
        {"title": "正常标题", "status": "active"},
        [{"status": "cancelled"}, {"status": "cancelled"}],
    )
    assert not concert_push.is_concert_cancelled(
        {"title": "Jay Chou Carnival II", "status": "active"},
        [{"status": "upcoming"}],
    )
    # 被正式项目替代的 HKT 预热公告（status='ended' + 场次 'cancelled'）不应误判为真实取消
    assert not concert_push.is_concert_cancelled(
        {"concert_id": "hkt:news:68", "title": "EVAN FAN LIVE 'EVERLASTING' IN HONG KONG", "status": "ended"},
        [{"status": "cancelled"}],
    )


def test_extract_sale_windows_and_classify_ticket_state():
    now = datetime(2026, 12, 26, 9, 0, tzinfo=timezone.utc)

    # 1. Ticketmaster presales 优先解析 -> upcoming_sale
    tm_presale = {
        "source": "ticketmaster.sg",
        "title": "AKMU Asia Tour",
        "status": "active",
        "raw_data": {
            "data_layer": {
                "games": [
                    {
                        "presales": [
                            {"presaleName": "General Sales", "presaleStartDatetime": "2027-01-06T04:00:00Z"},
                            {"presaleName": "Membership Presale", "presaleStartDatetime": "2027-01-05T04:00:00Z"},
                        ]
                    }
                ]
            }
        },
    }
    state = concert_push.classify_ticket_state(tm_presale, [{"ticket_status": "unavailable", "status": "upcoming"}], now=now)
    assert state["state"] == "upcoming_sale"
    assert state["badge"] == "🟡待开票(01-05 12:00)"
    assert state["next_sale"]["label"] == "Membership Presale"

    # 2. Ticketmaster calendar_events.events[].onSale fallback
    tm_fallback = {
        "source": "ticketmaster.sg",
        "title": "Tokisen Live",
        "status": "active",
        "raw_data": {
            "calendar_events": {
                "events": [
                    {"onSale": '<div class="event-unavailable">Sale starts on 27 Dec 2026 (Sun.) 12:00 pm <br>24 hour(s) left</div>'}
                ]
            }
        },
    }
    sales = concert_push.extract_sale_windows(tm_fallback, now=now)
    assert sales["next_sale"]["start_at"] == datetime(2026, 12, 27, 4, 0, tzinfo=timezone.utc)

    # 3. HKT waitingroomOnSaleTime / countDownEndTimeMillis (ms epoch)
    hk_ms = int(datetime(2026, 12, 28, 2, 0, tzinfo=timezone.utc).timestamp() * 1000)
    hkt_event = {
        "source": "hkt.hkticketing.com",
        "title": "HKT Upcoming",
        "status": "active",
        "raw_data": {"project": {"countDownEndTimeMillis": hk_ms}},
    }
    hk_state = concert_push.classify_ticket_state(hkt_event, [{"ticket_status": "unavailable", "status": "upcoming"}], now=now)
    assert hk_state["state"] == "upcoming_sale"
    assert hk_state["badge"] == "🟡待开票(12-28 10:00)"

    # 4. 混合有票/无票 -> 🟢部分有票
    mixed_state = concert_push.classify_ticket_state(
        {"source": "hkt.hkticketing.com", "title": "Bruno Mars", "status": "active", "raw_data": {}},
        [
            {"ticket_status": "available", "status": "upcoming"},
            {"ticket_status": "unavailable", "status": "upcoming"},
        ],
        now=now,
    )
    assert mixed_state["state"] == "available"
    assert mixed_state["badge"] == "🟢部分有票"

    # 5. 无未来开票且全部 unavailable -> ⚪暂售罄
    sold_out_state = concert_push.classify_ticket_state(
        {"source": "hkt.hkticketing.com", "title": "Joey Yung", "status": "active", "raw_data": {}},
        [{"ticket_status": "unavailable", "status": "upcoming"}],
        now=now,
    )
    assert sold_out_state["state"] == "sold_out"
    assert sold_out_state["badge"] == "⚪暂售罄"


def test_daily_concert_four_triggers_and_idempotency(db_conn):
    """覆盖日常 4 类触发（新官宣 / 48h 开票 / 14d 提醒且无 T-3d / 异动）及冷启动与幂等性。"""
    init_schema(db_conn)
    now = datetime(2026, 12, 26, 9, 0, tzinfo=timezone.utc)
    old_push = now - timedelta(days=20)
    recent_push = now - timedelta(days=2)

    # 1. new: 正常未推送 -> 触发；已取消未推送 / 已结束未推送 -> 跳过
    _insert_tm_concert(db_conn, "c-new", "New Active Show")
    _insert_occurrence(db_conn, table="ticketmaster_concert_occurrences", occurrence_id="o-new-1", concert_id="c-new", start_at=now + timedelta(days=10))
    _insert_tm_concert(db_conn, "c-new-cancel", "[CANCELLED] New Cancelled")
    _insert_occurrence(db_conn, table="ticketmaster_concert_occurrences", occurrence_id="o-nc-1", concert_id="c-new-cancel", start_at=now + timedelta(days=10))
    _insert_tm_concert(db_conn, "c-ended", "Ended Show", status="ended")
    _insert_occurrence(db_conn, table="ticketmaster_concert_occurrences", occurrence_id="o-end-1", concert_id="c-ended", start_at=now - timedelta(days=1), status="started")

    # 2. onsale_soon: 24h 后开票（已推送过）-> 触发；72h 后 / 已开票 / 同日 new -> 不触发
    _insert_tm_concert(
        db_conn, "c-sale-24h", "Sale In 24h",
        raw_data={"data_layer": {"games": [{"presales": [{"presaleName": "General Sales", "presaleStartDatetime": (now + timedelta(hours=24)).isoformat()}]}]}},
    )
    _insert_occurrence(db_conn, table="ticketmaster_concert_occurrences", occurrence_id="o-s24", concert_id="c-sale-24h", start_at=now + timedelta(days=50), ticket_status="unavailable")
    push_records.mark_push_success(db_conn, push_records.ENTITY_TYPE_CONCERT, "c-sale-24h", channel="feishu", payload_snapshot={"title": "Sale In 24h", "occurrence_ids": ["o-s24"], "ticket_state": "upcoming_sale"})

    _insert_tm_concert(
        db_conn, "c-sale-72h", "Sale In 72h",
        raw_data={"data_layer": {"games": [{"presales": [{"presaleName": "General Sales", "presaleStartDatetime": (now + timedelta(hours=72)).isoformat()}]}]}},
    )
    _insert_occurrence(db_conn, table="ticketmaster_concert_occurrences", occurrence_id="o-s72", concert_id="c-sale-72h", start_at=now + timedelta(days=50), ticket_status="unavailable")
    push_records.mark_push_success(db_conn, push_records.ENTITY_TYPE_CONCERT, "c-sale-72h", channel="feishu", payload_snapshot={"title": "Sale In 72h", "occurrence_ids": ["o-s72"], "ticket_state": "upcoming_sale"})

    # 3. remind_14d: 12d 有票且推送超过 5d -> 触发；3d / 6d / 16d / sold_out / 近期推送 -> 不触发
    for cid, days, tstatus, pushed_at in (
        ("c-rem-12d", 12, "available", old_push),
        ("c-rem-3d", 3, "available", old_push),
        ("c-rem-6d", 6, "available", old_push),
        ("c-rem-16d", 16, "available", old_push),
        ("c-rem-sold", 12, "unavailable", old_push),
        ("c-rem-cool", 12, "available", recent_push),
    ):
        _insert_tm_concert(db_conn, cid, f"Show {cid}")
        _insert_occurrence(db_conn, table="ticketmaster_concert_occurrences", occurrence_id=f"o-{cid}", concert_id=cid, start_at=now + timedelta(days=days), ticket_status=tstatus)
        push_records.mark_push_success(
            db_conn, push_records.ENTITY_TYPE_CONCERT, cid, channel="feishu",
            payload_snapshot={"title": f"Show {cid}", "occurrence_ids": [f"o-{cid}"], "ticket_state": "available" if tstatus == "available" else "sold_out"},
        )
        db_conn.execute("UPDATE push_records SET last_pushed_at = %s WHERE entity_type = %s AND entity_id = %s", (pushed_at, push_records.ENTITY_TYPE_CONCERT, cid))
    db_conn.commit()

    # 4a. anomaly cancelled: 未来场次取消 -> 触发；过去场次取消 -> 不触发
    _insert_tm_concert(db_conn, "c-anom-cancel", "[CANCELLED] Future Cancelled")
    _insert_occurrence(db_conn, table="ticketmaster_concert_occurrences", occurrence_id="o-ac", concert_id="c-anom-cancel", start_at=now + timedelta(days=25), ticket_status="unavailable")
    push_records.mark_push_success(db_conn, push_records.ENTITY_TYPE_CONCERT, "c-anom-cancel", channel="feishu", payload_snapshot={"title": "Future Cancelled", "occurrence_ids": ["o-ac"], "ticket_state": "available"})

    _insert_tm_concert(db_conn, "c-past-cancel", "[CANCELLED] Past Cancelled")
    _insert_occurrence(db_conn, table="ticketmaster_concert_occurrences", occurrence_id="o-pc", concert_id="c-past-cancel", start_at=now - timedelta(days=5), ticket_status="unavailable", status="started")
    push_records.mark_push_success(db_conn, push_records.ENTITY_TYPE_CONCERT, "c-past-cancel", channel="feishu", payload_snapshot={"title": "Past Cancelled"})

    # HKT 预热公告被正式项目替代（ended + occ cancelled）-> 不得触发 cancelled 异动
    _insert_hkt_concert(db_conn, "hkt:news:68", "EVAN FAN LIVE 'EVERLASTING' IN HONG KONG", status="ended")
    _insert_occurrence(db_conn, table="hkticketing_concert_occurrences", occurrence_id="o-news-68", concert_id="hkt:news:68", start_at=now + timedelta(days=56), ticket_status="coming_soon", status="cancelled")
    push_records.mark_push_success(db_conn, push_records.ENTITY_TYPE_CONCERT, "hkt:news:68", channel="feishu", payload_snapshot={"title": "EVAN FAN LIVE 'EVERLASTING' IN HONG KONG"})

    # 4b. anomaly extra_show: 有基线快照且新增场次 -> 触发；旧版无快照且场次已入库 > 3d -> 冷启动不误报
    _insert_tm_concert(db_conn, "c-extra", "Extra Show Concert")
    _insert_occurrence(db_conn, table="ticketmaster_concert_occurrences", occurrence_id="o-ex-1", concert_id="c-extra", start_at=now + timedelta(days=40))
    _insert_occurrence(db_conn, table="ticketmaster_concert_occurrences", occurrence_id="o-ex-2", concert_id="c-extra", start_at=now + timedelta(days=41))
    push_records.mark_push_success(db_conn, push_records.ENTITY_TYPE_CONCERT, "c-extra", channel="feishu", payload_snapshot={"title": "Extra Show Concert", "occurrence_ids": ["o-ex-1"], "ticket_state": "available"})

    _insert_hkt_concert(db_conn, "c-legacy-joey", "Legacy Joey Show")
    _insert_occurrence(
        db_conn, table="hkticketing_concert_occurrences", occurrence_id="o-lg-1", concert_id="c-legacy-joey",
        start_at=now + timedelta(days=23), ticket_status="available", first_seen_at=old_push,
    )
    _insert_occurrence(
        db_conn, table="hkticketing_concert_occurrences", occurrence_id="o-lg-2", concert_id="c-legacy-joey",
        start_at=now + timedelta(days=24), ticket_status="available", first_seen_at=now - timedelta(days=10),
    )
    push_records.mark_push_success(db_conn, push_records.ENTITY_TYPE_CONCERT, "c-legacy-joey", channel="feishu", payload_snapshot={"title": "Legacy Joey Show"})
    db_conn.execute("UPDATE push_records SET last_pushed_at = %s WHERE entity_type = %s AND entity_id = 'c-legacy-joey'", (old_push, push_records.ENTITY_TYPE_CONCERT))
    db_conn.commit()

    # 4c. anomaly back_on_sale: sold_out -> available -> 触发；available -> sold_out -> 静默更新基线
    _insert_tm_concert(db_conn, "c-back", "Back On Sale Show")
    _insert_occurrence(db_conn, table="ticketmaster_concert_occurrences", occurrence_id="o-bk", concert_id="c-back", start_at=now + timedelta(days=35), ticket_status="available")
    push_records.mark_push_success(db_conn, push_records.ENTITY_TYPE_CONCERT, "c-back", channel="feishu", payload_snapshot={"title": "Back On Sale Show", "occurrence_ids": ["o-bk"], "ticket_state": "sold_out"})

    _insert_tm_concert(db_conn, "c-became-sold", "Became Sold Out Show")
    _insert_occurrence(db_conn, table="ticketmaster_concert_occurrences", occurrence_id="o-bs", concert_id="c-became-sold", start_at=now + timedelta(days=35), ticket_status="unavailable")
    push_records.mark_push_success(db_conn, push_records.ENTITY_TYPE_CONCERT, "c-became-sold", channel="feishu", payload_snapshot={"title": "Became Sold Out Show", "occurrence_ids": ["o-bs"], "ticket_state": "available"})

    # 第一次 collect 断言精准命中
    bundle = concert_push.collect_daily_concert_alerts(db_conn, channel="feishu", now=now)
    assert [c["concert_id"] for c in bundle["new"]] == ["c-new"]
    assert [c["concert_id"] for c in bundle["onsale_soon"]] == ["c-sale-24h"]
    assert [c["concert_id"] for c in bundle["remind_14d"]] == ["c-rem-12d"]
    assert [c["concert_id"] for c in bundle["cancelled"]] == ["c-anom-cancel"]
    assert [c["concert_id"] for c in bundle["extra_show"]] == ["c-extra"]
    assert [c["concert_id"] for c in bundle["back_on_sale"]] == ["c-back"]

    # 真实发送一次
    cfg = _make_config()
    with patch("push_agent.send_to_lark", return_value={"code": 0}) as mock_send:
        res1 = push_agent.run_push_pipeline(db_conn, cfg, scope="concerts", concert_mode="daily", no_llm=True, now=now)
        assert res1["status"] == "success"
        assert res1["cards_sent"] == 1
        assert mock_send.call_count == 1
        sent_card = mock_send.call_args[0][1]
        assert sent_card["card"]["header"]["template"] == "purple"

    # 验证旧快照被补全，且 available -> sold_out 基线被更新
    legacy_rec = push_records.get_push_record(db_conn, push_records.ENTITY_TYPE_CONCERT, "c-legacy-joey", channel="feishu")
    assert set(legacy_rec["payload_snapshot"]["occurrence_ids"]) == {"o-lg-1", "o-lg-2"}
    assert legacy_rec["payload_snapshot"]["ticket_state"] == "available"
    sold_rec = push_records.get_push_record(db_conn, push_records.ENTITY_TYPE_CONCERT, "c-became-sold", channel="feishu")
    assert sold_rec["payload_snapshot"]["ticket_state"] == "sold_out"

    # 同日二次运行完全幂等 -> 0 条推送
    with patch("push_agent.send_to_lark") as mock_send:
        res2 = push_agent.run_push_pipeline(db_conn, cfg, scope="concerts", concert_mode="daily", no_llm=True, now=now)
        assert res2["status"] == "empty"
        assert res2["cards_sent"] == 0
        mock_send.assert_not_called()


def test_weekly_concert_digest_content_fallback_and_idempotency(db_conn):
    """覆盖每周 30 天演出日历：分组、保留暂售罄、过滤取消、远期折叠、LLM 失败回退与按周去重。"""
    init_schema(db_conn)
    now = datetime(2026, 12, 26, 9, 0, tzinfo=timezone.utc)  # 2026-W52

    # HK 30天内：有票 + 暂售罄
    _insert_hkt_concert(db_conn, "hk-avail", "郭富城跨年", venue_name="啟德主場館")
    _insert_occurrence(db_conn, table="hkticketing_concert_occurrences", occurrence_id="o-hk1", concert_id="hk-avail", start_at=now + timedelta(days=5), ticket_status="available")
    _insert_hkt_concert(db_conn, "hk-sold", "容祖兒 AURA", venue_name="啟德主場館")
    _insert_occurrence(db_conn, table="hkticketing_concert_occurrences", occurrence_id="o-hk2", concert_id="hk-sold", start_at=now + timedelta(days=20), ticket_status="unavailable")

    # SG 30天内：有票 + 已取消（应过滤）
    _insert_tm_concert(db_conn, "sg-jay", "Jay Chou Carnival", artist_name="Jay Chou")
    _insert_occurrence(db_conn, table="ticketmaster_concert_occurrences", occurrence_id="o-sg1", concert_id="sg-jay", start_at=now + timedelta(days=13), ticket_status="available")
    _insert_tm_concert(db_conn, "sg-cancel", "[CANCELLED] Gareth Gates")
    _insert_occurrence(db_conn, table="ticketmaster_concert_occurrences", occurrence_id="o-sgc", concert_id="sg-cancel", start_at=now + timedelta(days=27), ticket_status="unavailable")

    # 30天外但 14天内即将开票 -> 既出现在近期开票区，也计入远期折叠
    _insert_tm_concert(
        db_conn, "sg-akmu", "AKMU Asia Tour", artist_name="AKMU",
        raw_data={"data_layer": {"games": [{"presales": [{"presaleName": "General Sales", "presaleStartDatetime": (now + timedelta(days=10)).isoformat()}]}]}},
    )
    _insert_occurrence(db_conn, table="ticketmaster_concert_occurrences", occurrence_id="o-sg-akmu", concert_id="sg-akmu", start_at=now + timedelta(days=55), ticket_status="unavailable")

    cfg = _make_config()

    # 1. dry-run 不写库且在 LLM 报错时静默回退默认导语
    with patch("push_agent.call_llm", side_effect=RuntimeError("LLM down")), \
         patch("push_agent.send_to_lark") as mock_send:
        dry_res = push_agent.run_push_pipeline(db_conn, cfg, scope="concerts", concert_mode="weekly", dry_run=True, now=now)
        assert dry_res["status"] == "dry_run"
        assert dry_res["digest_id"] == "2026-W52"
        assert "未来 30 天港新共有 **3** 场演出" in dry_res["report"]
        assert "近期即将开票" in dry_res["report"]
        assert "AKMU Asia Tour" in dry_res["report"]
        assert "郭富城跨年" in dry_res["report"]
        assert "⚪暂售罄" in dry_res["report"]
        assert "容祖兒 AURA" in dry_res["report"]
        assert "Gareth Gates" not in dry_res["report"]
        assert "30 天后还有 **1** 场远期演出" in dry_res["report"]
        mock_send.assert_not_called()
    assert not push_records.is_pushed(db_conn, push_records.ENTITY_TYPE_CONCERT_WEEKLY_DIGEST, "2026-W52", channel="feishu")

    # 2. 真实发送成功 -> 记录 2026-W52
    with patch("push_agent.send_to_lark", return_value={"code": 0}) as mock_send:
        live_res = push_agent.run_push_pipeline(db_conn, cfg, scope="concerts", concert_mode="weekly", no_llm=True, now=now)
        assert live_res["status"] == "success"
        assert live_res["cards_sent"] == 1
        assert mock_send.call_args[0][1]["card"]["header"]["template"] == "turquoise"
    assert push_records.is_pushed(db_conn, push_records.ENTITY_TYPE_CONCERT_WEEKLY_DIGEST, "2026-W52", channel="feishu")

    # 3. 同周重跑跳过
    with patch("push_agent.send_to_lark") as mock_send:
        skip_res = push_agent.run_push_pipeline(db_conn, cfg, scope="concerts", concert_mode="weekly", no_llm=True, now=now)
        assert skip_res["status"] == "skipped"
        assert skip_res["cards_sent"] == 0
        mock_send.assert_not_called()

    # 4. --force 强制重发
    with patch("push_agent.send_to_lark", return_value={"code": 0}) as mock_send:
        force_res = push_agent.run_push_pipeline(db_conn, cfg, scope="concerts", concert_mode="weekly", force=True, no_llm=True, now=now)
        assert force_res["status"] == "success"
        assert force_res["cards_sent"] == 1
        assert mock_send.call_count == 1


def test_split_card_transaction_isolation(db_conn):
    """商户卡片成功提交后，即使演唱会卡片发送失败也不回滚商户推送记录。"""
    init_schema(db_conn)
    db_conn.execute("INSERT INTO merchants (merchant_id, canonical_name) VALUES ('m-iso', '隔离测试店')")
    _insert_tm_concert(db_conn, "c-iso", "Isolation Show")
    db_conn.commit()

    cfg = _make_config(
        concert_lark_webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/concert-fail",
    )

    def fake_send(url, card, secret=""):
        if "concert-fail" in url:
            raise RuntimeError("concert webhook timeout")
        return {"code": 0}

    with patch("push_agent.generate_push_report", return_value="商户报告"), \
         patch("push_agent.send_to_lark", side_effect=fake_send):
        with pytest.raises(RuntimeError, match="concert webhook timeout"):
            push_agent.run_push_pipeline(db_conn, cfg, scope="all", no_llm=True)

    assert push_records.is_pushed(db_conn, push_records.ENTITY_TYPE_MERCHANT, "m-iso", channel="feishu")
    rec_c = push_records.get_push_record(db_conn, push_records.ENTITY_TYPE_CONCERT, "c-iso", channel="feishu")
    assert rec_c is not None and rec_c["push_status"] == push_records.STATUS_FAILED
