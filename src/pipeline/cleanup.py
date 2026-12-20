"""Automated data cleanup pipeline for TrendByte."""

from __future__ import annotations

import logging
from typing import Any

import psycopg
from psycopg.rows import dict_row

from src.categorization.display_names import to_display_name

logger = logging.getLogger(__name__)


class DataCleaner:
    """Connects to the DB and performs data normalization and deduplication."""

    def __init__(self, database_url: str) -> None:
        self._db_url = database_url

    def run(self) -> dict[str, int]:
        conn = psycopg.connect(self._db_url, row_factory=dict_row)
        summary: dict[str, int] = {}

        summary["mentions_normalized"] = self._normalize_mention_names(conn)
        summary["mentions_merged"] = self._merge_duplicate_mentions(conn)
        summary["predictions_normalized"] = self._normalize_prediction_names(conn)
        summary["trends_sources_cleaned"] = self._clean_trends_sources(conn)
        summary["invalid_predictions_removed"] = self._remove_invalid_tech_predictions(conn)

        conn.close()
        logger.info("Cleanup complete: %s", summary)
        return summary

    def _normalize_mention_names(self, conn: psycopg.Connection[Any]) -> int:
        rows = conn.execute("SELECT DISTINCT name FROM mentions").fetchall()
        count = 0
        for row in rows:
            name = row["name"]
            display = to_display_name(name)
            if display != name:
                conn.execute("UPDATE mentions SET name = %s WHERE name = %s", (display, name))
                count += 1
        conn.commit()
        logger.info("Normalized %d mention names", count)
        return count

    def _merge_duplicate_mentions(self, conn: psycopg.Connection[Any]) -> int:
        """Remove same-day repeats of (source, url, name), keeping the earliest row.

        Rows on different days are history and are never touched. A post that
        mentions several techs keeps one row per tech.
        """
        result = conn.execute(
            "DELETE FROM mentions WHERE id IN ("
            "  SELECT id FROM ("
            "    SELECT id, ROW_NUMBER() OVER ("
            "      PARTITION BY source, url, LOWER(name), (collected_at AT TIME ZONE 'UTC')::date "
            "      ORDER BY collected_at, id"
            "    ) AS rn FROM mentions"
            "  ) t WHERE rn > 1"
            ")"
        )
        count = result.rowcount or 0
        conn.commit()
        logger.info("Merged %d same-day duplicate mentions", count)
        return count

    def _normalize_prediction_names(self, conn: psycopg.Connection[Any]) -> int:
        rows = conn.execute("SELECT DISTINCT name FROM predictions").fetchall()
        count = 0
        for row in rows:
            name = row["name"]
            display = to_display_name(name)
            if display != name:
                conn.execute("UPDATE predictions SET name = %s WHERE name = %s", (display, name))
                count += 1
        conn.commit()
        logger.info("Normalized %d prediction names", count)
        return count

    def _clean_trends_sources(self, conn: psycopg.Connection[Any]) -> int:
        valid = conn.execute("SELECT DISTINCT source FROM mentions").fetchall()
        valid_sources = {r["source"] for r in valid}

        rows = conn.execute("SELECT ctid, sources FROM trends WHERE sources IS NOT NULL").fetchall()
        count = 0
        for row in rows:
            sources = row["sources"]
            cleaned = [s for s in sources if s in valid_sources]
            if cleaned != sources:
                conn.execute(
                    "UPDATE trends SET sources = %s WHERE ctid = %s",
                    (cleaned, row["ctid"]),
                )
                count += 1
        conn.commit()
        logger.info("Cleaned sources in %d trends", count)
        return count

    def _remove_invalid_tech_predictions(self, conn: psycopg.Connection[Any]) -> int:
        from src.categorization.stopwords import is_valid_tech_name

        rows = conn.execute("SELECT id, name FROM predictions").fetchall()
        to_delete = [r["id"] for r in rows if not is_valid_tech_name(r["name"])]
        if to_delete:
            conn.execute("DELETE FROM predictions WHERE id = ANY(%s)", (to_delete,))
            conn.commit()
        logger.info("Removed %d invalid tech predictions", len(to_delete))
        return len(to_delete)


if __name__ == "__main__":
    from dotenv import load_dotenv

    from src.infra.config import Config

    load_dotenv()
    config = Config.from_env()
    cleaner = DataCleaner(config.database_url)
    result = cleaner.run()
    print(result)
