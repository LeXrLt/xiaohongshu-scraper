"""HKT 香港快達票演唱会解析、分表幂等和断点测试。"""

import json
from copy import deepcopy
from datetime import datetime, timezone
from unittest.mock import Mock, call

import pytest
from psycopg2.errors import NotNullViolation

import hkticketing
import push_records

NOW = datetime(2026, 10, 1, tzinfo=timezone.utc)


def project(token: str, title: str, event_token: str, *, type_name: str = "流行音樂") -> dict:
    return {
        "projectToken": token,
        "projectName": title,
        "projectTypeName": type_name,
        "cityName": "香港",
        "siteName": "亞洲國際博覽館Arena",
        "imgUrl": "https://g-assets.maitix.com/181/example.jpg",
        "projectDetail": (
            "<div><strong><span>主辦：</span></strong>萬星娛樂</div>"
            "<p>節目簡介﹕</p><p>演出介紹</p>"
        ),
        "eventVoList": [{
            "eventToken": event_token,
            "eventCaption": "2026年11月21日 (星期六) 下午5時",
            "priceVoList": [{"price": "688", "sellOut": True}, {"price": "988", "sellOut": False}],
        }],
    }


def list_payload(
    projects: list[dict],
    *,
    next_page: bool = False,
    page: int = 1,
    total_row: int | None = None,
) -> dict:
    return {
        "code": "200",
        "data": {
            "dataList": projects,
            "page": page,
            "pageSize": 10,
            "totalPage": 2 if next_page else 1,
            "totalRow": len(projects) if total_row is None else total_row,
            "nextPage": next_page,
        },
        "success": True,
    }


def test_category_and_project_filters_only_keep_concerts():
    category_id = hkticketing.resolve_concert_category({
        "data": [{"projectTypeId": "133002", "projectTypeName": "演唱會"}],
    })
    assert category_id == "133002"
    rows, metadata = hkticketing.parse_project_list({
        **list_payload([
            project("p1", "演唱會一", "e1"),
            project("parking", "場館泊車證", "e2", type_name="停車場"),
        ]),
    })
    assert [row["projectToken"] for row in rows] == ["p1"]
    assert metadata["nextPage"] is False
    hkticketing._validate_project_page(rows, metadata, expected_total=2, page=1)


def test_hkt_signature_matches_page_request_contract():
    params = {
        "page": 1,
        "pageSize": 12,
        "projectClass": "133002",
        "city": "",
        "startTime": "",
        "endTime": "",
        "projectName": "",
        "areaId": "",
        "langType": "3",
    }
    expected = "0be4b9cb64975caa398d5994b6d43f4d"
    assert hkticketing._hkt_signature(params, 1793956488767) == expected
    assert hkticketing._hkt_signature({**params, "langType": "999"}, 1793956488767) == expected


def test_incomplete_first_page_is_rejected_before_completion(db_conn):
    projects = [
        project("p1", "HKT One", "e1"),
        project("p2", "HKT Two", "e2"),
    ]

    class IncompleteClient(_FakeClient):
        def fetch_categories(self):
            return {
                "data": [{
                    "projectTypeId": "133002",
                    "projectTypeName": "演唱會",
                    "saleProjectCount": 3,
                }],
            }

        def fetch_projects(self, *, page, page_size, category_id):
            return list_payload(projects, total_row=2)

    with pytest.raises(RuntimeError, match="列表总数校验失败"):
        hkticketing.crawl(db_conn, IncompleteClient(projects), now=NOW)
    state = hkticketing.xhs_storage.get_crawl_state(db_conn, hkticketing.TASK_ID)
    assert state["status"] == "failed"
    assert "3 场" in state["last_error"]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026年11月21日 (星期六) 下午5時", "2026-11-21T09:00:00+00:00"),
        ("2027年2月20日（星期六）晚上7時正", "2027-02-20T11:00:00+00:00"),
        ("2027年2月20日 下午5时正", "2027-02-20T09:00:00+00:00"),
        ("2026年11月21日 中午12時30分", "2026-11-21T04:30:00+00:00"),
        ("28 Nov 2026 (Sat) 7:00 PM", "2026-11-28T11:00:00+00:00"),
        ("28 Nov 2026 (Sat) 7PM", "2026-11-28T11:00:00+00:00"),
        ("28 Nov 2026 7:00PM", "2026-11-28T11:00:00+00:00"),
        ("28 Nov 2026 19:00", "2026-11-28T11:00:00+00:00"),
        ("28 November 2026 7:30 pm", "2026-11-28T11:30:00+00:00"),
        ("Nov 28, 2026 7:00 PM", "2026-11-28T11:00:00+00:00"),
        ("2026-11-28 19:00", "2026-11-28T11:00:00+00:00"),
        ("2027年1月29日 (星期五) 下午5時15分至晚上10時", "2027-01-29T09:15:00+00:00"),
        ("2026年11月21日 上午10時", "2026-11-21T02:00:00+00:00"),
    ],
)
def test_chinese_datetime_is_converted_from_hong_kong_time(value, expected):
    assert hkticketing._parse_chinese_datetime(value).isoformat() == expected
    assert hkticketing._parse_chinese_datetime(value, require_time=True).isoformat() == expected


def test_bare_integer_after_date_is_ignored():
    value = "2027年2月20日 2"
    assert hkticketing._parse_chinese_datetime(value, require_time=True) is None
    assert hkticketing._parse_chinese_datetime(value).isoformat() == "2027-02-19T16:00:00+00:00"


def test_detail_parser_maps_promoter_ticket_status_and_does_not_guess_artist():
    detail = hkticketing.parse_project_detail(
        project("50000001723001", "2026永恆開端 Desire 4 演唱會香港站", "60000002288002"),
        now=NOW,
    )
    assert detail.concert_id == "hkt:50000001723001"
    assert detail.artist_name == ""
    assert detail.artist_id == ""
    assert detail.promoter == "萬星娛樂"
    assert detail.city == "香港"
    assert detail.country == "HK"
    assert detail.event_url.endswith("#/allEvents/detail?projectId=50000001723001")
    assert detail.occurrences[0]["start_at"].isoformat() == "2026-11-21T09:00:00+00:00"
    assert detail.occurrences[0]["ticket_status"] == "available"
    assert "節目簡介" in detail.description
    assert detail.occurrences[0]["ticket_url"].endswith("activityId=50000001723001")


def test_source_hash_ignores_volatile_hkt_counters():
    first = project("p1", "HKT Live", "e1")
    second = deepcopy(first)
    first["systemTime"] = "100"
    second["systemTime"] = "200"
    first["eventVoList"][0]["priceVoList"][0]["saleCount"] = 1
    second["eventVoList"][0]["priceVoList"][0]["saleCount"] = 99
    assert (
        hkticketing.parse_project_detail(first, now=NOW).source_hash
        == hkticketing.parse_project_detail(second, now=NOW).source_hash
    )


def test_upsert_is_idempotent_and_unified_view_keeps_platforms_separate(db_conn):
    detail = hkticketing.parse_project_detail(
        project("50000001723001", "HKT Live", "60000002288002"),
        now=NOW,
    )
    assert hkticketing.upsert_concert(db_conn, detail) == (1, 1)
    assert hkticketing.upsert_concert(db_conn, detail) == (1, 1)
    db_conn.execute(
        """INSERT INTO ticketmaster_concerts
           (concert_id, source, title, city, country)
           VALUES ('tm:1', 'ticketmaster.sg', 'TM Live', 'Singapore', 'SG')"""
    )
    db_conn.commit()
    assert db_conn.execute("SELECT COUNT(*) FROM hkticketing_concerts").fetchone()[0] == 1
    assert db_conn.execute("SELECT COUNT(*) FROM hkticketing_concert_occurrences").fetchone()[0] == 1
    rows = db_conn.execute(
        "SELECT concert_id, source, city, local_timezone FROM concerts_unified ORDER BY concert_id"
    ).fetchall()
    assert [(row["concert_id"], row["source"]) for row in rows] == [
        ("hkt:50000001723001", "hkt.hkticketing.com"),
        ("tm:1", "ticketmaster.sg"),
    ]
    assert rows[0]["local_timezone"] == "Asia/Hong_Kong"
    unpushed = push_records.find_unpushed_entities(
        db_conn, push_records.ENTITY_TYPE_CONCERT, limit=None
    )
    assert {row["concert_id"] for row in unpushed} == {"hkt:50000001723001", "tm:1"}


class _FakeClient:
    def __init__(self, projects: list[dict], *, interrupt_token: str = ""):
        self.projects = projects
        self.interrupt_token = interrupt_token
        self.calls: list[tuple[str, str]] = []

    def fetch_categories(self):
        return {"data": [{"projectTypeId": "133002", "projectTypeName": "演唱會"}]}

    def fetch_projects(self, *, page, page_size, category_id):
        self.calls.append(("list", str(page)))
        return list_payload(self.projects, page=page)

    def fetch_project(self, project_token):
        self.calls.append(("detail", project_token))
        if project_token == self.interrupt_token:
            raise KeyboardInterrupt
        return next(item for item in self.projects if item["projectToken"] == project_token)


def test_crawl_resumes_after_an_interrupted_detail(db_conn):
    projects = [
        project("p1", "HKT One", "e1"),
        project("p2", "HKT Two", "e2"),
    ]
    first = _FakeClient(projects, interrupt_token="p2")
    with pytest.raises(KeyboardInterrupt):
        hkticketing.crawl(db_conn, first, now=NOW)
    state = hkticketing.xhs_storage.get_crawl_state(db_conn, hkticketing.TASK_ID)
    assert json.loads(state["cursor"])["index"] == 1
    assert db_conn.execute("SELECT COUNT(*) FROM hkticketing_concerts").fetchone()[0] == 1

    second = _FakeClient(projects)
    result = hkticketing.crawl(db_conn, second, now=NOW)
    assert result["status"] == "completed"
    assert [token for kind, token in second.calls if kind == "detail"] == ["p2"]
    assert db_conn.execute("SELECT COUNT(*) FROM hkticketing_concerts").fetchone()[0] == 2


EVAN = {
    "newsId": 68,
    "newsTitle": "EVAN FAN LIVE 'EVERLASTING' IN HONG KONG",
    "imgUrl": "/images/68.jpg",
    "newsContent": (
        "<p>主辦： IME HONGKONG</p><p>公開發售日期﹕<br>待定</p>"
        "<p>節目演出地點：<br>亞洲國際博覽館 10號展館</p>"
        "<p>節目演出日期及時間:<br>2027年2月20日（星期六） 晚上7時</p>"
    ),
}

KUN = {
    "newsId": 63,
    "newsTitle": "2026 KUN「The Deadman」- Hong Kong",
    "newsContent": (
        "<p>主辦： IME HONGKONG</p><p>公開發售日期﹕<br>2026年11月7日 (星期六) 中午12時</p>"
        "<p>節目演出地點﹕<br>香港亞洲國際博覽館 Arena</p>"
        "<p>節目演出日期及時間﹕<br>2026年11月28日 (星期六) 晚上7時"
        "<br>2026年11月29日 (星期日) 晚上7時</p>"
    ),
}


@pytest.mark.parametrize(("news", "venue", "sale", "shows"), [
    (EVAN, "亞洲國際博覽館 10號展館", "待定", ["20270220T1100Z"]),
    (KUN, "香港亞洲國際博覽館 Arena", "2026年11月7日 (星期六) 中午12時",
     ["20261128T1100Z", "20261129T1100Z"]),
])
def test_cms_announcements_have_deterministic_sources_and_upcoming_shows(news, venue, sale, shows):
    detail = hkticketing.parse_news_detail(news, now=NOW)
    news_id = str(news["newsId"])
    assert detail.concert_id == f"hkt:news:{news_id}"
    assert detail.event_url == f"https://hkt.hkticketing.com/hant/#/news/detail/0/{news_id}"
    assert detail.title == news["newsTitle"]
    assert detail.artist_name == detail.artist_id == ""
    assert detail.venue_name == venue
    assert detail.promoter == "IME HONGKONG"
    assert (detail.category_name, detail.city, detail.country) == ("Concerts", "Hong Kong", "HK")
    assert detail.raw_data["source_kind"] == "cms_news"
    assert detail.raw_data["public_sale_date"] == sale
    assert detail.raw_data["source_url"] == detail.event_url
    assert detail.raw_data["news"] == news
    assert detail.image_url == ("https://hkt.hkticketing.com/images/68.jpg" if news is EVAN else "")
    assert len(detail.occurrences) == len(shows)
    for occurrence, show in zip(detail.occurrences, shows):
        source_id = f"news:{news_id}:{show}"
        assert occurrence["start_at"] == datetime.strptime(show, "%Y%m%dT%H%MZ").replace(tzinfo=timezone.utc)
        assert occurrence["source_event_id"] == source_id
        assert occurrence["occurrence_id"] == hkticketing._occurrence_id(detail.concert_id, source_id)
        assert occurrence["ticket_url"] == ""
        assert occurrence["status"] == "upcoming"
        assert occurrence["ticket_status"] == "coming_soon"
        assert occurrence["venue_name"] == venue
        assert occurrence["display_date"] in detail.description.splitlines()
        assert occurrence["raw_data"]["public_sale_date"] == sale
    revised = dict(news, systemTime="123")
    assert hkticketing.parse_news_detail(revised, now=NOW).source_hash == detail.source_hash


@pytest.mark.parametrize("title", [
    "2026 KARA 香港站 取消及退票安排", "鄭秀文 香港站 延期補場及退款安排",
    "【亞洲戶外寵物節】特別公告", "啟德主場館活動日泊車證", "取票機地點", "等候區攻略",
    "會員註冊及購票指南", "浪琴香港國際馬術盛典", "LIVE IN HK – Rescheduled",
    "Midnight Basketball", "Weekend Workshop",
])
def test_news_excludes_notices_and_non_concert_titles_even_with_a_show_schedule(title):
    news = dict(EVAN, newsTitle=title)
    assert not hkticketing.is_concert_news(news)
    assert hkticketing.parse_news_detail(news, now=NOW) is None


def test_normalized_title_exclusions_and_notice_in_third_nonempty_line():
    news = dict(EVAN, newsTitle="【Ｇａｌａ】ＮＩＧＨＴ")
    excluded = {"Gala-Night"}
    assert not hkticketing.is_concert_news(news, excluded_titles=excluded)
    assert hkticketing.parse_news_detail(news, excluded_titles=excluded, now=NOW) is None
    news["newsContent"] = "<p>Important Information</p>\n<p></p><p>Details</p><p>Refund arrangements</p>" + EVAN["newsContent"]
    assert hkticketing.parse_news_detail(news, now=NOW) is None


@pytest.mark.parametrize("body", [
    "Venue: Arena\n公開發售日期：2027年1月1日 晚上8時",
    "演出日期：2027年1月1日 晚上8時",
    "Venue: Arena\n演出日期：2027年1月1日 演出時間待定",
    "Venue:\n票價：HKD 500\n演出日期：2027年1月1日 晚上8時",
    "Venue: Arena\nDate & Time: 待定\n公開發售日期\n2027年1月1日 晚上8時",
])
def test_news_requires_both_venue_and_show_section(body):
    assert hkticketing.parse_news_detail(dict(EVAN, newsContent=body), now=NOW) is None


def test_sections_support_inline_dates_ranges_and_stop_before_later_sections():
    news = dict(EVAN, newsTitle="Live at AsiaWorld-Expo", newsContent=(
        "Venue： Macao Arena\nShow Date: 2027年1月29日 (星期五) 下午5時15分至晚上10時\n"
        "Ticket Price:\n28 Nov 2026 (Sat) 7:00 PM"
    ))
    detail = hkticketing.parse_news_detail(news, now=NOW)
    assert (detail.city, detail.country) == ("澳門", "HK")
    occurrence, = detail.occurrences
    assert occurrence["start_at"] == datetime(2027, 1, 29, 9, 15, tzinfo=timezone.utc)
    assert occurrence["end_at"] == datetime(2027, 1, 29, 14, tzinfo=timezone.utc)


@pytest.mark.parametrize("heading", ["票价", "节目介绍", "节目简介", "购票须知", "主办"])
def test_simplified_news_headings_keep_only_show_dates(heading):
    news = dict(EVAN, newsContent=(
        "节目演出地点：Arena\n公开发售日期：待定\n节目演出日期及时间：2027年2月20日 晚上7时\n"
        f"{heading}\n2027年2月21日 晚上7时"
    ))
    detail = hkticketing.parse_news_detail(news, now=NOW)
    assert detail.venue_name == "Arena"
    assert detail.raw_data["public_sale_date"] == "待定"
    occurrence, = detail.occurrences
    assert occurrence["start_at"] == datetime(2027, 2, 20, 11, tzinfo=timezone.utc)


def test_news_includes_only_strictly_future_shows():
    first_start = datetime(2026, 11, 28, 11, tzinfo=timezone.utc)
    detail = hkticketing.parse_news_detail(KUN, now=first_start)
    assert [o["source_event_id"] for o in detail.occurrences] == ["news:63:20261129T1100Z"]
    assert hkticketing.parse_news_detail(KUN, now=datetime(2026, 11, 30, tzinfo=timezone.utc)) is None


def test_browser_news_requests(monkeypatch):
    browser = hkticketing.HkticketingBrowser(request_delay_ms=(10, 10))
    browser.page = Mock()
    listing = list_payload([{"newsId": 68}])
    request = Mock(side_effect=[listing, {"data": EVAN}, {"data": []}])
    monkeypatch.setattr(browser, "_request", request)
    assert browser.fetch_news_list(page=2) == listing
    browser.page.wait_for_timeout.assert_called_with(10)
    assert browser.fetch_news_detail("68") == EVAN
    with pytest.raises(ValueError):
        browser.fetch_news_detail("bad")
    assert request.call_args_list[:2] == [
        call("/api/cms/queryMultiNewsPagerByTemplateId", {"page": 2, "templateId": "176", "langType": "3"}),
        call("/api/cms/queryMultiNews", {"newsId": "68", "langType": "3"}),
    ]


def test_browser_retries_navigation_during_user_agent_lookup():
    browser = hkticketing.HkticketingBrowser()
    browser.page = Mock(url=hkticketing.SITE_HOME_URL)
    error = RuntimeError("Execution context was destroyed, most likely because of a navigation")
    browser.page.evaluate.side_effect = [error, error, "test UA"]
    assert browser._base_headers()["User-Agent"] == "test UA"
    assert browser._base_headers()["User-Agent"] == "test UA"
    assert browser.page.evaluate.call_count == 3
    assert browser.page.wait_for_timeout.call_args_list == [call(1500), call(1500)]


@pytest.mark.parametrize(("message", "attempts"), [
    ("Execution context was destroyed, most likely because of a navigation", 3),
    ("Page has been closed", 1),
])
def test_browser_propagates_persistent_or_unrelated_errors(message, attempts):
    browser = hkticketing.HkticketingBrowser()
    browser.page = Mock(url=hkticketing.SITE_HOME_URL)
    browser.page.evaluate.side_effect = RuntimeError(message)
    with pytest.raises(RuntimeError, match=message):
        browser._base_headers()
    assert browser.page.evaluate.call_count == attempts
    assert browser.page.wait_for_timeout.call_count == attempts - 1


class _NewsClient(_FakeClient):
    def __init__(self, projects, articles, *, others=(), interrupt_news_id=""):
        super().__init__(projects)
        self.articles = articles
        self.others = others
        self.interrupt_news_id = interrupt_news_id

    def fetch_projects(self, *, page, page_size, category_id):
        if category_id == "":
            assert (page, page_size) == (1, 100)
            if self.others is None:
                raise ValueError("all categories unavailable")
            return list_payload([*self.projects, *self.others])
        return super().fetch_projects(page=page, page_size=page_size, category_id=category_id)

    def fetch_news_list(self, *, page):
        self.calls.append(("news_list", str(page)))
        return list_payload([{k: article[k] for k in ("newsId", "newsTitle")} for article in self.articles])

    def fetch_news_detail(self, news_id):
        self.calls.append(("news_detail", news_id))
        if news_id == self.interrupt_news_id:
            raise KeyboardInterrupt
        return next(article for article in self.articles if str(article["newsId"]) == news_id)


def test_resume_news_phase_after_page_limit_and_detail_interruption(db_conn):
    client = _NewsClient([], [EVAN, KUN], others=None, interrupt_news_id="63")
    limited = hkticketing.crawl(db_conn, client, now=NOW, max_pages=1)
    assert limited["status"] == "paused"
    assert limited["pages"] == 1
    assert limited["news_checked"] == limited["news_saved"] == 0
    assert ("news_list", "1") not in client.calls
    with pytest.raises(KeyboardInterrupt):
        hkticketing.crawl(db_conn, client, now=NOW)
    state = hkticketing.xhs_storage.get_crawl_state(db_conn, hkticketing.TASK_ID)
    assert json.loads(state["cursor"]) == {"phase": "news", "page": 1, "index": 1}
    resumed = _NewsClient([], [EVAN, KUN], others=None)
    result = hkticketing.crawl(db_conn, resumed, now=NOW)
    assert result["news_checked"] == result["news_saved"] == 1
    assert result["status"] == "completed"
    assert [value for kind, value in resumed.calls if kind == "news_detail"] == ["63"]
    assert db_conn.execute("SELECT count(*) FROM hkticketing_concerts").fetchone()[0] == 2
    assert db_conn.execute("SELECT count(*) FROM hkticketing_concert_occurrences").fetchone()[0] == 3


def test_official_project_retires_cms_and_filters_duplicates_and_nonconcerts(db_conn):
    next_year = db_conn.execute("SELECT EXTRACT(YEAR FROM CURRENT_TIMESTAMP)::int + 1").fetchone()[0]
    date = f"{next_year}-11-28 19:00"
    news = dict(EVAN, newsContent=f"Venue: AsiaWorld-Expo\nDate & Time: {date}")
    old = hkticketing.parse_news_detail(news)
    hkticketing.upsert_concert(db_conn, old)
    token = "50000001999999"
    official = project(token, "ＥＶＡＮ FAN LIVE【Everlasting】in Hong Kong", "concert-token")
    official["eventVoList"][0]["eventCaption"] = date
    other = project("sport", "Championship Final", "sport-token", type_name="體育")
    nonconcert = dict(news, newsId=70, newsTitle="Championship Final")
    result = hkticketing.crawl(db_conn, _NewsClient([official], [news, nonconcert], others=[other]))
    assert result["news_saved"] == 0
    assert result["status"] == "completed"
    statuses = db_conn.execute(
        """SELECT c.concert_id, c.status, o.status FROM hkticketing_concerts c
           JOIN hkticketing_concert_occurrences o USING (concert_id) ORDER BY c.concert_id"""
    ).fetchall()
    assert [tuple(row) for row in statuses] == [
        (f"hkt:{token}", "active", "upcoming"), ("hkt:news:68", "ended", "cancelled"),
    ]
    # On a subsequent crawl the active official title may exist only in storage.
    repeat = hkticketing.crawl(db_conn, _NewsClient([], [news], others=None))
    assert repeat["news_checked"] == 1
    assert repeat["news_saved"] == 0
    assert [row["concert_id"] for row in hkticketing.get_upcoming_concerts(db_conn)] == [f"hkt:{token}"]
    db_conn.execute("UPDATE hkticketing_concerts SET status='ended' WHERE concert_id=%s", (f"hkt:{token}",))
    assert hkticketing.get_upcoming_concerts(db_conn) == []


def test_old_cursor_defaults_to_project_phase():
    assert hkticketing._cursor_value('{"page":3,"index":2}') == {"phase": "projects", "page": 3, "index": 2}


def test_crawl_reads_both_cms_pages_with_a_shared_page_budget(monkeypatch):
    class PagedClient(_NewsClient):
        def fetch_news_list(self, *, page):
            self.calls.append(("news_list", str(page)))
            assert page in (1, 2)
            article = self.articles[page - 1]
            listing = list_payload([{"newsId": article["newsId"]}], page=page, next_page=page == 1)
            listing["data"].update(totalPage=2, totalRow=2)
            return listing

    conn = Mock()
    conn.execute.return_value.fetchall.return_value = []
    client = PagedClient([], [KUN, EVAN], others=None)
    monkeypatch.setattr(hkticketing, "mark_started_occurrences", Mock())
    state = {}

    def checkpoint(_conn, _task, _kind, _target, cursor, status, _error):
        state.update(cursor=cursor, status=status)

    monkeypatch.setattr(hkticketing.xhs_storage, "get_crawl_state", lambda *args: state)
    monkeypatch.setattr(hkticketing.xhs_storage, "update_crawl_state", checkpoint)
    saved = []

    def save(_conn, detail):
        saved.append(detail.concert_id)
        return 1, len(detail.occurrences)

    monkeypatch.setattr(hkticketing, "upsert_concert", save)
    first = hkticketing.crawl(conn, client, max_pages=2, now=NOW)
    assert first["status"] == "paused"
    assert first["pages"] == 2
    assert first["news_saved"] == first["news_checked"] == 1
    assert first["occurrences_saved"] == 2
    assert json.loads(state["cursor"]) == {"phase": "news", "page": 2, "index": 0}
    result = hkticketing.crawl(conn, client, max_pages=1, now=NOW)
    assert result["status"] == "completed"
    assert result["pages"] == 1
    assert result["events_saved"] == result["news_saved"] == result["news_checked"] == 1
    assert result["occurrences_saved"] == 1
    assert saved == ["hkt:news:63", "hkt:news:68"]


def test_failed_official_occurrence_preserves_active_news(db_conn):
    news = hkticketing.parse_news_detail(EVAN, now=NOW)
    hkticketing.upsert_concert(db_conn, news)
    official = hkticketing.parse_project_detail(project("p68", EVAN["newsTitle"], "e68"), now=NOW)
    official.occurrences[0]["start_at"] = None
    with pytest.raises(NotNullViolation):
        hkticketing.upsert_concert(db_conn, official)
    assert [tuple(row) for row in db_conn.execute(
        "SELECT concert_id, status FROM hkticketing_concerts"
    )] == [(news.concert_id, "active")]
    assert [tuple(row) for row in db_conn.execute(
        "SELECT concert_id, status FROM hkticketing_concert_occurrences"
    )] == [(news.concert_id, "upcoming")]


def test_detail_only_project_title_excludes_cms_when_official_has_no_showtimes(monkeypatch):
    class DetailOnlyClient(_NewsClient):
        def fetch_projects(self, *, page, page_size, category_id):
            return list_payload([{"projectToken": "p68"}])

    official = project("p68", EVAN["newsTitle"], "e68")
    official["eventVoList"] = []
    client = DetailOnlyClient([official], [EVAN])
    conn = Mock()
    conn.execute.return_value.fetchall.return_value = []
    monkeypatch.setattr(hkticketing.xhs_storage, "get_crawl_state", Mock(return_value=None))
    monkeypatch.setattr(hkticketing.xhs_storage, "update_crawl_state", Mock())
    monkeypatch.setattr(hkticketing, "mark_started_occurrences", Mock())
    save = Mock(return_value=(0, 0))
    monkeypatch.setattr(hkticketing, "upsert_concert", save)
    result = hkticketing.crawl(conn, client, now=NOW)
    assert result["status"] == "completed"
    assert result["news_checked"] == 1
    assert result["news_saved"] == 0
    save.assert_called_once()
    assert save.call_args.args[1].concert_id == "hkt:p68"
