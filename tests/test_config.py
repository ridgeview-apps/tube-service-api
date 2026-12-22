from app.config import Settings


def test_snapshot_worker_polls_every_minute_by_default(monkeypatch) -> None:
    monkeypatch.delenv("POLL_INTERVAL_SECONDS", raising=False)

    assert Settings(_env_file=None).poll_interval_seconds == 60


def test_todays_history_is_cached_for_fifteen_seconds_by_default(monkeypatch) -> None:
    monkeypatch.delenv("HISTORY_CACHE_TODAY_TTL_SECONDS", raising=False)

    assert Settings(_env_file=None).history_cache_today_ttl_seconds == 15
