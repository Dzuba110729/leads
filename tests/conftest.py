import pytest


@pytest.fixture(autouse=True)
def _no_real_megabitra(monkeypatch):
    """Тесты не должны слать лидов в Megabitra: настройки из .env включают отправку,
    а тестовые лиды попадут в кабинет как настоящие (так уже случилось 2026-09-28)."""
    from config import CONFIG

    for key in ("megabitra_api_key", "megabitra_offer", "megabitra_flow", "megabitra_lead_ip"):
        monkeypatch.setattr(CONFIG, key, "")

    async def _blocked(*a, **kw):
        raise AssertionError("тест попытался отправить лида в Megabitra")

    import megabitra
    monkeypatch.setattr(megabitra, "push_lead", _blocked)
    monkeypatch.setattr(megabitra, "lead_ip", _blocked)


@pytest.fixture(autouse=True)
def _no_real_codex(monkeypatch):
    """Every ordinary test fails closed at the single subprocess boundary.

    Adapter tests may replace this seam with a local Python fake, never Codex.
    """
    import codex_cli

    def blocked(*args, **kwargs):
        raise AssertionError("Real Codex CLI is forbidden in ordinary tests")

    monkeypatch.setattr(codex_cli, "_spawn", blocked)
    codex_cli.reset_thread_state()
    import llm
    llm.reset_thread_state()
