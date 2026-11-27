"""Распознавание голосовых сообщений через Deepgram (модель nova-3)."""
from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.request

API = "https://api.deepgram.com/v1/listen"
MODEL = "nova-3"


class SpeechError(RuntimeError):
    """Не удалось распознать голосовое сообщение."""


def transcribe(audio: bytes, key: str, mime: str = "audio/ogg",
               language: str = "ru") -> tuple[str, float]:
    url = f"{API}?model={MODEL}&language={language}&smart_format=true&punctuate=true"
    req = urllib.request.Request(
        url,
        data=audio,
        method="POST",
        headers={
            "Authorization": f"Token {key}",
            "Content-Type": mime,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            data = json.load(r)
    except ValueError as e:
        raise SpeechError("Deepgram вернул ответ не в формате JSON") from e
    except urllib.error.HTTPError as e:
        body = e.read()[:300].decode("utf-8", "replace")
        if e.code in (401, 403):
            raise SpeechError(f"Deepgram отклонил ключ (HTTP {e.code})")
        if e.code == 402:
            raise SpeechError("На счету Deepgram закончился баланс (HTTP 402)")
        raise SpeechError(f"Deepgram HTTP {e.code}: {body}")
    except (OSError, http.client.HTTPException) as e:
        raise SpeechError(f"Сеть Deepgram недоступна: {e}")

    try:
        alt = data["results"]["channels"][0]["alternatives"][0]
        text = (alt.get("transcript") or "").strip()
        confidence = float(alt.get("confidence") or 0.0)
    except (KeyError, IndexError, TypeError, AttributeError, ValueError) as e:
        raise SpeechError("Deepgram вернул неожиданную структуру ответа") from e
    if not text:
        raise SpeechError("В записи тишина — текст пуст")
    return text, confidence
