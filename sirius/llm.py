"""LLM-слой Сириуса: DeepSeek API (и совместимые OpenAI Chat Completions API).

Поддерживает быстрый и глубокий профили, потоковую выдачу SSE (`run_stream`),
учёт токенов, попаданий в кэш и расчётной стоимости в USD.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
import http.client
import json
import logging
import time
import urllib.error
import urllib.request
from typing import Awaitable, Callable, Iterator

log = logging.getLogger("sirius.llm")


class EngineError(RuntimeError):
    pass


class EngineTimeoutError(EngineError):
    pass


class BudgetPaused(EngineError):
    """Фоновый вызов остановлен: достигнут дневной потолок расхода."""


class StreamBroken(EngineError):
    def __init__(self, message: str, partial: str = ""):
        super().__init__(message)
        self.partial = partial


_PURPOSE: ContextVar[str | None] = ContextVar("llm_purpose", default=None)
_BACKGROUND: ContextVar[bool] = ContextVar("llm_background", default=False)


@contextmanager
def purpose(name: str, *, background: bool = False) -> Iterator[None]:
    tok_p = _PURPOSE.set(name)
    tok_b = _BACKGROUND.set(background or _BACKGROUND.get())
    try:
        yield
    finally:
        _PURPOSE.reset(tok_p)
        _BACKGROUND.reset(tok_b)


def current_purpose() -> str:
    return _PURPOSE.get() or "other"


def is_background() -> bool:
    return bool(_BACKGROUND.get())


# Тарифы DeepSeek (USD за 1M токенов: cache_hit, cache_miss_input, output)
PRICES_PER_1M: dict[str, tuple[float, float, float]] = {
    "deepseek-chat": (0.07, 0.27, 1.10),
    "deepseek-reasoner": (0.14, 0.55, 2.19),
}


def estimate_usd(model: str, prompt_tokens: int, completion_tokens: int,
                 cached_tokens: int = 0) -> float:
    rates = PRICES_PER_1M.get(model) or PRICES_PER_1M["deepseek-chat"]
    hit_rate, miss_rate, out_rate = rates
    miss = max(0, prompt_tokens - cached_tokens)
    return (cached_tokens * hit_rate + miss * miss_rate + completion_tokens * out_rate) / 1_000_000.0


class LLM:
    def __init__(
        self,
        api_key: str | None,
        *,
        base_url: str = "https://api.deepseek.com",
        fast_model: str = "deepseek-chat",
        deep_model: str = "deepseek-reasoner",
        store=None,
        bg_daily_usd_cap: float = 2.0,
    ):
        self.api_key = (api_key or "").strip() or None
        self.base_url = base_url.rstrip("/")
        self.fast_model = fast_model
        self.deep_model = deep_model
        self.store = store
        self.bg_daily_usd_cap = bg_daily_usd_cap

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    def _pick_model(self, task_class: str, think: bool | None = None) -> tuple[str, int]:
        if task_class == "chitchat":
            return self.fast_model, 4000
        if task_class in ("prep", "intent", "greeting"):
            return self.fast_model, 1500
        if task_class == "project_sync":
            return (self.deep_model if think is not False else self.fast_model), 16384
        if task_class == "qa_fast" and not think:
            return self.fast_model, 4096
        if task_class in ("qa_deep", "protocol", "wiki"):
            return (self.deep_model if think is not False else self.fast_model), 8192
        return self.fast_model, 4096

    def _check_gate(self) -> None:
        if not self.available:
            raise EngineError("Ключ модели (DEEPSEEK_API_KEY) ещё не настроен.")
        if is_background() and self.store is not None and self.bg_daily_usd_cap > 0:
            spent = self.store.today_bg_spend_usd()
            if spent >= self.bg_daily_usd_cap:
                raise BudgetPaused(
                    f"Фоновый расход за сутки ({spent:.2f} USD) достиг потолка {self.bg_daily_usd_cap:.2f} USD"
                )

    def _log_usage(self, model: str, usage: dict | None, ms: int, ok: bool = True) -> None:
        if self.store is None:
            return
        u = usage or {}
        prompt_tok = int(u.get("prompt_tokens") or 0)
        comp_tok = int(u.get("completion_tokens") or 0)
        cached_tok = int(u.get("prompt_cache_hit_tokens") or 0)
        if not cached_tok and isinstance(u.get("prompt_tokens_details"), dict):
            cached_tok = int(u["prompt_tokens_details"].get("cached_tokens") or 0)
        usd = estimate_usd(model, prompt_tok, comp_tok, cached_tok)
        try:
            self.store.log_llm_call(
                purpose=current_purpose(),
                background=is_background(),
                model=model,
                prompt_tokens=prompt_tok,
                completion_tokens=comp_tok,
                cached_tokens=cached_tok,
                usd=usd,
                ms=ms,
                ok=ok,
            )
        except Exception as e:
            log.debug("Не удалось записать расход LLM: %s", e)

    def _endpoint(self) -> str:
        if self.base_url.endswith("/chat/completions"):
            return self.base_url
        if self.base_url.endswith("/v1"):
            return self.base_url + "/chat/completions"
        return self.base_url + "/chat/completions"

    def _sync_call(self, prompt: str, model: str, max_tokens: int, timeout: int) -> tuple[str, dict]:
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens,
            "stream": False,
        }
        if "reasoner" not in model:
            payload["temperature"] = 0.3
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            self._endpoint(),
            data=data,
            method="POST",
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                "Connection": "close",
            },
        )
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    raw_bytes = r.read()
                body = json.loads(raw_bytes.decode("utf-8"))
                msg = body["choices"][0]["message"]
                text = (msg.get("content") or "").strip()
                if not text:
                    raise EngineError("Модель вернула пустой ответ (finish_reason=length)")
                return text, (body.get("usage") or {})
            except http.client.IncompleteRead as e:
                # DeepSeek иногда закрывает chunked-поток без завершающего 0-чанка,
                # хотя полный валидный JSON уже в e.partial — пробуем разобрать сразу.
                partial = getattr(e, "partial", b"") or b""
                if partial:
                    try:
                        body = json.loads(partial.decode("utf-8"))
                        msg = body["choices"][0]["message"]
                        text = (msg.get("content") or "").strip()
                        if text:
                            return text, (body.get("usage") or {})
                    except Exception:
                        pass
                last_err = e
                log.warning("LLM оборвал связь (IncompleteRead, %d байт, попытка %d/3) — повторяю", len(partial), attempt + 1)
                if attempt < 2:
                    time.sleep(1.0 + attempt)
                    continue
                raise EngineError(f"Сбой обращения к модели: {e}") from None
            except urllib.error.HTTPError as e:
                raw = e.read()[:300].decode("utf-8", "replace")
                if e.code in (429, 500, 502, 503, 504) and attempt < 2:
                    time.sleep(1.5 + attempt)
                    continue
                raise EngineError(f"LLM HTTP {e.code}: {raw}") from None
            except TimeoutError as e:
                last_err = e
                if timeout < 30 and attempt == 0:
                    continue
                raise EngineTimeoutError(f"Тайм-аут модели ({timeout} с)") from None
            except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError, KeyError, IndexError) as e:
                last_err = e
                log.warning("LLM сбой (%s, попытка %d/3) — повторяю", type(e).__name__, attempt + 1)
                if attempt < 2:
                    time.sleep(1.0 + attempt)
                    continue
                raise EngineError(f"Сбой обращения к модели: {e}") from None
        raise EngineError(f"Сбой обращения к модели: {last_err}")

    async def run(self, prompt: str, *, task_class: str = "qa_fast",
                  timeout: int = 120, think: bool | None = None) -> str:
        self._check_gate()
        model, max_tokens = self._pick_model(task_class, think)
        t0 = time.monotonic()
        try:
            text, usage = await asyncio.to_thread(self._sync_call, prompt, model, max_tokens, timeout)
            self._log_usage(model, usage, int((time.monotonic() - t0) * 1000), True)
            return text
        except Exception:
            self._log_usage(model, None, int((time.monotonic() - t0) * 1000), False)
            raise

    async def run_stream(
        self,
        prompt: str,
        *,
        task_class: str = "qa_fast",
        timeout: int = 180,
        think: bool | None = None,
        on_text: Callable[[str], Awaitable[None]] | None = None,
    ) -> str:
        self._check_gate()
        model, max_tokens = self._pick_model(task_class, think)
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[tuple[str, object]] = asyncio.Queue()

        def worker() -> None:
            payload = {
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": max_tokens,
                "stream": True,
                "stream_options": {"include_usage": True},
            }
            if "reasoner" not in model:
                payload["temperature"] = 0.3
            req = urllib.request.Request(
                self._endpoint(),
                data=json.dumps(payload).encode("utf-8"),
                method="POST",
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                    "Connection": "close",
                },
            )
            acc: list[str] = []
            usage: dict = {}
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    for raw_line in r:
                        line = raw_line.decode("utf-8", "replace").strip()
                        if not line or not line.startswith("data:"):
                            continue
                        chunk_str = line[5:].strip()
                        if chunk_str == "[DONE]":
                            break
                        try:
                            pkt = json.loads(chunk_str)
                        except ValueError:
                            continue
                        if pkt.get("usage"):
                            usage = pkt["usage"]
                        choices = pkt.get("choices") or []
                        if choices:
                            delta = choices[0].get("delta") or {}
                            piece = delta.get("content") or ""
                            if piece:
                                acc.append(piece)
                                loop.call_soon_threadsafe(queue.put_nowait, ("text", "".join(acc)))
                loop.call_soon_threadsafe(queue.put_nowait, ("done", ("".join(acc).strip(), usage)))
            except Exception as e:
                partial = "".join(acc)
                # Всегда отдаём StreamBroken, чтобы _generate_with_stream переключил вызов на защищённый run() с ретраями
                err = StreamBroken(str(e), partial=partial)
                loop.call_soon_threadsafe(queue.put_nowait, ("err", err))

        t0 = time.monotonic()
        fut = loop.run_in_executor(None, worker)
        try:
            while True:
                kind, val = await queue.get()
                if kind == "text":
                    if on_text is not None:
                        await on_text(str(val))
                elif kind == "done":
                    final_text, usage = val  # type: ignore[misc]
                    self._log_usage(model, usage, int((time.monotonic() - t0) * 1000), True)
                    await fut
                    return final_text
                elif kind == "err":
                    self._log_usage(model, None, int((time.monotonic() - t0) * 1000), False)
                    await fut
                    raise val  # type: ignore[misc]
        finally:
            if not fut.done():
                fut.cancel()
