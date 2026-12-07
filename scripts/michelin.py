"""Sync Hong Kong, Singapore, and Macau Michelin mirror facts into the merchant index."""

from __future__ import annotations

import argparse
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
import csv
import hashlib
import io
import json
from pathlib import Path
import re
import time
from typing import Any, TextIO
import unicodedata
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlsplit
from urllib.request import urlopen

from psycopg2.extras import Json

from merchant import seed_taxonomy
from database import Connection, connect


DEFAULT_SOURCE_URL = "https://raw.githubusercontent.com/ngshiheng/michelin-my-maps/main/data/michelin_my_maps.csv"
CITY_CODES = {"Hong Kong": "HK", "Singapore": "SG", "Macau": "MO"}
MACAU_DISTRICTS = {"cotai": "Cotai", "taipa": "Taipa", "coloane": "Coloane", "nape": "NAPE"}
AWARD_TAGS = {
    "3 Stars": "michelin_3_star", "2 Stars": "michelin_2_star", "1 Star": "michelin_1_star",
    "Bib Gourmand": "bib_gourmand", "Selected Restaurants": "michelin_selected", "Selected": "michelin_selected",
}
PRICE_TAGS = {"$$$$": "premium", "$$$": "pricey", "$$": "under_500", "$": "budget"}
HASH_FIELDS = ("name", "address", "location", "price", "cuisine", "award", "description")
FACT_FIELDS = (
    "name", "address", "location", "city", "country", "price", "cuisine", "longitude", "latitude",
    "phone_number", "url", "website_url", "award", "green_star", "facilities_services", "description",
    "source_hash", "raw_data",
)


def normalize_michelin_row(row: dict) -> dict | None:
    def text(key: str) -> str:
        return (row.get(key) or "").strip()

    location, name = text("Location"), text("Name")
    canonical_location = location.replace("Macao", "Macau")
    city = next((c for c in CITY_CODES if c in canonical_location), None)
    if not city or not name:
        return None
    url = text("Url")
    slug = unquote(urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1])
    if not slug:
        slug = re.sub(r"[\W_]+", "-", unicodedata.normalize("NFKC", name).casefold()).strip("-")
    if not slug:
        return None
    restaurant_id = f"michelin:{CITY_CODES[city].lower()}:{slug}"
    fact = {
        "restaurant_id": restaurant_id, "merchant_id": restaurant_id, "name": name, "address": text("Address"),
        "location": location, "city": city, "country": CITY_CODES[city], "price": text("Price"),
        "cuisine": [c.strip() for c in text("Cuisine").split(",") if c.strip()],
        "longitude": float(text("Longitude")) if text("Longitude") else None,
        "latitude": float(text("Latitude")) if text("Latitude") else None,
        "phone_number": text("PhoneNumber"), "url": url, "website_url": text("WebsiteUrl"),
        "award": text("Award"), "green_star": int(text("GreenStar") or "0"),
        "facilities_services": text("FacilitiesAndServices"), "description": text("Description"), "raw_data": row,
    }
    payload = json.dumps({k: fact[k] for k in HASH_FIELDS}, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    fact["source_hash"] = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return fact


@contextmanager
def _open_csv(source: str | Path) -> Iterator[TextIO]:
    if not str(source).startswith(("http://", "https://")):
        with Path(source).open(encoding="utf-8-sig", newline="") as stream:
            yield stream
        return
    for attempt in range(3):
        try:
            response = urlopen(str(source), timeout=30)
            break
        except (URLError, TimeoutError) as exc:
            if isinstance(exc, HTTPError):
                exc.close()
                if exc.code not in (502, 503, 504):
                    raise
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)
    with response, io.TextIOWrapper(response, encoding="utf-8-sig", newline="") as stream:
        yield stream


def _district(address: str, city: str) -> str:
    # HK mirror addresses end in district, Hong Kong[, Hong Kong SAR]. SG usually ends in a postcode.
    if city == "Hong Kong":
        parts = [part.strip() for part in address.split(",")]
        if parts[-1] == "Hong Kong SAR":
            parts.pop()
        if len(parts) >= 3 and parts[-1] == city:
            candidate = parts[-2]
            if re.fullmatch(r"[A-Za-z][A-Za-z '-]*", candidate) and not re.search(
                r"\b(Road|Street|Lane|Avenue|Building|Centre|Hotel)\b", candidate, re.I
            ):
                return candidate
    elif city == "Macau":
        parts = [part.strip().casefold() for part in address.split(",") if part.strip()]
        while parts and parts[-1] in {"macau", "macao", "macau sar", "macao sar"}:
            parts.pop()
        if parts:
            return MACAU_DISTRICTS.get(parts[-1], "")
    return ""


def _publish_merchant(conn: Connection, fact: dict) -> None:
    merchant_id = fact["merchant_id"]
    conn.execute(
        """INSERT INTO merchants (merchant_id, canonical_name, city, district, cuisine, price_basis,
                                  reservation_info, confidence)
           VALUES (%s, %s, %s, %s, %s, 'unknown', %s, 1.0)
           ON CONFLICT (merchant_id) DO UPDATE SET canonical_name=EXCLUDED.canonical_name, city=EXCLUDED.city,
               district=EXCLUDED.district, cuisine=EXCLUDED.cuisine, price_basis=EXCLUDED.price_basis,
               reservation_info=EXCLUDED.reservation_info, confidence=EXCLUDED.confidence, updated_at=NOW()""",
        (merchant_id, fact["name"], fact["city"], _district(fact["address"], fact["city"]),
         Json(fact["cuisine"]), fact["facilities_services"]),
    )
    conn.execute(
        """INSERT INTO merchant_category_links (merchant_id, category_id, is_primary, taxonomy_version, confidence)
           VALUES (%s, 'dining.restaurant', TRUE, 'v1', 1.0) ON CONFLICT DO NOTHING""", (merchant_id,),
    )
    tags = [tag for tag in ("michelin", AWARD_TAGS.get(fact["award"]), PRICE_TAGS.get(fact["price"])) if tag]
    # Only retire mirror-owned links; preserve unrelated tags and evidence from individual notes.
    conn.execute(
        """DELETE FROM merchant_tag_links WHERE merchant_id=%s AND source_note_id=''
           AND tag_id=ANY(%s) AND NOT (tag_id=ANY(%s))""",
        (merchant_id, list(AWARD_TAGS.values()) + list(PRICE_TAGS.values()), tags),
    )
    conn.execute(
        """INSERT INTO merchant_tag_links (merchant_id, tag_id, confidence)
           SELECT %s, unnest(%s::text[]), 1.0 ON CONFLICT DO NOTHING""", (merchant_id, tags),
    )


def _sync_restaurant(conn: Connection, fact: dict) -> str:
    values = {**fact, "cuisine": Json(fact["cuisine"]), "raw_data": Json(fact["raw_data"])}
    # Column names come only from FACT_FIELDS, never from CSV headers.
    columns = ", ".join(FACT_FIELDS)
    placeholders = ", ".join(f"%({k})s" for k in FACT_FIELDS)
    with conn:
        inserted = conn.execute(
            f"""INSERT INTO michelin_restaurants (restaurant_id, {columns}) VALUES (%(restaurant_id)s, {placeholders})
                ON CONFLICT (restaurant_id) DO NOTHING""", values,
        ).rowcount
        if not inserted:
            # The heartbeat locks this fact until its merchant and tags have also been reconciled.
            previous = conn.execute(
                "UPDATE michelin_restaurants SET last_seen_at=NOW() WHERE restaurant_id=%s RETURNING source_hash",
                (fact["restaurant_id"],),
            ).fetchone()
            if previous[0] == fact["source_hash"]:
                return "skipped"
            conn.execute(
                f"""UPDATE michelin_restaurants SET ({columns})=({placeholders}), updated_at=NOW()
                    WHERE restaurant_id=%(restaurant_id)s""", values,
            )
        _publish_merchant(conn, fact)
    return "synced" if inserted else "updated"


def sync_michelin(conn: Connection, source: str | Path | None = None, cities: Sequence[str] = tuple(CITY_CODES),
                  dry_run: bool = False) -> dict[str, int]:
    """Count each CSV row once: new (synced), changed (updated), or unchanged/filtered (skipped)."""
    stats = {"total_read": 0, "synced": 0, "updated": 0, "skipped": 0}
    with _open_csv(source or DEFAULT_SOURCE_URL) as stream:
        reader = csv.DictReader(stream, strict=True)
        if not {"Name", "Location"}.issubset(reader.fieldnames or ()):
            raise ValueError("Michelin CSV requires Name and Location columns")
        if dry_run:
            hashes = {}
            if conn.execute("SELECT to_regclass('michelin_restaurants')").fetchone()[0]:
                hashes = dict(conn.execute(
                    "SELECT restaurant_id, source_hash FROM michelin_restaurants WHERE city=ANY(%s)", (list(cities),)
                ))
        else:
            seed_taxonomy(conn)
        for row in reader:
            stats["total_read"] += 1
            if None in row or None in row.values():
                raise ValueError(f"Michelin CSV column count mismatch at line {reader.line_num}")
            fact = normalize_michelin_row(row)
            if not fact or fact["city"] not in cities:
                outcome = "skipped"
            elif dry_run:
                previous = hashes.get(fact["restaurant_id"])
                outcome = "synced" if previous is None else "updated"
                if previous == fact["source_hash"]:
                    outcome = "skipped"
                hashes[fact["restaurant_id"]] = fact["source_hash"]
            else:
                outcome = _sync_restaurant(conn, fact)
            stats[outcome] += 1
    return stats


def list_michelin(conn: Connection, city: str | None = None, award: str | None = None,
                  limit: int = 50) -> list[dict]:
    if limit < 0:
        raise ValueError("limit must be non-negative")
    rows = conn.execute(
        """SELECT restaurant_id, name, city, country, address, cuisine, price, award, url FROM michelin_restaurants
           WHERE (%s IS NULL OR city=%s) AND (%s IS NULL OR award=%s) ORDER BY city, name, restaurant_id LIMIT %s""",
        (city, city, award, award, limit),
    )
    return [dict(row) for row in rows]


def stats_michelin(conn: Connection) -> dict[str, Any]:
    counts = conn.execute(
        "SELECT city, award, COUNT(*) FROM michelin_restaurants GROUP BY city, award ORDER BY city, award"
    )
    stats = {"total": 0, "by_city": {}, "by_award": {}}
    for city, award, count in counts:
        stats["total"] += count
        for group, key in (("by_city", city), ("by_award", award)):
            stats[group][key] = stats[group].get(key, 0) + count
    return stats


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    sync = commands.add_parser("sync")
    sync.add_argument("--source", help="CSV file or HTTP(S) URL (default: curated mirror)")
    city_names = ",".join(CITY_CODES)
    sync.add_argument("--cities", default=city_names, help=f"Comma-separated: {city_names}")
    sync.add_argument("--dry-run", action="store_true")
    listing = commands.add_parser("list")
    listing.add_argument("--city")
    listing.add_argument("--award")
    listing.add_argument("--limit", type=int, default=50)
    commands.add_parser("stats")
    args = parser.parse_args(argv)
    if args.command == "sync":
        cities = [c.strip() for c in args.cities.split(",")]
        if not set(cities) <= CITY_CODES.keys():
            parser.error(f"--cities must be a comma-separated subset of {city_names}")
    readonly = args.command != "sync" or args.dry_run
    with closing(connect(readonly=readonly, initialize=not readonly)) as conn:
        if args.command == "sync":
            result = sync_michelin(conn, args.source, cities, args.dry_run)
        elif args.command == "list":
            result = list_michelin(conn, args.city, args.award, args.limit)
        else:
            result = stats_michelin(conn)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
