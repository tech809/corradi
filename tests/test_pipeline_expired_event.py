"""Una actividad ya terminada no debe publicarse tras reinterpretar fechas sin año."""
import asyncio
from datetime import date

from app import pipeline
from app.db import repository as repo


def test_preview_rejects_finished_event_before_deduplication(monkeypatch):
    logged = []

    async def zero(*_args, **_kwargs):
        return 0

    async def no_op(*_args, **_kwargs):
        return None

    async def log(*args, **kwargs):
        logged.append((args, kwargs))

    monkeypatch.setattr(pipeline, "today", lambda: date(2026, 11, 16))
    monkeypatch.setattr(repo, "count_created_since", zero)
    monkeypatch.setattr(repo, "log_submission", log)
    monkeypatch.setattr(pipeline.extractor, "flush_usage", no_op)
    monkeypatch.setattr(pipeline.extractor, "extract", lambda *_args: {
        "is_opportunity": True, "title": "Inner Voices", "type": "YOUTH_EXCHANGE",
        "start_date": date(2026, 10, 24), "end_date": date(2026, 11, 1),
        "event_in_past": True,
    })
    result = asyncio.run(pipeline.preview("Inner Voices", 99999))
    assert result["status"] == "expired"
    assert result["deadline"] == date(2026, 11, 1)
    assert logged[0][0][1] == "expired"
