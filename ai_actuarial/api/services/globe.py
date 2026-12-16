"""Read geographic coverage for visible files, grouped by original publisher."""

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from ai_actuarial.source_portals import SOURCE_PORTAL_URLS
from ai_actuarial.source_registry import source_sql
from ai_actuarial.storage import Storage

PAGE_SIZE = 15
# Canonical source keys from the source registry. Unconfirmed locations stay off the map.
PUBLISHER_LOCATION = {
    "aaa": "US",
    "actuarial_society_kenya": "KE",
    "actuaries_institute_australia": "AU",
    "aae": "GLOBAL",
    "aict": "TW",
    "ashk": "HK",
    "assa": "ZA",
    "brazil_actuaries": "BR",
    "caa": "CN",
    "cas": "US",
    "cia": "CA",
    "conac": "MX",
    "conference_consulting_actuaries": "US",
    "dav": "DE",
    "eaa": "GLOBAL",
    "france_actuaries": "FR",
    "iaa": "GLOBAL",
    "iaba": "GLOBAL",
    "iai": "IN",
    "iaj": "JP",
    "ifoa": "GB",
    "italy_actuaries": "IT",
    "korea_actuaries": "KR",
    "soa": "US",
    "spain_actuaries": "ES",
    "swiss_actuaries": "CH",
}

# Preserve the calendar date for date-only imports. Offset-free timestamps are UTC.
_INTAKE_DATE = """
CASE WHEN f.first_seen ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}'
          AND ai_julianday(f.first_seen) IS NOT NULL THEN
    CASE WHEN length(f.first_seen) = 10 THEN f.first_seen::date
         WHEN substring(f.first_seen from 11) ~* '(z|[+-][0-9]{2}(:?[0-9]{2})?)$'
         THEN (f.first_seen::timestamptz AT TIME ZONE 'America/New_York')::date
         ELSE (f.first_seen::timestamp AT TIME ZONE 'UTC' AT TIME ZONE 'America/New_York')::date
    END
END
"""


def read_globe(
    *,
    db_path: str,
    year: int | None,
    location: str,
    category: str,
    query: str,
    offset: int,
    period: str | None = None,
) -> dict[str, object]:
    portal_urls = tuple(sorted(SOURCE_PORTAL_URLS))
    excluded = ", ".join("?" for _ in portal_urls)
    visible = (
        f"f.deleted_at IS NULL AND COALESCE(f.local_path, '') <> '' AND f.url NOT IN ({excluded})"
    )
    storage = Storage(db_path)
    try:
        rows = storage._conn.execute(
            f"SELECT DISTINCT EXTRACT(YEAR FROM ({_INTAKE_DATE}))::int AS year "
            f"FROM files f WHERE {visible} ORDER BY year DESC NULLS LAST",
            portal_urls,
        ).fetchall()
        years = [row[0] for row in rows if row[0] is not None]
        today = datetime.now(ZoneInfo("America/New_York")).date()
        if period:
            selected = None
            end = today
            start = today
            if period == "last-7-days":
                start -= timedelta(days=6)
            elif period == "last-month":
                previous_end = today.replace(day=1) - timedelta(days=1)
                start = previous_end.replace(day=min(today.day, previous_end.day))
        else:
            selected = year or next(iter(years), today.year)
            start, end = date(selected, 1, 1), date(selected, 12, 31)

        in_scope = "TRUE"
        scope_keys: tuple[str, ...] = ()
        if location:
            unknown = location == "UNKNOWN"
            scope_keys = tuple(
                key for key, code in PUBLISHER_LOCATION.items() if unknown or code == location
            )
            slots = ", ".join("?" for _ in scope_keys)
            if unknown:
                in_scope = f"publisher NOT IN ({slots})"
            else:
                in_scope = f"publisher IN ({slots})" if slots else "FALSE"

        sources, total, files = storage._conn.execute(
            f"""
            WITH matching AS (
                SELECT f.id, ({_INTAKE_DATE}) AS intake_date, {source_sql()} AS publisher
                FROM files f LEFT JOIN catalog_items c ON c.file_url = f.url
                WHERE {visible} AND ({_INTAKE_DATE}) BETWEEN ? AND ?
                AND (? = '' OR strpos(lower(concat_ws(' ', f.title, c.title, f.original_filename,
                    ai_json_extract(c.bilingual_metadata_json, '$.zh.title'),
                    ai_json_extract(c.bilingual_metadata_json, '$.en.title'))), lower(?)) > 0)
                AND (? = '' OR EXISTS (
                    SELECT 1 FROM unnest(string_to_array(c.category, ';')) AS label
                    WHERE trim(label) = ?
                ))
            ), source_counts AS (
                SELECT publisher, COUNT(*) AS count FROM matching GROUP BY publisher
            ), scoped AS (
                SELECT * FROM matching WHERE {in_scope}
            ), page AS (
                SELECT * FROM scoped ORDER BY intake_date DESC, id DESC LIMIT ? OFFSET ?
            )
            SELECT (
                SELECT json_agg(json_build_object('key', sc.publisher, 'count', sc.count,
                    'name_en', s.name_en, 'name_zh', s.name_zh))
                FROM source_counts sc LEFT JOIN canonical_sources s ON s.source_key = sc.publisher
            ), (SELECT COUNT(*) FROM scoped), (
                SELECT json_agg(json_build_object('url', f.url, 'title', COALESCE(NULLIF(f.title, ''),
                    NULLIF(c.title, ''), NULLIF(f.original_filename, ''), f.url),
                    'title_zh', ai_json_extract(c.bilingual_metadata_json, '$.zh.title'),
                    'title_en', ai_json_extract(c.bilingual_metadata_json, '$.en.title'),
                    'intake_date', page.intake_date, 'source', page.publisher, 'category', c.category)
                    ORDER BY page.intake_date DESC, page.id DESC)
                FROM page JOIN files f ON f.id = page.id LEFT JOIN catalog_items c ON c.file_url = f.url
            )
            """,
            (
                *portal_urls,
                start,
                end,
                query,
                query,
                category,
                category,
                *scope_keys,
                PAGE_SIZE,
                offset,
            ),
        ).fetchone()
        for source in sources or []:
            source["location"] = PUBLISHER_LOCATION.get(source["key"], "UNKNOWN")
        return {
            "years": years,
            "year": selected,
            "current_year": today.year,
            "sources": sources or [],
            "total": total,
            "files": files or [],
        }
    finally:
        storage.close()
