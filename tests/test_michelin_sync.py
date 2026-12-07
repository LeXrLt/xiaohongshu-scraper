from __future__ import annotations

import csv
import io
import json
from pathlib import Path
import re
from unittest.mock import patch

import pytest

from database import Connection
import michelin
import push_records


HK = {
    "Name": "8 1/2 Otto e Mezzo - Bombana", "Address": "18 Chater Road, Central, Hong Kong, Hong Kong SAR",
    "Location": "Hong Kong, Hong Kong SAR", "Price": "$$$$", "Cuisine": "Italian,  Contemporary ",
    "Longitude": "114.15867", "Latitude": "22.28146", "PhoneNumber": "+85212345678",
    "Url": "https://guide.michelin.com/en/restaurant/8-half-otto-e-mezzo-bombana/",
    "WebsiteUrl": "https://example.org/", "Award": "3 Stars", "GreenStar": "1",
    "FacilitiesAndServices": "Reservations,Air conditioning", "Description": 'First line,\nsecond "line".',
}
SG = {**HK, "Name": "Test Bistro", "Location": "Singapore", "Address": "41 Test Road, 089855, Singapore",
      "Url": "", "Cuisine": "Asian", "Price": "$", "Award": "Bib Gourmand", "Longitude": "", "Latitude": ""}
MO = {**SG, "Name": "Jade Dragon", "Location": "Macao, Macao SAR", "Address": "Test Road, Cotai, Macao, Macao SAR",
      "Url": "https://guide.michelin.com/en/restaurant/jade-dragon", "Price": "$$$$", "Award": "3 Stars"}
HK_ID = "michelin:hk:8-half-otto-e-mezzo-bombana"
SG_ID = "michelin:sg:test-bistro"
MO_ID = "michelin:mo:jade-dragon"


def write_csv(tmp_path: Path, *rows: dict) -> Path:
    path = tmp_path / "guide.csv"
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=HK.keys())
        writer.writeheader()
        writer.writerows(rows)
    return path


def tags(conn: Connection, merchant_id: str) -> set[str]:
    rows = conn.execute("SELECT tag_id FROM merchant_tag_links WHERE merchant_id=%s AND source_note_id=''",
                        (merchant_id,))
    return {r[0] for r in rows}


def test_normalization_and_identity() -> None:
    hk, sg = (michelin.normalize_michelin_row(r) for r in (HK, SG))
    assert (hk["city"], hk["country"], hk["merchant_id"]) == ("Hong Kong", "HK", HK_ID)
    assert (sg["city"], sg["country"], sg["restaurant_id"]) == ("Singapore", "SG", SG_ID)
    assert hk["cuisine"] == ["Italian", "Contemporary"]
    assert sg["longitude"] is sg["latitude"] is None
    for location in ("Tokyo, Japan", "Paris, France", ""):
        assert michelin.normalize_michelin_row({**HK, "Location": location}) is None
    encoded = {**SG, "Url": "https://guide.michelin.com/en/restaurant/caf%C3%A9/?lang=en#menu"}
    assert michelin.normalize_michelin_row(encoded)["restaurant_id"] == "michelin:sg:caf\u00e9"
    fallback = michelin.normalize_michelin_row({**SG, "Name": " Bistro & Bar! "})
    assert fallback["restaurant_id"] == "michelin:sg:bistro-bar"


@pytest.mark.parametrize("location", ["Macau, Macau SAR", "Macao, Macao SAR"])
def test_macau_identity(location: str) -> None:
    fact = michelin.normalize_michelin_row({**MO, "Location": location})
    assert (fact["city"], fact["country"], fact["location"]) == ("Macau", "MO", location)
    assert fact["restaurant_id"] == fact["merchant_id"] == MO_ID


@pytest.mark.parametrize(("address", "expected"), [
    ("Test Road, Cotai, Macau, Macau SAR", "Cotai"),
    ("Test Road, Taipa, Macau, Macau SAR", "Taipa"),
    ("Test Road, Coloane, Macau, Macau SAR", "Coloane"),
    ("Test Road, NAPE, Macau, Macau SAR", "NAPE"),
    ("Test Road,  nApE , , MACAO, macao sar, ", "NAPE"),
    ("Cotai, Avenida de Lisboa, Macau, Macau, Macau SAR", ""),
    ("Rua Um de Fái Chi Kei, Macau, Macau SAR", ""),
    ("Macau, Macau SAR", ""),
])
def test_macau_district(address: str, expected: str) -> None:
    assert michelin._district(address, "Macau") == expected


def test_hash_tracks_exactly_the_normalized_key_fields() -> None:
    digest = michelin.normalize_michelin_row(HK)["source_hash"]
    assert re.fullmatch("[0-9a-f]{64}", digest)
    reordered = dict(reversed(HK.items()))
    same = michelin.normalize_michelin_row({**reordered, "Cuisine": "Italian,Contemporary", "GreenStar": "0"})
    assert same["source_hash"] == digest
    for key in ("Name", "Address", "Location", "Price", "Cuisine", "Award", "Description"):
        assert michelin.normalize_michelin_row({**HK, key: HK[key] + "!"})["source_hash"] != digest


def test_sync_publishes_trusted_facts(db_conn: Connection, tmp_path: Path) -> None:
    source = write_csv(tmp_path, HK, SG, {**HK, "Location": "Tokyo"}, {**HK, "Location": "Paris"})
    assert michelin.sync_michelin(db_conn, source) == {"total_read": 4, "synced": 2, "updated": 0, "skipped": 2}
    fact = db_conn.execute("SELECT * FROM michelin_restaurants WHERE restaurant_id=%s", (HK_ID,)).fetchone()
    assert fact["raw_data"] == HK
    assert fact["longitude"] == pytest.approx(114.15867)
    assert fact["latitude"] == pytest.approx(22.28146)
    assert (fact["phone_number"], fact["website_url"], fact["green_star"]) == (HK["PhoneNumber"], HK["WebsiteUrl"], 1)
    assert (fact["description"], fact["award"], fact["source_hash"]) == (
        HK["Description"], HK["Award"], michelin.normalize_michelin_row(HK)["source_hash"])
    merchant = db_conn.execute("SELECT * FROM merchants WHERE merchant_id=%s", (HK_ID,)).fetchone()
    assert (merchant["canonical_name"], merchant["city"], merchant["district"]) == (HK["Name"], "Hong Kong", "Central")
    assert (merchant["confidence"], merchant["price_basis"], merchant["reservation_info"]) == (
        1.0, "unknown", HK["FacilitiesAndServices"])
    assert merchant["cuisine"] == fact["cuisine"] == ["Italian", "Contemporary"]
    assert db_conn.execute("SELECT district FROM merchants WHERE merchant_id=%s", (SG_ID,)).fetchone()[0] == ""
    categories = db_conn.execute("SELECT merchant_id, category_id, is_primary, taxonomy_version, confidence "
                                 "FROM merchant_category_links")
    assert {tuple(row) for row in categories} == {(mid, "dining.restaurant", True, "v1", 1.0) for mid in (HK_ID, SG_ID)}
    assert tags(db_conn, HK_ID) == {"michelin", "michelin_3_star", "premium"}
    assert tags(db_conn, SG_ID) == {"michelin", "bib_gourmand", "budget"}
    assert db_conn.execute("SELECT COUNT(*) FROM merchant_extraction_candidates").fetchone()[0] == 0


def test_unchanged_only_refreshes_last_seen_and_does_not_repush(db_conn: Connection, tmp_path: Path) -> None:
    source = write_csv(tmp_path, HK)
    michelin.sync_michelin(db_conn, source)
    first = dict(db_conn.execute("SELECT * FROM michelin_restaurants").fetchone())
    entity_type = push_records.ENTITY_TYPE_MERCHANT
    [entity] = push_records.find_unpushed_entities(db_conn, entity_type=entity_type)
    assert entity["merchant_id"] == HK_ID
    push_records.mark_push_success(db_conn, entity_type, HK_ID, entity_updated_at=entity["updated_at"])

    assert michelin.sync_michelin(db_conn, source) == {"total_read": 1, "synced": 0, "updated": 0, "skipped": 1}
    [second] = [dict(r) for r in db_conn.execute("SELECT * FROM michelin_restaurants")]
    assert second.pop("last_seen_at") > first.pop("last_seen_at")
    assert second == first
    assert [r[0] for r in db_conn.execute("SELECT updated_at FROM merchants")] == [entity["updated_at"]]
    assert db_conn.execute("SELECT COUNT(*) FROM merchant_tag_links").fetchone()[0] == 3
    assert db_conn.execute("SELECT COUNT(*) FROM merchant_category_links").fetchone()[0] == 1
    assert not push_records.find_unpushed_entities(db_conn, entity_type)
    assert not push_records.find_updated_entities(db_conn, entity_type)

    changed = {**HK, "Award": "2 Stars", "Price": "$$$", "PhoneNumber": "+85211111111"}
    db_conn.execute("INSERT INTO merchant_tag_links (merchant_id, tag_id, source_note_id) VALUES "
                    "(%s, 'michelin_3_star', 'note-1'), (%s, 'sea_view', '')", (HK_ID, HK_ID))
    db_conn.commit()
    assert michelin.sync_michelin(db_conn, write_csv(tmp_path, changed)) == {
        "total_read": 1, "synced": 0, "updated": 1, "skipped": 0}
    new = db_conn.execute("SELECT * FROM michelin_restaurants").fetchone()
    assert new["first_seen_at"] == first["first_seen_at"] and new["updated_at"] > first["updated_at"]
    assert new["raw_data"] == changed and new["phone_number"] == changed["PhoneNumber"]
    assert tags(db_conn, HK_ID) == {"michelin", "michelin_2_star", "pricey", "sea_view"}
    note_tag = db_conn.execute("SELECT tag_id FROM merchant_tag_links WHERE source_note_id='note-1'").fetchone()
    assert note_tag[0] == "michelin_3_star"
    assert [r["merchant_id"] for r in push_records.find_updated_entities(db_conn, entity_type)] == [HK_ID]


def test_remaining_award_and_price_links(db_conn: Connection, tmp_path: Path) -> None:
    for award, price, expected in [
        ("1 Star", "$$", {"michelin_1_star", "under_500"}),
        ("Selected Restaurants", "", {"michelin_selected"}), ("Selected", "", {"michelin_selected"}), ("", "", set()),
    ]:
        michelin.sync_michelin(db_conn, write_csv(tmp_path, {**SG, "Award": award, "Price": price}))
        assert tags(db_conn, SG_ID) == {"michelin"} | expected


def test_dry_run_and_city_filter(db_conn: Connection, tmp_path: Path) -> None:
    source = write_csv(tmp_path, HK, SG, SG, {**SG, "Price": "$$$"})
    expected = {"total_read": 4, "synced": 1, "updated": 1, "skipped": 2}
    assert michelin.sync_michelin(db_conn, source, ["Singapore"], dry_run=True) == expected
    assert michelin.stats_michelin(db_conn)["total"] == 0
    assert db_conn.execute("SELECT COUNT(*) FROM merchant_categories").fetchone()[0] == 0
    assert michelin.sync_michelin(db_conn, source, ["Singapore"]) == expected
    before = dict(db_conn.execute("SELECT * FROM michelin_restaurants").fetchone())
    assert michelin.sync_michelin(db_conn, write_csv(tmp_path, HK, SG), dry_run=True) == {
        "total_read": 2, "synced": 1, "updated": 1, "skipped": 0}
    assert dict(db_conn.execute("SELECT * FROM michelin_restaurants").fetchone()) == before


def test_failure_rolls_back_one_restaurant_and_rerun_resumes(db_conn: Connection, tmp_path: Path) -> None:
    publish = michelin._publish_merchant

    def interrupt_after_publish(conn: Connection, fact: dict) -> None:
        publish(conn, fact)
        if fact["merchant_id"] == SG_ID:
            raise RuntimeError("interrupted")

    source = write_csv(tmp_path, HK, SG)
    with patch.object(michelin, "_publish_merchant", interrupt_after_publish), pytest.raises(RuntimeError):
        michelin.sync_michelin(db_conn, source)
    assert [r[0] for r in db_conn.execute("SELECT restaurant_id FROM michelin_restaurants")] == [HK_ID]
    assert [r[0] for r in db_conn.execute("SELECT merchant_id FROM merchants")] == [HK_ID]
    assert michelin.sync_michelin(db_conn, source) == {"total_read": 2, "synced": 1, "updated": 0, "skipped": 1}


def test_list_stats_and_http_source(db_conn: Connection, tmp_path: Path) -> None:
    body = write_csv(tmp_path, HK, SG).read_bytes()
    with patch.object(michelin, "urlopen", return_value=io.BytesIO(body)) as get:
        michelin.sync_michelin(db_conn)
    get.assert_called_once_with(michelin.DEFAULT_SOURCE_URL, timeout=30)
    assert [r["restaurant_id"] for r in michelin.list_michelin(db_conn, limit=1)] == [HK_ID]
    selected = michelin.list_michelin(db_conn, city="Singapore", award="Bib Gourmand")
    assert [r["restaurant_id"] for r in selected] == [SG_ID]
    assert not michelin.list_michelin(db_conn, city="Singapore", award="3 Stars")
    assert michelin.stats_michelin(db_conn) == {
        "total": 2, "by_city": {"Hong Kong": 1, "Singapore": 1}, "by_award": {"Bib Gourmand": 1, "3 Stars": 1}}


def test_sync_cli_uses_readonly_connection_for_preview(
    db_conn: Connection, tmp_path: Path, capsys: pytest.CaptureFixture,
) -> None:
    source = write_csv(tmp_path, HK, SG)
    with patch.object(michelin, "connect", return_value=db_conn) as connect:
        assert michelin.main(["sync", "--dry-run", "--source", str(source), "--cities", "Hong Kong"]) == 0
    connect.assert_called_once_with(readonly=True, initialize=False)
    assert json.loads(capsys.readouterr().out) == {"total_read": 2, "synced": 1, "updated": 0, "skipped": 1}


def test_macau_sync_cli_publishes_only_macau(db_conn: Connection, tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    source = write_csv(tmp_path, HK, SG, MO)
    assert michelin.main(["sync", "--source", str(source), "--cities", "Macau"]) == 0
    assert json.loads(capsys.readouterr().out) == {"total_read": 3, "synced": 1, "updated": 0, "skipped": 2}
    assert michelin.stats_michelin(db_conn) == {"total": 1, "by_city": {"Macau": 1}, "by_award": {"3 Stars": 1}}
    assert [(row["restaurant_id"], row["country"]) for row in michelin.list_michelin(db_conn, city="Macau")] == [
        (MO_ID, "MO")]
    merchant = db_conn.execute("SELECT merchant_id, city, district FROM merchants").fetchone()
    assert tuple(merchant) == (MO_ID, "Macau", "Cotai")
    assert db_conn.execute("SELECT category_id FROM merchant_category_links WHERE merchant_id=%s", (MO_ID,)
                           ).fetchone()[0] == "dining.restaurant"
    assert tags(db_conn, MO_ID) == {"michelin", "michelin_3_star", "premium"}


@pytest.mark.parametrize("city", ["Macao", "Tokyo"])
def test_sync_cli_rejects_noncanonical_city(city: str, capsys: pytest.CaptureFixture) -> None:
    with pytest.raises(SystemExit) as error:
        michelin.main(["sync", "--cities", city])
    assert error.value.code == 2
    assert "Hong Kong,Singapore,Macau" in capsys.readouterr().err
