"""Sales LLM facade: Codex CLI through the ChatGPT subscription only.

Availability means configured, not a successful connectivity check: a broken CLI
must defer a reply rather than silently enable heuristics. Errors stay task-local.
"""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass

import codex_cli
from config import CONFIG


@dataclass(frozen=True)
class StepError:
    code: str
    message: str
    outage: bool = True


_error: ContextVar[StepError | None] = ContextVar("sales_llm_error", default=None)
_UNUSABLE = {"invalid_json", "refusal", "incomplete", "empty"}


def last_call_error() -> StepError | None:
    return _error.get()


def restore_error(error: StepError | None) -> None:
    """Explicit worker → owning async task transfer; never consult shared state."""
    _error.set(error)


def thread_call_failed() -> bool:
    return _error.get() is not None


def failure_is_outage() -> bool:
    err = _error.get()
    return bool(err and err.outage)


def describe_last_error() -> str:
    err = _error.get()
    return err.message if err else "ИИ не ответил"


def reset_thread_state() -> None:
    _error.set(None)
    codex_cli.reset_thread_state()


def available() -> bool:
    # A selected but broken/unsupported backend must defer replies, never enable heuristics.
    return True


def _codex_ready(schema=None) -> bool:
    reset_thread_state()
    if CONFIG.llm_backend != "codex_cli":
        _error.set(StepError("config", "Неизвестный LLM_BACKEND; ИИ не вызван"))
        return False
    if schema is False:
        _error.set(StepError("schema", "Для JSON-вызова Codex нужна явная схема"))
        return False
    return True


def _codex_result(result):
    err = codex_cli.last_call_error()
    _error.set(StepError(err.code, codex_cli.describe_last_error(), err.code not in _UNUSABLE) if err else None)
    return result


def call_json(system_prompt: str, user_message: str, max_tokens: int = 1024,
              model: str | None = None, *, schema: dict | None = None) -> dict | None:
    if not _codex_ready(schema if schema is not None else False):
        return None
    # Call-site compatibility: token limits/model aliases cannot override subscription settings.
    return _codex_result(codex_cli.call_json(system_prompt, user_message, schema,
                                            model=CONFIG.codex_model, priority="live"))


def call_text(system_prompt: str, user_message: str, max_tokens: int = 1024,
              model: str | None = None) -> str | None:
    if not _codex_ready():
        return None
    return _codex_result(codex_cli.call_text(system_prompt, user_message,
                                            model=CONFIG.codex_model, priority="live"))


async def acall_json(system_prompt: str, user_message: str, max_tokens: int = 1024,
                     model: str | None = None, *, schema: dict | None = None) -> dict | None:
    if not _codex_ready(schema if schema is not None else False):
        return None
    return _codex_result(await codex_cli.acall_json(system_prompt, user_message, schema,
                                                   model=CONFIG.codex_model, priority="live"))


async def acall_text(system_prompt: str, user_message: str, max_tokens: int = 1024,
                     model: str | None = None) -> str | None:
    if not _codex_ready():
        return None
    return _codex_result(await codex_cli.acall_text(system_prompt, user_message,
                                                   model=CONFIG.codex_model, priority="live"))
