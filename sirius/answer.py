"""Мозг Сириуса (`Brain`): единый шаг подготовки, ответы со стримингом и источники."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
import json
import logging
import re
from zoneinfo import ZoneInfo

from . import fmt, help_card, llm as llm_mod, modes as modes_mod, outbox, prompts
from .config import Config

log = logging.getLogger("sirius.answer")

_HELP_RE = re.compile(r"^\s*(?:что\s+ты\s+умеешь|помощь|справка|команды)\??\s*$", re.I)
_SOURCES_RE = re.compile(
    r"\b(?:откуда\s+(?:ты\s+)?(?:это\s+)?(?:взял|знаешь)|какие\s+источник|покажи\s+источник|на\s+чём\s+основан)\b",
    re.I,
)
_BOARD_HINT_RE = re.compile(
    r"(?:\b(?:на\s+доск[еу]|по\s+доске|доск[аеиуо]й?|б[эе]клог\w*|мои\s+задач\w*|что\s+у\s+меня\s+на\s+сегодня|"
    r"просроч\w*|карточк\w*|дедлайн\w*|закр(?:ой|ыть)\s+задач\w*|поставь\s+срок|заведи\s+задач\w*)\b|"
    r"(?<![\d.])\d{1,3}(?:-?(?:я|й|ю|ой|ей))?\s+цел[ьиюея]\w*|"
    r"(?:что|как)\s+(?:с|по)\s+(?:цел[ьиюея]|задач|карточк))",
    re.I,
)
_DEEP_RE = re.compile(
    r"(?:подумай\s+глубже|глубже\s+подумай|глубок\w+\s+(?:анализ|разбор)|разбери\s+подробно|подробн\w+\s+разбор)",
    re.I,
)
_LIST_RE = re.compile(
    r"(?:полн\w+\s+(?:список|перечен)|перечисли\s+вс[её]|выпиши\s+вс[её]|вс[её]\s+(?:задач|карточк|цел)[ией]?)",
    re.I,
)
_ACTIONS_RE = re.compile(r"\n*ACTIONS:\s*(\[.*\])\s*$", re.S)
_ACTIONS_STREAM_RE = re.compile(r"(?:\n|^)\s*ACTIONS(?::.*)?$", re.S)
_EXPLICIT_BOARD_DM_RE = re.compile(
    r"\b(?:yougile|югайл\w*|общ\w+\s+доск\w*|по\s+доске|на\s+доск[еу]|мои\s+задач\w*|мои\s+цел\w*|б[эе]клог\w*)\b",
    re.I,
)


def _strip_actions_preview(raw_text: str) -> str:
    """Убирает технический хвост `ACTIONS: [...]` во время живой допечатки ответа."""
    if not raw_text:
        return ""
    return _ACTIONS_STREAM_RE.sub("", raw_text).rstrip()


@dataclass
class Plan:
    route: str
    terms: list[str]
    depth: str = "fast"
    listing: bool = False


def wants_sources(text: str) -> bool:
    return bool(_SOURCES_RE.search(text or ""))


def format_sources_reply(record: dict) -> str:
    sources = record.get("sources") or []
    if not sources:
        return "Для этого ответа в журнале не осталось отдельных первоисточников (это был общий разговор или прямой срез)."
    lines = ["**Откуда я это взял**", ""]
    for s in sources[:12]:
        kind = s.get("kind")
        if kind == "wiki":
            lines.append(f"▪ Вики: `{s.get('ref')}` (обновлено {s.get('ts', '?')[:10]})")
        elif kind == "tr":
            lines.append(f"▪ Созвон: **{s.get('author', 'Встреча')}** ({s.get('ts', '?')[:10]})")
        elif kind == "msg":
            lines.append(f"▪ Сообщение в чате: **{s.get('author', '?')}** ({s.get('ts', '?')[:16].replace('T', ' ')})")
        elif kind == "board":
            lines.append(f"▪ Доска задач: **{s.get('title', 'актуальный снимок')}**")
    return "\n".join(lines)


class Brain:
    def __init__(self, cfg: Config, store, llm: llm_mod.LLM, wiki, board, modes: modes_mod.Modes):
        self.cfg = cfg
        self.store = store
        self.llm = llm
        self.wiki = wiki
        self.board = board
        self.modes = modes

    def _today(self) -> date:
        return datetime.now(ZoneInfo(self.cfg.timezone)).date()

    async def _prepare(self, question: str, asker: str, chat_id: int) -> Plan:
        forced = "board" if (self.board.is_configured() and _BOARD_HINT_RE.search(question)) else None
        if not self.llm.available:
            return Plan(route=forced or ("board" if self.board.is_configured() else "memory"), terms=[])

        recent_rows = self.store.recent_messages(chat_id, limit=6)
        recent = "\n".join(f"{r['user']}: {r['text'][:160]}" for r in recent_rows) or "нет"
        people = [p["name"] for p in self.store.list_people() if p.get("name")]

        prompt = prompts.PREP_PROMPT.format(
            today=self._today().isoformat(),
            asker=asker,
            has_board=str(self.board.is_configured()).lower(),
            team_names=", ".join(people[:25]) or "неизвестно",
            recent=recent,
            question=question,
        )
        try:
            with llm_mod.purpose("prep"):
                raw = await self.llm.run(prompt, task_class="prep", timeout=40)
            m = re.search(r"\{.*\}", raw, flags=re.S)
            data = json.loads(m.group(0) if m else raw)
            route = forced or str(data.get("route") or "memory").strip().lower()
            if route not in ("board", "memory", "chat", "guide"):
                route = "memory"
            if route == "board" and not self.board.is_configured():
                route = "memory"
            terms = list(dict.fromkeys([*(data.get("terms") or []), *(data.get("alt_terms") or []), *(data.get("entities") or [])]))
            return Plan(
                route=route,
                terms=[str(t) for t in terms[:14]],
                depth="deep" if data.get("depth") == "deep" else "fast",
                listing=bool(data.get("listing")),
            )
        except Exception as e:
            log.info("Фолбэк подготовки вопроса: %s", e)
            return Plan(route=forced or "memory", terms=[])

    async def answer(
        self,
        *,
        message,
        question: str,
        asker_name: str,
        is_owner: bool,
        out: outbox.Outbox,
        offer_actions_cb=None,
    ) -> None:
        chat_id = message.chat.id
        is_private = message.chat.type == "private"
        sees_closed = is_owner and is_private

        if _HELP_RE.match(question):
            txt = help_card.owner_help(self.cfg) if sees_closed else help_card.team_help(self.cfg)
            await out.to("help").deliver_markdown(chat_id, txt, reply_to_message_id=message.message_id)
            return

        if not self.llm.available:
            await out.to("qa").reply(
                message,
                "Ключ модели (<code>DEEPSEEK_API_KEY</code>) ещё не подключён. "
                "Добавь его через онбординг в чате агента или в <code>.env</code>.",
            )
            return

        if not is_owner and self.cfg.llm_daily_limit > 0:
            used_today = self.store.user_questions_today(message.from_user.id)
            if used_today >= self.cfg.llm_daily_limit:
                await out.to("qa").reply(
                    message,
                    f"Дневной лимит обращений к модели ({self.cfg.llm_daily_limit}) исчерпан — завтра счётчик обнулится.",
                )
                return

        placeholder = await out.to("qa").reply(message, "🧠 Секунду…")
        persona = prompts.build_persona(self.cfg.profile, is_owner=is_owner, asker_name=asker_name)

        # Вопросы владельца в личке о старте, подключении чатов, интеграциях и настройке самого Сириуса:
        # отвечаем как умный гид по реальному состоянию подключений, а не ищем в пустой вики команды.
        if is_owner and is_private and self._is_self_onboarding_question(question):
            await self._reply_self_guide(message, chat_id, question, asker_name, persona, out, placeholder)
            return

        from . import project_items as pi_mod, project_live as pl_mod, projects as projects_mod
        dm_project_prof = None
        if is_private:
            uid = getattr(getattr(message, "from_user", None), "id", None)
            reply_msg = getattr(message, "reply_to_message", None)
            reply_mid = getattr(reply_msg, "message_id", None)
            dm_code, is_direct_reply = pl_mod.dm_project_context(
                self.store, uid, reply_msg_id=reply_mid, max_age_hours=2.0,
            )
            if dm_code and (is_direct_reply or not _EXPLICIT_BOARD_DM_RE.search(question or "")):
                dm_project_prof = projects_mod.project_profile(self.store, dm_code)
            project_prof = dm_project_prof
        else:
            project_prof = projects_mod.profile_by_chat(self.store, chat_id)
        plan = await self._prepare(question, asker_name, chat_id)
        if plan.route == "guide" and is_owner and is_private:
            await self._reply_self_guide(message, chat_id, question, asker_name, persona, out, placeholder)
            return
        if plan.route == "guide":
            plan = Plan(route="memory", terms=plan.terms, listing=plan.listing, depth=plan.depth)
        if project_prof and (plan.route == "board" or (dm_project_prof and plan.route == "chat")):
            plan = Plan(route="memory", terms=plan.terms, listing=plan.listing, depth=plan.depth)
        if plan.route == "chat" and sees_closed and self._is_chat_status_question(question):
            plan = Plan(route="memory", terms=plan.terms, listing=plan.listing, depth=plan.depth)
        used_sources: list[dict] = []
        pending_actions: list[dict] = []

        try:
            if plan.route == "chat":
                recent_rows = self.store.recent_messages(chat_id, limit=8)
                recent_txt = "\n".join(f"{r['user']}: {r['text'][:200]}" for r in recent_rows)
                if is_owner and is_private:
                    recent_txt = self._owner_self_status() + ("\n\n" + recent_txt if recent_txt else "")
                prompt = prompts.CHITCHAT_PROMPT.format(
                    persona=persona, question=question, asker=asker_name, chat=recent_txt or "пусто"
                )
                with llm_mod.purpose("qa:chat"):
                    reply_md = await self.llm.run(prompt, task_class="chitchat", timeout=60, think=False)
                    if not (reply_md or "").strip():
                        reply_md = await self.llm.run(prompt, task_class="chitchat", timeout=60, think=False)
                if placeholder:
                    await out.to("qa").edit(placeholder, fmt.to_html(reply_md))
                else:
                    await out.to("qa").reply(message, fmt.to_html(reply_md))
                self.store.log_event("qa", str(message.from_user.id), True, detail="chat")
                return

            if plan.route == "board":
                snap = await self._load_board_snapshot()
                board_txt = self.board.format_context(snap, self._today(), query=question, terms=plan.terms)
                used_sources.append({"kind": "board", "title": snap.board_title})
                hits = self.store.search_memory(question, plan.terms, sees_closed=sees_closed, limit=6)
                mem_txt = self._format_hits(hits, used_sources)
                recent_rows = self.store.recent_messages(chat_id, limit=8)
                chat_txt = "\n".join(f"{r['user']}: {r['text'][:220]}" for r in recent_rows)
                prompt = prompts.BOARD_QA_PROMPT.format(
                    persona=persona,
                    format_note=prompts.FORMAT_NOTE,
                    today=self._today().isoformat(),
                    board=board_txt,
                    chat=chat_txt or "нет",
                    memory=mem_txt or "нет",
                    asker=asker_name,
                    question=question,
                )
                wants_deep = (
                    plan.depth == "deep"
                    or plan.listing
                    or bool(_DEEP_RE.search(question))
                    or bool(_LIST_RE.search(question))
                )
                task_cls = "qa_deep" if wants_deep else "qa_fast"
                with llm_mod.purpose("qa:board"):
                    raw_reply = await self._generate_with_stream(
                        prompt, task_cls, out, placeholder,
                        is_group=not is_private,
                        allow_stream=(self.modes.get("fast_answer") == modes_mod.ON),
                        clean=_strip_actions_preview,
                    )
                m_act = _ACTIONS_RE.search(raw_reply)
                reply_md = raw_reply
                if m_act:
                    reply_md = raw_reply[:m_act.start()].strip()
                    try:
                        parsed = json.loads(m_act.group(1))
                        if isinstance(parsed, list):
                            pending_actions = [a for a in parsed if isinstance(a, dict)]
                    except ValueError:
                        pass
            else:
                hits = self.store.search_memory(question, plan.terms, sees_closed=sees_closed, limit=16)
                graph_nodes = self.store.find_graph_nodes(question, sees_closed=sees_closed)
                wiki_chunks: list[str] = []
                if not project_prof:
                    # Страница правил команды всегда доступна при вопросах о процессах (вне клиентских проектов)
                    rules_body = self.wiki.read_page("процессы/правила-команды.md")
                    if rules_body and any(w in question.lower() for w in ("принято", "правил", "регламент", "манифест", "процесс")):
                        wiki_chunks.append(f"[процессы/правила-команды.md]\n{rules_body[:2500]}")
                        used_sources.append({"kind": "wiki", "ref": "процессы/правила-команды.md", "ts": ""})

                    for node in graph_nodes[:3]:
                        page_body = self.wiki.read_page(node["rel_path"])
                        if page_body:
                            neigh = ", ".join(n["dst_slug"] for n in node.get("neighbors", [])[:6])
                            wiki_chunks.append(f"[{node['rel_path']} · связи: {neigh or 'нет'}]\n{page_body[:3500]}")
                            used_sources.append({"kind": "wiki", "ref": node["rel_path"], "ts": node.get("updated", "")})

                proj_wiki_items = self._matching_project_wiki(
                    chat_id=chat_id, is_private=is_private, is_owner=is_owner,
                    user=getattr(message, "from_user", None),
                    question=question, project_prof=project_prof,
                )
                for rel_p, body_p, upd_p in proj_wiki_items:
                    wiki_chunks.insert(0, f"[{rel_p}]\n{body_p}")
                    used_sources.append({"kind": "wiki", "ref": rel_p, "ts": upd_p})

                frag_txt = self._format_hits(hits, used_sources, wiki_out=wiki_chunks)
                if project_prof:
                    proj_blocks: list[str] = []
                    roles_txt = projects_mod.get_project_roles(self.store, project_prof["code"])
                    if roles_txt:
                        proj_blocks.append(f"[Роли в проекте {projects_mod.display_title(project_prof)}]\n{roles_txt}")
                    open_rows = pi_mod.ProjectItems(self.store).list(project_prof["code"], status="open")
                    if open_rows:
                        from . import project_live as pl_mod
                        today_d = self._today()
                        p_lines = [f"[Открытые дела проекта {projects_mod.display_title(project_prof)} ({len(open_rows)})]"]
                        for r in open_rows[:12]:
                            ln = "• " + r["title"]
                            if r.get("owner"):
                                ln += f" · {r['owner']}"
                            if r.get("due"):
                                ln += f" · до {r['due']}"
                            if r.get("waiting_for"):
                                ln += f" · ждём: {r['waiting_for']}"
                            sn = pl_mod.get_item_snooze(self.store, project_prof["code"], r["id"])
                            if sn and today_d < sn:
                                ln += f" · на паузе до {sn:%d.%m}"
                            if r.get("details"):
                                last_note = str(r["details"]).strip().splitlines()[-1][:200]
                                ln += f" · статус: {last_note}"
                            p_lines.append(ln)
                        proj_blocks.append("\n".join(p_lines))
                    proj_cid = project_prof.get("chat_id") if isinstance(project_prof.get("chat_id"), int) else chat_id
                    if hasattr(self.store, "list_reminders"):
                        try:
                            from . import reminders as rem_mod
                            rems_p = self.store.list_reminders(chat_id=proj_cid, status="active")
                            if rems_p:
                                r_lines = ["[Активные напоминания в этом чате]"]
                                for rm in rems_p[:10]:
                                    sched = rem_mod.format_schedule_ru(rm, ZoneInfo(self.cfg.timezone))
                                    who_r = f" ({rm['target_name']})" if rm.get("target_name") else ""
                                    r_lines.append(f"• #{rm['id']} · {sched}{who_r} — {(rm.get('text') or '')[:120]}")
                                proj_blocks.append("\n".join(r_lines))
                        except Exception:
                            pass
                    recent_p = self.store.recent_messages(proj_cid, limit=25)
                    if recent_p:
                        from . import project_live as pl_mod
                        known_p, by_uid_p, by_un_p = pl_mod._people_index(self.store, project_prof["code"])
                        c_lines = ["[Последние сообщения этого проектного чата]"]
                        for r in recent_p:
                            if (r.get("text") or "").strip():
                                who = pl_mod._resolve_author(r, by_uid_p, by_un_p, known_p)
                                body = pl_mod._resolve_mentions(r["text"][:1500], by_un_p)
                                c_lines.append(f"[{(r.get('ts') or '')[:16].replace('T', ' ')}] {who}: {body}")
                        if len(c_lines) > 1:
                            proj_blocks.append("\n".join(c_lines))
                    if proj_blocks:
                        frag_txt = "\n\n".join(proj_blocks) + ("\n\n" + frag_txt if frag_txt else "")
                if sees_closed and self._is_chat_status_question(question):
                    chats_snap = self._owner_chats_snapshot()
                    if chats_snap:
                        frag_txt = chats_snap + ("\n\n" + frag_txt if frag_txt else "")
                if is_owner and is_private:
                    # Страховка на случай фолбэка _prepare или нестандартной формулировки новичка:
                    # владелец в личке всегда видит реальный статус Сириуса и механику подключения.
                    status_block = "[Актуальный статус самого Сириуса и инструкция подключения]\n" + self._owner_self_status()
                    frag_txt = status_block + ("\n\n" + frag_txt if frag_txt else "")
                prompt = prompts.MEMORY_QA_PROMPT.format(
                    persona=persona,
                    format_note=prompts.FORMAT_NOTE,
                    list_note=prompts.LIST_MODE_NOTE if plan.listing else "",
                    today=self._today().isoformat(),
                    asker=asker_name,
                    question=question,
                    wiki="\n\n".join(wiki_chunks) or "нет подходящих страниц вики",
                    fragments=frag_txt or "нет совпадений в переписке и созвонах",
                )
                task_cls = "qa_deep" if (plan.depth == "deep" or plan.listing) else "qa_fast"
                with llm_mod.purpose("qa:memory"):
                    reply_md = await self._generate_with_stream(
                        prompt, task_cls, out, placeholder,
                        is_group=not is_private,
                        allow_stream=(self.modes.get("fast_answer") == modes_mod.ON),
                    )

            with outbox.capture() as sent_ids:
                stream_fin = outbox.AnswerStream(out, "qa", placeholder, is_group=not is_private)
                await stream_fin.finish(reply_md)

            target_msg_id = sent_ids[-1] if sent_ids else (placeholder.message_id if placeholder else 0)
            if target_msg_id:
                self.store.save_reply_sources(chat_id, target_msg_id, plan.route, question, used_sources)

            if pending_actions and callable(offer_actions_cb):
                await offer_actions_cb(message, pending_actions)

            self.store.log_event("qa", str(message.from_user.id), True, detail=plan.route)
        except Exception as e:
            log.exception("Ошибка ответа на вопрос")
            self.store.log_event("qa", str(message.from_user.id), False, detail=str(e)[:200])
            err_text = f"Не удалось собрать ответ: {fmt.to_html(str(e)[:220])}"
            if placeholder:
                await out.to("qa").edit(placeholder, err_text)
            else:
                await out.to("qa").reply(message, err_text)

    def _matching_project_wiki(self, *, chat_id: int, is_private: bool, is_owner: bool,
                               user, question: str, project_prof: dict | None) -> list[tuple[str, str, str]]:
        """Прочитать страницы закрытой мини-вики `проекты/<код>/` строго по правам доступа."""
        from . import project_wiki as pw_mod, projects as projects_mod

        if project_prof and project_prof.get("code"):
            return pw_mod.read_project_wiki_for_qa(
                self.wiki, code=project_prof["code"], question=question, has_live_context=True,
            )

        if is_private:
            prof = projects_mod.match_project_in_text(self.store, question, active_only=False)
            if not prof or not prof.get("code"):
                return []
            code = prof["code"].strip().casefold()
            allowed = is_owner
            if not allowed and user is not None and hasattr(self.store, "active_grants"):
                uid = getattr(user, "id", None)
                uname = (getattr(user, "username", None) or "").lstrip("@").lower()
                for g in self.store.active_grants():
                    g_scope = (g.get("scope") or "").strip().lower()
                    if g_scope not in ("all", f"project:{code}"):
                        continue
                    if (uid is not None and g.get("user_id") == uid) or (
                        uname and (g.get("username") or "").lstrip("@").lower() == uname
                    ):
                        allowed = True
                        break
            if not allowed:
                return []
            return pw_mod.read_project_wiki_for_qa(
                self.wiki, code=code, question=question, has_live_context=False,
            )

        if self.cfg.team_chat_id and chat_id == self.cfg.team_chat_id:
            prof = projects_mod.match_project_in_text(self.store, question, active_only=True)
            if not prof or not prof.get("code"):
                return []
            return pw_mod.read_project_wiki_for_qa(
                self.wiki, code=prof["code"], question=question, has_live_context=False,
            )

        return []

    async def _load_board_snapshot(self):
        import asyncio
        if self.modes.get("board_live") != modes_mod.OFF:
            cached = self.store.get_board_cache(max_age_sec=600)
            if cached:
                snap = self.board.deserialize_snapshot(cached)
                if snap is not None:
                    return snap
        snap = await asyncio.to_thread(self.board.load_snapshot, self._today())
        self.store.set_board_cache(self.board.serialize_snapshot(snap))
        return snap

    async def _reply_self_guide(self, message, chat_id: int, question: str, asker_name: str,
                                persona: str, out: outbox.Outbox, placeholder) -> None:
        try:
            recent_rows = self.store.recent_messages(chat_id, limit=6)
            recent_txt = "\n".join(f"{r['user']}: {r['text'][:200]}" for r in recent_rows)
            prompt = prompts.SELF_GUIDE_PROMPT.format(
                persona=persona,
                format_note=prompts.FORMAT_NOTE,
                asker=asker_name,
                question=question,
                self_status=self._owner_self_status(),
                chat=recent_txt or "пусто",
            )
            with llm_mod.purpose("qa:self_guide"):
                reply_md = await self._generate_with_stream(
                    prompt, "qa_fast", out, placeholder, is_group=False, allow_stream=False
                )
            with outbox.capture():
                stream_fin = outbox.AnswerStream(out, "qa", placeholder, is_group=False)
                await stream_fin.finish(reply_md)
            self.store.log_event("qa", str(message.from_user.id), True, detail="self_guide")
        except Exception as e:
            log.exception("Ошибка ответа гида онбординга")
            err_text = f"Не удалось собрать ответ: {fmt.to_html(str(e)[:220])}"
            if placeholder:
                await out.to("qa").edit(placeholder, err_text)
            else:
                await out.to("qa").reply(message, err_text)

    @staticmethod
    def _is_self_onboarding_question(question: str) -> bool:
        """Вопросы владельца про запуск, подключение и настройку самого Сириуса (устойчиво к ошибкам STT)."""
        low = (question or "").casefold().strip()
        if not low:
            return False
        patterns = (
            r"(чего|что)\s+(теб[ея]\s+|нам\s+|ещё\s+|еще\s+)?не\s+хватает",
            r"не\s+хватает\s+.*(старт|нача|работ|запуск)",
            r"(что|чего)\s+(нам\s+|теб[ея]\s+)?(нужно|надо)\s+.*(старт|нача\w*|запуск)",
            r"с\s+чего\s+(нам\s+)?нач(ать|нём|нем)",
            r"как\s+(нам\s+)?(с\s+тобой\s+)?начать\s+работ",
            r"как\s+(тебя|сириус\w*|бота)?\s*(подключ|добав|настро|запуст|перенес|перевез)",
            r"(к\s+чат\w*|в\s+чат\w*|в\s+групп\w*).*(подключ|добав)",
            r"(подключ|добав)\w*.*(к\s+чат\w*|в\s+чат\w*|в\s+групп\w*|доск\w*|трекер|zoom|зум|fireflies|deepgram)",
            r"(перенес\w*|перевез\w*).*(vps|впс|сервер)",
            r"(какие|что\s+за)\s+команд",
            r"что\s+(у\s+тебя\s+)?(уже\s+)?подключен",
            r"(дальнейш\w*|следующ\w*)\s+шаг\w*.*(настройк|запуск|подключ|старт|работ)",
            r"как\s+работа\w*\s+пульт|зачем\s+нуж\w*\s+signals",
        )
        return any(re.search(p, low) for p in patterns)

    def _owner_self_status(self) -> str:
        """Живой паспорт состояния Сириуса и инструкция подключения для ответов владельцу."""
        import sys as _sys
        chats = self.store.list_chats()
        h = self.store.health_summary(24)
        env_label = "локально на компьютере владельца" if _sys.platform in ("darwin", "win32") else "на сервере (VPS 24/7)"
        if not chats:
            chats_line = (
                "Подключённых рабочих чатов: 0 (главный шаг для старта — добавить меня участником "
                "в рабочий чат команды или в тестовую группу!)"
            )
        else:
            names_list = ", ".join(f"«{c.get('title') or c.get('chat_id')}»" for c in chats[:10])
            chats_line = f"Подключённых рабочих чатов: {len(chats)} ({names_list})"

        board_line = (
            f"подключён ({self.cfg.board_provider})"
            if (self.board and self.board.is_configured())
            else "не подключён (опционально: YouGile, Kaiten, Jira, Trello или любой трекер по API)"
        )
        voice_line = "подключён (Deepgram — расшифровываю войсы и кружочки)" if self.cfg.voice_ready else "не подключён (Deepgram даёт $200 бонуса, подключается за 2 мин)"
        calls_line = (
            f"Zoom: {'да' if self.cfg.zoom_ready else 'нет'}, Fireflies: {'да' if self.cfg.fireflies_ready else 'нет'}"
        )
        return (
            f"- {chats_line}\n"
            f"- Мозг (DeepSeek): {'подключён' if self.llm.available else 'не подключён'}\n"
            f"- Голос (Deepgram): {voice_line}\n"
            f"- Трекер задач: {board_line}\n"
            f"- Созвоны: {calls_line}\n"
            f"- База знаний (Obsidian): готова ({h['wiki_nodes']} узлов, {h['wiki_edges']} связей)\n"
            f"- Среда запуска: {env_label}\n\n"
            "КАК ПОДКЛЮЧАТЬСЯ И НАСТРАИВАТЬСЯ:\n"
            "1. Подключить рабочий или тестовый чат Telegram: просто добавь меня в группу через «Добавить участников». "
            "Важно: в @BotFather должен быть выключен Group Privacy (Bot Settings → Group Privacy → Turn off) "
            "либо выдай мне права админа, иначе Telegram не отдаёт переписку группы. "
            "Сразу после добавления я сам пришлю сюда в личку кнопки: «Сделать главным чатом команды» или "
            "«Проектный чат» (в режиме «Тихий сбор памяти» или «Активный разбор дел» с кураторами).\n"
            "2. Настроить режимы без стресса для команды: команда /signals открывает пульт — каждую функцию можно "
            "сначала обкатать в режиме «Только мне», а потом включить всем.\n"
            "3. Добавить трекер задач, голос Deepgram, Zoom, Fireflies или переехать на VPS 24/7: "
            "просто напиши в чате агента (Codex / Claude Code / Antigravity) «подключи мне YouGile / Zoom» "
            "или «перенеси Сириуса на VPS» — агент проведёт за руку.\n"
            "4. Основные команды (также доступны по «/» и кнопке Меню): /signals, /help, /health, /chats, "
            "/summary, /report, /ingest, /lint, /people, /calls."
        )

    def _is_chat_status_question(self, question: str) -> bool:
        low = (question or "").casefold()
        if re.search(
            r"\b(?:чат\w*|групп\w*|проект\w*|подключ\w*|добавил\w*|сообщени\w*|молч\w*|не\s+види\w*|не\s+работа\w*)\b",
            low,
        ):
            return True
        q_norm = re.sub(r"[^a-zа-яё0-9]+", "", low.replace("ё", "е"))
        if not q_norm:
            return False
        for c in self.store.list_chats():
            title = (c.get("title") or "").casefold().replace("ё", "е")
            for tok in re.findall(r"[a-zа-я0-9]{4,}", title):
                if tok in q_norm:
                    return True
        return False

    def _owner_chats_snapshot(self) -> str:
        with self.store._lock:
            rows = self.store.db.execute(
                "SELECT c.chat_id, c.title, c.status, COUNT(m.msg_id) AS msg_cnt, MAX(m.ts) AS last_ts "
                "FROM chats c LEFT JOIN messages m ON m.chat_id = c.chat_id "
                "WHERE c.status != 'left' "
                "GROUP BY c.chat_id ORDER BY msg_cnt DESC"
            ).fetchall()
        if not rows:
            return (
                "[Справка о подключённых чатах Сириуса — актуальное состояние базы]\n"
                "Подключённых групповых чатов сейчас: 0. Бот ещё не добавлен ни в один рабочий чат.\n"
                "Чтобы подключить: добавь меня участником в нужную группу Telegram (при выключенном Group Privacy "
                "в @BotFather или с правами админа) — я сам пришлю в личку кнопки «Сделать главным чатом команды» "
                "или «Проектный чат»."
            )
        lines = ["[Справка о подключённых чатах Сириуса — актуальное состояние базы]"]
        from . import projects as projects_mod
        by_chat = {p["chat_id"]: p for p in projects_mod.list_projects(self.store) if p.get("chat_id")}
        for r in rows[:25]:
            title = r["title"] or str(r["chat_id"])
            status = r["status"] or "active"
            cnt = int(r["msg_cnt"] or 0)
            if cnt == 0:
                msg_info = "сообщений в базе: 0 (в чате пока ничего не писали после подключения либо у бота нет доступа к сообщениям)"
            else:
                msg_info = f"сообщений в базе: {cnt} (последнее {(r['last_ts'] or '')[:10]})"
            prof = by_chat.get(int(r["chat_id"]))
            extra = ""
            if prof:
                cur = ", ".join(prof.get("curators") or []) or "не назначен"
                card = f"{prof.get('board_card_code') or ''} {prof.get('board_card_title') or ''}".strip()
                extra = f"; проект={prof['code']} ({prof.get('mode', 'quiet')}), главный: {cur}"
                if card:
                    extra += f", карточка: {card}"
            lines.append(f"• {title} — статус: {status}{extra}; {msg_info}")
        return "\n".join(lines)

    async def _generate_with_stream(self, prompt: str, task_cls: str, out: outbox.Outbox,
                                    placeholder, *, is_group: bool, allow_stream: bool,
                                    clean=None) -> str:
        if not allow_stream or placeholder is None:
            return await self.llm.run(prompt, task_class=task_cls, timeout=180)
        streamer = outbox.AnswerStream(out, "qa", placeholder, is_group=is_group, clean=clean)
        try:
            return await self.llm.run_stream(
                prompt, task_class=task_cls, timeout=180, on_text=streamer.push
            )
        except llm_mod.StreamBroken:
            return await self.llm.run(prompt, task_class=task_cls, timeout=180)

    @staticmethod
    def _format_hits(hits: list[dict], used_sources: list[dict],
                     wiki_out: list[str] | None = None) -> str:
        frags: list[str] = []
        seen_refs = {s.get("ref") for s in used_sources if s.get("ref")}
        for h in hits:
            ref = h.get("ref") or ""
            if ref in seen_refs:
                continue
            seen_refs.add(ref)
            src = h.get("src")
            body = (h.get("body") or "").strip()
            ts = (h.get("ts") or "")[:16].replace("T", " ")
            author = h.get("author") or "?"
            if src == "wiki" and wiki_out is not None:
                wiki_out.append(f"[{ref} · {ts[:10]}]\n{body[:3000]}")
                used_sources.append({"kind": "wiki", "ref": ref.replace("wiki:", ""), "ts": ts})
            elif src == "tr":
                frags.append(f"[Созвон «{author}» · {ts[:10]}]\n{body[:2500]}")
                used_sources.append({"kind": "tr", "author": author, "ts": ts, "ref": ref})
            else:
                frags.append(f"[Чат · {ts} · {author}] {body[:800]}")
                used_sources.append({"kind": "msg", "author": author, "ts": ts, "ref": ref})
        return "\n\n".join(frags)
