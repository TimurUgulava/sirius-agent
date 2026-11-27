"""Fireflies и разбор созвонов с защитой приватности («не для протокола»)."""
from __future__ import annotations

import json
import logging
from math import ceil
import re
from threading import Lock
from time import monotonic
from typing import Callable
import urllib.error
import urllib.request

from . import prompts

log = logging.getLogger("sirius.fireflies")

API = "https://api.fireflies.ai/graphql"
GAP = "— часть разговора не публикуется по просьбе участников —"


class FirefliesError(RuntimeError):
    def __init__(self, message: str, *, retry_after: int | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class Fireflies:
    def __init__(self, key: str, on_request: Callable[[], None] | None = None):
        self.key = key
        self.on_request = on_request
        self._rate_lock = Lock()
        self._retry_at = 0.0

    def _gql(self, query: str, variables: dict | None = None) -> dict:
        with self._rate_lock:
            delay = ceil(self._retry_at - monotonic())
        if delay > 0:
            raise FirefliesError("Fireflies: действует ограничение частоты", retry_after=delay)
        if self.on_request:
            self.on_request()
        body = json.dumps({"query": query, "variables": variables or {}}).encode("utf-8")
        req = urllib.request.Request(
            API,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer " + self.key,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                data = json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                delay = 3600
                with self._rate_lock:
                    self._retry_at = max(self._retry_at, monotonic() + delay)
                raise FirefliesError("Fireflies: превышен лимит запросов (HTTP 429)", retry_after=delay) from None
            raise FirefliesError(
                f"Fireflies HTTP {e.code}: {e.read()[:200].decode('utf-8', 'replace')}"
            ) from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise FirefliesError(f"Сеть Fireflies недоступна: {e}") from None

        if data.get("errors"):
            err = data["errors"][0]
            raise FirefliesError(str(err.get("message") or err))
        return data["data"]

    def test_auth(self) -> dict:
        q = "{ user { user_id name email } }"
        return self._gql(q).get("user") or {}

    def add_to_live_meeting(self, link: str, title: str,
                            duration_min: int | None = None,
                            language: str = "ru") -> bool:
        q = """mutation($l:String!,$t:String!,$lang:String){
          addToLiveMeeting(meeting_link:$l, title:$t, language:$lang){ success }
        }"""
        v: dict = {"l": link, "t": title, "lang": language}
        if duration_min:
            q = q.replace("$lang:String)", "$lang:String,$d:Int)")
            q = q.replace("language:$lang)", "language:$lang, duration:$d)")
            v["d"] = duration_min
        return bool(self._gql(q, v)["addToLiveMeeting"]["success"])

    def recent_transcripts(self, limit: int = 5) -> list[dict]:
        q = """query($n:Int){ transcripts(limit:$n){
          id title date duration meeting_link
        } }"""
        return self._gql(q, {"n": limit}).get("transcripts") or []

    def transcript_text(self, transcript_id: str) -> dict:
        q = """query($id:String!){ transcript(id:$id){
          id title date duration meeting_link
          sentences { speaker_name text start_time end_time }
        } }"""
        return self._gql(q, {"id": transcript_id}).get("transcript") or {}


# --- Приватность созвонов: сито просьб «не для протокола» ---

_PRIVACY_SIEVE = re.compile(
    r"(?:не\s+(?:для\s+)?(?:протокол|запис|расшифров|публик|выкладыв)|"
    r"между\s+нами|офф[-\s]?рекорд|off\s*record|выреж[иь]|не\s+пиши\s+в\s+чат|"
    r"только\s+про\s+задач)",
    re.I,
)

_LAST_MIN_RE = re.compile(
    r"(?:не\s+(?:пиши|записывай|включай|публикуй)|выреж[иь]|убер[иь])[^\n]{0,40}"
    r"последн(?:ие|их)\s+(\d{1,2})\s*мин",
    re.I,
)


def format_sentences(sentences: list[dict]) -> tuple[str, list[str]]:
    """Собирает текст стенограммы из предложений Fireflies, вырезая «последние N минут» при просьбе."""
    cut_ranges: list[tuple[float, float]] = []
    for s in sentences or []:
        txt = s.get("text") or ""
        m = _LAST_MIN_RE.search(txt)
        if m and s.get("end_time") is not None:
            mins = int(m.group(1))
            end_t = float(s["end_time"])
            cut_ranges.append((max(0.0, end_t - mins * 60), end_t + 15))

    lines: list[str] = []
    speakers: list[str] = []
    for s in sentences or []:
        st = float(s.get("start_time") or 0.0)
        if any(a <= st <= b for a, b in cut_ranges):
            continue
        spk = (s.get("speaker_name") or "Спикер").strip()
        txt = (s.get("text") or "").strip()
        if not txt:
            continue
        if spk not in speakers:
            speakers.append(spk)
        lines.append(f"{spk}: {txt}")
    return "\n".join(lines), speakers


async def detect_privacy_requests(llm, title: str, transcript: str, bot_name: str = "Сириус") -> dict:
    """Проверяет стенограмму на просьбы не публиковать часть разговора."""
    lines = (transcript or "").splitlines()
    if not lines:
        return {"state": "none", "requests": []}
    hit_lines = [i + 1 for i, ln in enumerate(lines) if _PRIVACY_SIEVE.search(ln) or bot_name.lower() in ln.lower()]
    if not hit_lines:
        return {"state": "none", "requests": []}
    if not llm.available:
        return {"state": "doubt", "requests": [], "note": "Модель недоступна для проверки границ приватности"}

    numbered = "\n".join(f"[{i + 1}] {ln}" for i, ln in enumerate(lines))
    prompt = prompts.CALL_REQUESTS_PROMPT.format(
        title=title,
        bot_name=bot_name,
        hits=", ".join(map(str, hit_lines[:20])),
        lines=len(lines),
        transcript=numbered[:45000],
    )
    try:
        raw = await llm.run(prompt, task_class="prep", timeout=90)
        m = re.search(r"\{.*\}", raw, flags=re.S)
        data = json.loads(m.group(0) if m else raw)
        reqs = [r for r in (data.get("requests") or []) if isinstance(r, dict)]
        if not reqs:
            return {"state": "none", "requests": []}
        valid = []
        for r in reqs:
            a = int(r.get("from") or 1)
            b = int(r.get("to") or len(lines))
            a, b = max(1, min(a, len(lines))), max(1, min(b, len(lines)))
            if a > b:
                a, b = b, a
            valid.append({
                "quote": str(r.get("quote") or "")[:200],
                "who": str(r.get("who") or "?"),
                "kind": str(r.get("kind") or "skip"),
                "from": a,
                "to": b,
                "topic": str(r.get("topic") or "закрытое обсуждение"),
                "only": str(r.get("only") or ""),
            })
        return {"state": "applied", "requests": valid}
    except Exception as e:
        log.warning("Проверка приватности созвона ушла в сомнение: %s", e)
        return {"state": "doubt", "requests": [], "note": str(e)[:160]}


def public_transcript(transcript: str, redactions: dict | None) -> tuple[str, str]:
    """Возвращает (публичный_текст, примечание_для_промпта)."""
    red = redactions or {}
    state = red.get("state", "none")
    if state == "none":
        return transcript, ""
    if state == "doubt":
        return "", "\nВНИМАНИЕ: в созвоне есть непроверенная просьба о приватности."
    reqs = red.get("requests") or []
    if any(r.get("kind") == "nothing" for r in reqs):
        return "", "\nУчастники просили не публиковать этот созвон целиком."

    lines = (transcript or "").splitlines()
    hidden = set()
    only_conds = []
    for r in reqs:
        if r.get("kind") == "only" and r.get("only"):
            only_conds.append(r["only"])
        for idx in range(int(r.get("from", 1)), int(r.get("to", 0)) + 1):
            hidden.add(idx)

    out: list[str] = []
    in_gap = False
    for idx, ln in enumerate(lines, 1):
        if idx in hidden:
            if not in_gap:
                out.append(GAP)
                in_gap = True
        else:
            in_gap = False
            out.append(ln)

    note_parts = []
    if hidden:
        note_parts.append(f"\nЧасть разговора вырезана по просьбе участников (маркер «{GAP}») — не упоминай её.")
    if only_conds:
        note_parts.append(f"\nУСЛОВИЕ УЧАСТНИКОВ: включать в протокол {'; '.join(only_conds)}.")
    return "\n".join(out), "".join(note_parts)


def closed_fragments(transcript: str, redactions: dict | None) -> list[tuple[str, str]]:
    """Возвращает список (topic, text) вырезанных частей для закрытой папки владельца."""
    red = redactions or {}
    if red.get("state") != "applied":
        return []
    lines = (transcript or "").splitlines()
    out: list[tuple[str, str]] = []
    for r in red.get("requests") or []:
        a, b = int(r.get("from", 1)), int(r.get("to", 0))
        chunk = "\n".join(lines[max(0, a - 1):min(len(lines), b)]).strip()
        if chunk:
            out.append((r.get("topic") or "закрытый фрагмент", chunk))
    return out
