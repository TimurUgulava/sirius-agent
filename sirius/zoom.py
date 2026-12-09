"""Zoom: создание встреч через Server-to-Server OAuth и разбор просьб о встрече."""
from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import json
import logging
import re
from threading import RLock
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

log = logging.getLogger("sirius.zoom")

TOKEN_URL = "https://zoom.us/oauth/token"
API = "https://api.zoom.us/v2"


class ZoomError(RuntimeError):
    pass


class ZoomConflictError(ZoomError):
    def __init__(self, busy_until: datetime | None, free_slot: datetime | None):
        super().__init__("В это время в Zoom уже идёт или назначена встреча")
        self.busy_until = busy_until
        self.free_slot = free_slot


class Zoom:
    def __init__(self, account_id: str, client_id: str, client_secret: str):
        self.account_id = account_id
        self.client_id = client_id
        self.client_secret = client_secret
        self._token: str | None = None
        self._expires = datetime.now(timezone.utc)
        self._lock = RLock()

    def _fetch_token(self) -> str:
        data = urllib.parse.urlencode({
            "grant_type": "account_credentials",
            "account_id": self.account_id,
        }).encode("utf-8")
        basic = base64.b64encode(f"{self.client_id}:{self.client_secret}".encode("utf-8")).decode("ascii")
        req = urllib.request.Request(
            TOKEN_URL,
            data=data,
            headers={
                "Authorization": "Basic " + basic,
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                body = json.load(r)
        except urllib.error.HTTPError as e:
            raise ZoomError(f"Zoom OAuth HTTP {e.code}: {e.read()[:200].decode('utf-8', 'replace')}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise ZoomError(f"Сеть Zoom недоступна: {e}") from None

        self._token = body["access_token"]
        self._expires = datetime.now(timezone.utc) + timedelta(seconds=int(body.get("expires_in", 3600)) - 60)
        return self._token

    def token(self) -> str:
        with self._lock:
            if not self._token or datetime.now(timezone.utc) >= self._expires:
                return self._fetch_token()
            return self._token

    def _request(self, method: str, path: str, body: dict | None = None) -> dict:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            API + path,
            data=data,
            method=method,
            headers={
                "Authorization": "Bearer " + self.token(),
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            raise ZoomError(
                f"Zoom {method} {path}: HTTP {e.code} {e.read()[:240].decode('utf-8', 'replace')}"
            ) from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise ZoomError(f"Zoom {method} {path}: сеть недоступна ({e})") from None

    def list_upcoming_intervals(self) -> list[tuple[datetime, datetime]]:
        """Возвращает занятые слоты. Если у приложения нет scope на список встреч — мягко пропускает проверку."""
        intervals: list[tuple[datetime, datetime]] = []
        try:
            reply = self._request("GET", "/users/me/meetings?type=upcoming&page_size=50")
        except ZoomError as e:
            log.info("Проверка пересечений Zoom пропущена (возможно, не выдан scope list_meetings): %s", e)
            return []
        for row in reply.get("meetings") or []:
            raw = row.get("start_time")
            dur = int(row.get("duration") or 45)
            if not raw:
                continue
            try:
                st = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                intervals.append((st, st + timedelta(minutes=max(15, dur))))
            except ValueError:
                continue
        return sorted(intervals, key=lambda x: x[0])

    def create_meeting(
        self,
        topic: str,
        start_time: datetime | None = None,
        duration_min: int = 45,
        timezone_name: str = "Europe/Moscow",
        *,
        force: bool = False,
    ) -> dict:
        now = datetime.now(timezone.utc)
        target_start = start_time.astimezone(timezone.utc) if start_time else now
        target_end = target_start + timedelta(minutes=duration_min)

        if not force:
            for busy_st, busy_end in self.list_upcoming_intervals():
                if target_start < busy_end and target_end > busy_st:
                    free_at = busy_end + timedelta(minutes=5)
                    raise ZoomConflictError(busy_end, free_at)

        is_instant = start_time is None or abs((target_start - now).total_seconds()) < 180
        payload: dict = {
            "topic": topic or "Созвон команды",
            "type": 1 if is_instant else 2,
            "duration": duration_min,
            "timezone": timezone_name,
            "settings": {
                "join_before_host": True,
                "waiting_room": False,
                "auto_recording": "cloud",
            },
        }
        if not is_instant:
            local_dt = target_start.astimezone(ZoneInfo(timezone_name))
            payload["start_time"] = local_dt.strftime("%Y-%m-%dT%H:%M:%S")

        res = self._request("POST", "/users/me/meetings", payload)
        return {
            "id": str(res.get("id") or ""),
            "join_url": res.get("join_url") or "",
            "topic": res.get("topic") or topic,
            "start_time": target_start.isoformat(),
            "duration": duration_min,
            "instant": is_instant,
        }


# --- Детерминированный разбор просьбы «создай зум» (без ожидания LLM) ---

_ZOOM_CREATE_RE = re.compile(
    r"(?<!\bне\s)\b(?:созда(?:й|йте|ть|шь|дим)|сдела(?:й|йте|ть|ешь|ем)|"
    r"подним(?:и|ите|ать)|организ(?:уй|уйте|овать)|завед(?:и|ите|ёшь|ем)|"
    r"назнач(?:ь|ьте|ить)|постав(?:ь|ьте|ить)|кинь|скинь|дай|открой)\b"
    r"[^.!?\n]{0,40}\b(?:зум\w*|zoom|созвон|встречу)\b",
    re.I,
)
_ZOOM_EXPLICIT_RE = re.compile(
    r"\b(?:зум|zoom)\s+(?:сейчас|через\s+\d+|сегодня|завтра|на\s+\d{1,2}[:.]\d{2})\b"
    r"|\bнуж(?:ен|на)\s+(?:зум|zoom|ссылк\w*\s+на\s+(?:зум|zoom|созвон|встречу))\b"
    r"|\bссылк\w*\s+на\s+(?:зум|zoom|созвон|встречу)\b",
    re.I,
)
_ZOOM_NEG_RE = re.compile(
    r"\b(?:не\s+(?:надо|нужно|нужен|создавай|делай|ставь|заводи|поднимай|организуй)|"
    r"без\s+(?:зума|zoom))\b",
    re.I,
)

_WEEKDAYS = {
    "понедельник": 0, "пн": 0,
    "вторник": 1, "вт": 1,
    "среду": 2, "среда": 2, "ср": 2,
    "четверг": 3, "чт": 3,
    "пятницу": 4, "пятница": 4, "пт": 4,
    "субботу": 5, "суббота": 5, "сб": 5,
    "воскресенье": 6, "вс": 6,
}


def wants_zoom(text: str) -> bool:
    """Распознать явную просьбу создать Zoom (без ложных срабатываний на «встреча» в рассказах)."""
    raw = (text or "").strip()
    if not raw:
        return False
    for clause in re.split(r"[.!?\n]+", raw):
        c = clause.strip()
        if not c or _ZOOM_NEG_RE.search(c):
            continue
        if _ZOOM_CREATE_RE.search(c) or _ZOOM_EXPLICIT_RE.search(c):
            return True
    return False


def parse_zoom_request(text: str, now: datetime) -> dict:
    """Возвращает {'topic': str, 'start': datetime | None, 'duration': int}."""
    raw = (text or "").strip()
    duration = 45
    m_dur = re.search(r"на\s+(\d{1,3})\s*мин", raw, re.I)
    if m_dur:
        duration = max(15, min(240, int(m_dur.group(1))))
    elif re.search(r"на\s+полчаса", raw, re.I):
        duration = 30
    elif re.search(r"на\s+(?:час|1\s*ч\b)", raw, re.I):
        duration = 60
    elif re.search(r"на\s+полтора\s+часа", raw, re.I):
        duration = 90

    start: datetime | None = None
    m_in = re.search(r"через\s+(\d{1,3})\s*мин", raw, re.I)
    if m_in:
        start = now + timedelta(minutes=int(m_in.group(1)))
    else:
        base_day = now
        if re.search(r"\bпослезавтра\b", raw, re.I):
            base_day = now + timedelta(days=2)
        elif re.search(r"\bзавтра\b", raw, re.I):
            base_day = now + timedelta(days=1)
        else:
            for wd_word, wd_idx in _WEEKDAYS.items():
                if re.search(rf"\bв[о]?\s+{wd_word}\b", raw, re.I):
                    delta = (wd_idx - now.weekday()) % 7
                    base_day = now + timedelta(days=delta or 7)
                    break

        m_time = re.search(r"(?:в|на)\s*(\d{1,2})[:.](\d{2})\b", raw, re.I)
        if m_time:
            hh, mm = int(m_time.group(1)), int(m_time.group(2))
            if 0 <= hh <= 23 and 0 <= mm <= 59:
                candidate = base_day.replace(hour=hh, minute=mm, second=0, microsecond=0)
                if candidate < now - timedelta(minutes=5) and base_day.date() == now.date():
                    candidate += timedelta(days=1)
                start = candidate

    # Тема встречи — если названа после двоеточия, «по теме» или «обсудить»
    topic = "Рабочий созвон"
    m_topic = re.search(r"(?:тема|по\s+теме|обсудить|обсудим|про)\s+«?([^»\n.,;]{3,70})»?", raw, re.I)
    if m_topic:
        topic = m_topic.group(1).strip().capitalize()

    return {"topic": topic, "start": start, "duration": duration}
