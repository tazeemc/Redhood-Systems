"""A run's own narratives must fall inside the post-run scoring window at any time of day.

Narratives are stamped with local time (Narrative.date), but the post-run scoring step took the UTC
date as its cutoff. In the evening west of Greenwich the UTC date is already tomorrow, so the run's
own narratives sat before the cutoff: they were never graded or ticker-extracted, and no later run
picked them up (each later run's cutoff is later still).
"""

import sqlite3
from datetime import datetime, timezone

import redhood_aggregator as agg_mod
import redhood_timeline as tl
import score_narratives as sn
from models import init_schema
from redhood_aggregator import RedHoodAggregator


class _EveningClock(datetime):
    """Monday 20:30 at UTC-5, which is already Tuesday 01:30 in UTC."""

    @classmethod
    def now(cls, tz=None):
        if tz is None:
            return cls(2026, 12, 28, 20, 30)
        return cls(2026, 12, 29, 1, 30, tzinfo=timezone.utc).astimezone(tz)


def test_evening_run_scores_its_own_narratives(tmp_path, monkeypatch):
    db = str(tmp_path / 'p.db')
    init_schema(db)
    conn = sqlite3.connect(db)
    run_id = conn.execute(
        "INSERT INTO runs (run_at, hours_back, feeds_collected, narratives_extracted) VALUES (?, 9, 1, 1)",
        ('2026-12-29T01:30:00',)).lastrowid
    conn.execute(
        "INSERT INTO narratives (id, run_id, title, entropy_risk, hypothesis, rationale, catalysts, created_at) "
        "VALUES ('n1', ?, 'Oil Risk Premium', 6, 'Long XLE basket', 'r', '[]', ?)",
        (run_id, '2026-12-28T20:30:00'))          # stamped with the local time, as Narrative.date is
    conn.commit()
    conn.close()

    monkeypatch.setattr(agg_mod, 'DB_PATH', db)
    monkeypatch.setattr(sn, 'DB_PATH', db)
    monkeypatch.setattr(tl, 'DOCS_DIR', str(tmp_path / 'docs'))
    monkeypatch.setenv('REDHOOD_NO_PRICE_REFRESH', '1')
    monkeypatch.setattr(agg_mod, 'datetime', _EveningClock)

    RedHoodAggregator.__new__(RedHoodAggregator)._post_run(run_id, [])

    conn = sqlite3.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM narrative_grades").fetchone()[0] == 1
