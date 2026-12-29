import asyncio
from types import SimpleNamespace

import pytest

from app import instagram_token as it
from app.publisher import instagram


@pytest.fixture(autouse=True)
def setup(monkeypatch):
    monkeypatch.setattr(it, "_cache", None)
    monkeypatch.setattr(it, "cfg", SimpleNamespace(instagram_token="env", instagram_alert_telegram_id=7))


def _async(value=None, calls=None, error=None):
    async def fn(*args, **kwargs):
        if calls is not None:
            calls.append((args, kwargs))
        if error:
            raise error
        return value
    return fn


def test_renewed_token_wins_and_env_is_fallback(monkeypatch):
    monkeypatch.setattr(it.repo, "get_instagram_token", _async("renovado"))
    assert asyncio.run(it.current_token()) == "renovado"
    monkeypatch.setattr(it, "_cache", None)
    monkeypatch.setattr(it.repo, "get_instagram_token", _async(None))
    assert asyncio.run(it.current_token()) == "env"
    monkeypatch.setattr(it, "_cache", None)
    monkeypatch.setattr(it.repo, "get_instagram_token", _async(error=RuntimeError("sin BD")))
    assert asyncio.run(it.current_token()) == "env"


def test_refresh_saves_and_uses_new_token(monkeypatch):
    saved = []
    monkeypatch.setattr(it.repo, "claim_instagram_token_refresh", _async(True))
    monkeypatch.setattr(it.repo, "save_instagram_token", _async(calls=saved))
    monkeypatch.setattr(instagram, "_get", _async({"access_token": "nuevo", "expires_in": 5183944}))
    assert asyncio.run(it.refresh_if_due()) is True
    assert saved == [((it.env_fingerprint(), "nuevo", 5183944), {})]
    assert asyncio.run(it.current_token()) == "nuevo"


def test_not_due_does_not_call_meta(monkeypatch):
    calls = []
    monkeypatch.setattr(it.repo, "claim_instagram_token_refresh", _async(False))
    monkeypatch.setattr(instagram, "_get", _async(calls=calls))
    assert asyncio.run(it.refresh_if_due()) is False
    assert calls == []


def test_failed_refresh_alerts_without_leaking_or_raising(monkeypatch, caplog):
    sent = []
    monkeypatch.setattr(it.repo, "claim_instagram_token_refresh", _async(True))
    monkeypatch.setattr(instagram, "_get", _async(error=RuntimeError("secreto-env")))
    monkeypatch.setattr(it.alerts, "alert", _async(calls=sent))
    assert asyncio.run(it.refresh_if_due()) is False
    assert sent[0][1]["recipient_ids"] == [7]
    assert "secreto-env" not in caplog.text and "secreto-env" not in str(sent)
