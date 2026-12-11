#!/usr/bin/env python3
"""Быстрые самопроверки ядра Публичного Сириуса (`sirius-agent` v0.1)."""
from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
import sys
import tempfile
from zoneinfo import ZoneInfo

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from sirius import (
    answer,
    config,
    fireflies,
    fmt,
    help_card,
    modes,
    names,
    persona,
    prompts,
    rich,
    store as store_mod,
    team_profile,
    wiki as wiki_mod,
    zoom,
)
from sirius.boards import BoardColumn, BoardSnapshot, TaskItem, analyze_snapshot, create_board_adapter
from sirius.boards.base import parse_numbered_reply, render_morning_post


def run_tests() -> int:
    passed = 0
    failed = 0

    def check(cond: bool, label: str) -> None:
        nonlocal passed, failed
        if cond:
            passed += 1
        else:
            failed += 1
            print(f"❌ FAIL: {label}")

    # 1. Профиль команды и конфиг без падения на пустых секретах
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / ".env").write_text("TELEGRAM_BOT_TOKEN=123:test\n", encoding="utf-8")
        (root / "config.env").write_text("BOARD_PROVIDER=none\n", encoding="utf-8")
        prof = team_profile.TeamProfile(
            bot_name="Сириус",
            team_name="Альфа Продукт",
            team_description="разработка B2B SaaS",
            owner_name="Алексей",
            owner_username="alex_lead",
            brand_terms=["AlphaCloud"],
            aliases={"alex": "Алексей"},
        )
        team_profile.save(prof, root / "team_profile.json")
        cfg = config.load(root)
        check(not cfg.paired_owner and not cfg.paired_team, "мягкий старт без привязанных ID чатов")
        check(not cfg.board_ready and cfg.board_provider == "none", "режим без доски задач")
        check(cfg.profile.team_name == "Альфа Продукт" and cfg.profile.owner_name == "Алексей", "чтение профиля команды")

        names.configure(cfg.profile.aliases, cfg.profile.brand_terms)
        check(names.canon("Alex") == "Алексей", "канонизация имени по профилю")
        check("<b>AlphaCloud</b>" in fmt.to_html("**alphacloud**"), "исправление написания бренда и HTML-разметки")

        stranger = persona.stranger_reply(cfg.profile)
        check("Альфа Продукт" in stranger and "Алексей" in stranger, "отказ чужаку подставляет команду и владельца")

        p_str = prompts.build_persona(cfg.profile, is_owner=True)
        check("Альфа Продукт" in p_str and "AlphaCloud" in p_str, "промпт персоны строится по профилю")

        h_team = help_card.team_help(cfg)
        h_owner = help_card.owner_help(cfg)
        check("Альфа Продукт" in h_team and "/signals" in h_owner, "памятки /help адаптируются под конфиг")

        # 2. SQLite Store, Режимы (/signals) и откат «Вернуть как было»
        st = store_mod.Store(root / "var" / "test.sqlite3")
        m = modes.Modes(st, owner_id=777)
        boot = m.bootstrap({})
        check(boot["wiki_revision"] == modes.OWNER, "стартовый режим ревизии вики — owner")
        check(modes.parse("timur") == modes.OWNER, "обратная совместимость режима timur -> owner")
        check(m.set("wiki_fill", modes.DRY), "переключение режима в dry")
        check(m.prev("wiki_fill") == modes.ON, "сохранение предыдущего режима для кнопки возврата")
        check(m.revert("wiki_fill") == modes.ON and m.get("wiki_fill") == modes.ON, "кнопка «Вернуть как было» восстанавливает режим")
        check(not m.set("signals", modes.OFF) and m.get("signals") == modes.ON, "защищённые базовые функции нельзя выключить")
        ask_confirm = modes.confirm_text("wiki_revision", before=modes.OWNER)
        check(bool(ask_confirm and "Ежемесячная ревизия вики" in ask_confirm), "текст подтверждения перед включением всем")

        # 3. FTS5 память и разделение публичного / закрытого
        st.save_message(-100500, 10, 1, "Мария", "maria", "Договорились выпустить релиз AlphaCloud 15 декабря", index_memory=True)
        tr_id = st.save_transcript(
            "fireflies", "ext-1", -100500, "Синк по продукту", "2026-11-27T10:00:00", 30.0,
            None, "Спикер: секретный бюджет 5 млн", visibility="owner", protocol="Решили закрыть спринт",
        )
        hits_team = st.search_memory("релиз или бюджет", ["релиз", "бюджет"], sees_closed=False)
        hits_owner = st.search_memory("релиз или бюджет", ["релиз", "бюджет"], sees_closed=True)
        check(len(hits_team) == 1 and hits_team[0]["src"] == "msg", "команда не видит закрытый созвон в поиске")
        check(len(hits_owner) == 2, "владелец в личке видит и чат, и закрытый созвон")

        # Первоисточники ответа («Откуда ты это взял?»)
        st.save_reply_sources(-100500, 99, "memory", "когда релиз?", [{"kind": "msg", "author": "Мария", "ts": "2026-11-27T10:00"}])
        rec = st.get_reply_sources(-100500, 99)
        check(answer.wants_sources("А откуда ты это взял?") and "Мария" in answer.format_sources_reply(rec or {}), "выдача первоисточников ответа")

        # 4. Вики и граф знаний без потери текста + архивация хроники
        wm = wiki_mod.WikiManager(root / "sirius-wiki", store=st)
        wm.ensure_initialized("Альфа Продукт")
        check((root / "sirius-wiki" / "WIKI-GRAPH.md").exists(), "создание реестра графа WIKI-GRAPH.md")
        check(wm.upsert_section("процессы/правила-команды.md", "Правила", "Суть", "хак", by_owner=False) is None, "защита авторской страницы от авторазбора")
        saved_p = wm.upsert_section(
            "проекты/запуск-облака.md",
            "Запуск облака",
            "Суть сейчас",
            "Ведёт [[люди/мария]]. Релиз намечен на 15 декабря.",
            node_type="проект",
        )
        wm.upsert_section("люди/мария.md", "Мария", "Роль и зоны", "Отвечает за [[проекты/запуск-облака]].", node_type="человек")
        nodes_cnt, edges_cnt = wm.reindex_all()
        check(saved_p == "проекты/запуск-облака.md" and nodes_cnt >= 3 and edges_cnt >= 2, "сборка узлов и связей графа вики")

        # Проверка архивации длинной хроники без потери строк
        for idx in range(40):
            wm.upsert_section("проекты/запуск-облака.md", "Запуск облака", "Хроника", f"- Строка хроники №{idx}")
        arch_files = list((root / "sirius-wiki" / "архив").glob("*.md"))
        check(len(arch_files) == 1 and "Строка хроники №0" in arch_files[0].read_text(encoding="utf-8"), "архивация старой хроники без потери фактов")

        # Закрытая папка вики не попадает в поиск команды
        wm.write_closed_note("peregovory-nda", "Переговоры NDA", "Условие выкупа доли 20 процентов")
        check(len(st.search_memory("выкупа доли", sees_closed=False)) == 0, "закрытая папка вики скрыта от команды")
        check(len(st.search_memory("выкупа доли", sees_closed=True)) == 1, "закрытая папка вики видна владельцу")

        # Привязка user_id к персональному допуску при первом сообщении и защита от перехвата логина
        st.add_grant("@contractor_alex", granted_by="Алексей")
        check(st.has_grant(None, "contractor_alex"), "допуск по логину до первого сообщения")
        st.touch_person(501, "Contractor_Alex", "Саша")
        check(st.has_grant(501, "new_username") and not st.has_grant(999, "contractor_alex"),
              "после первого сообщения допуск жёстко привязан к user_id")
        st.close()

        # 5. Универсальный слой доски задач и нумерованные правки
        adapter = create_board_adapter(cfg)
        check(not adapter.is_configured(), "NullBoardAdapter при выключенной доске")
        today = date(2026, 12, 10)
        snap = BoardSnapshot(
            provider="yougile",
            board_title="Декабрь",
            columns=[
                BoardColumn("c1", "В работе", "work", [
                    TaskItem("t1", "PRJ-1", "Сверстать лендинг", "c1", "В работе", ["Мария"], "2026-12-10"),
                    TaskItem("t2", "PRJ-2", "Подключить оплату", "c1", "В работе", ["Иван"], "2026-12-05"),
                    TaskItem("t3", "PRJ-3", "Написать документацию", "c1", "В работе", [], None),
                ]),
                BoardColumn("c2", "Бэклог", "backlog", [
                    TaskItem("t4", "PRJ-4", "Идея на весну", "c2", "Бэклог", [], None),
                ]),
            ],
        )
        bn = analyze_snapshot(snap, today)
        check(len(bn.due_today) == 1 and len(bn.overdue) == 1 and bn.overdue[0][1] == 5 and len(bn.untidy) == 1, "анализ узких мест на произвольных колонках")
        post_md, numbered = render_morning_post(snap, today)
        check(len(numbered) == 3 and "PRJ-4" not in post_md
              and "__👤 Иван__" in post_md and "__👤 Мария__" in post_md
              and post_md.count("Написать документацию") == 1,
              "утренний фокус сгруппирован по людям без дублей карточек и без бэклога")
        ops = parse_numbered_reply("закрой 1; 2 — 15.12; 3 — Мария", numbered, today)
        check(len(ops) == 3 and ops[0]["op"] == "complete" and ops[1]["op"] == "set_deadline" and ops[2]["op"] == "assign", "разбор ответа по номерам утреннего поста")

        # 6. Парсер просьб Zoom и вырезка приватности Fireflies
        now_dt = datetime(2026, 12, 10, 11, 0, tzinfo=ZoneInfo("Europe/Moscow"))
        check(zoom.wants_zoom("Сириус, создай зум сейчас на полчаса про демо"), "распознавание просьбы создать Zoom")
        zp = zoom.parse_zoom_request("Сириус, создай зум завтра в 15:30 на полчаса про релиз", now_dt)
        check(zp["duration"] == 30 and zp["start"].hour == 15 and zp["start"].minute == 30, "разбор даты и длительности Zoom")

        sents = [
            {"speaker_name": "Алексей", "text": "Обсуждаем задачи спринта", "start_time": 10, "end_time": 20},
            {"speaker_name": "Мария", "text": "Секретный разговор про оклады", "start_time": 500, "end_time": 540},
            {"speaker_name": "Алексей", "text": "Сириус, вырежи последние 5 минут, это не для протокола", "start_time": 550, "end_time": 560},
        ]
        cleaned_tr, spks = fireflies.format_sentences(sents)
        check("оклады" not in cleaned_tr and "задачи спринта" in cleaned_tr, "вырезка последних N минут из стенограммы созвона")

        # 7. Rich Messages: компактный заголовок и пустые строки между пунктами
        if rich.AVAILABLE:
            rm_parts = rich.build_parts("**Короткий заголовок**\n\n▪ Первый пункт\n▪ Второй пункт\n\nИтоговый абзац.")
            rm_blocks = rm_parts[0].blocks if rm_parts else []
            rm_heads = [b for b in rm_blocks if getattr(b, "size", None) is not None]
            rm_spacers = [b for b in rm_blocks if getattr(b, "text", None) == rich.SPACER]
            check(len(rm_parts) == 1 and rm_heads and rm_heads[0].size == 4 and len(rm_spacers) == 2,
                  "Rich-ответы: компактный заголовок 4-го уровня и пустые строки между пунктами")

        # 8. Активные проектные чаты: синк дел, утренний разбор, ответы и эскалации
        import asyncio
        import json
        from types import SimpleNamespace as _S
        from sirius import project_items as pi_mod, project_live, projects as projects_mod

        st_p = store_mod.Store(root / "var" / "proj.sqlite3")
        m_p = modes.Modes(st_p, owner_id=777)
        m_p.bootstrap({})
        tz = ZoneInfo("Europe/Moscow")
        proj_cid = -100777888
        curator_uid = 55501
        owner_uid = 777
        st_p.register_chat(proj_cid, "Внут_AlphaClient_Проект", status="active")
        st_p.touch_person(curator_uid, "maria_lead", "Мария", private_ok=True)
        st_p.touch_person(55502, "ivan_dev", "Иван", private_ok=True)
        projects_mod.register_project(
            st_p, proj_cid, "Внут_AlphaClient_Проект", code="alphaclient",
            mode=projects_mod.ACTIVE, curators=["Мария"], owner_copy=True,
        )
        st_p.save_message(proj_cid, 101, curator_uid, "Мария", "maria_lead",
                          "Тексты готовит Иван, дедлайн 07.12. Отчёт клиенту 08.12.", index_memory=True)

        class _FakeLLM:
            available = True
            def __init__(self, resps): self.resps, self.calls = list(resps), 0
            async def run(self, prompt, **kw):
                self.calls += 1
                return self.resps.pop(0) if self.resps else "{}"

        class _FakeOut:
            def __init__(self):
                self.modes = m_p
                self.sent = []
                self.markups = []
                self._mid = 400
            def to(self, feat):
                parent = self
                class _Sc:
                    async def deliver_markdown(self, cid, md, **kw):
                        parent._mid += 1
                        parent.sent.append(("md", cid, md))
                        parent.markups.append(None)
                        return _S(message_id=parent._mid)
                    async def send_md(self, cid, md, **kw):
                        return await self.deliver_markdown(cid, md, **kw)
                    async def send(self, cid, txt, **kw):
                        parent._mid += 1
                        parent.sent.append(("send", cid, txt))
                        parent.markups.append(kw.get("reply_markup"))
                        return _S(message_id=parent._mid)
                    async def reply(self, msg, txt, **kw):
                        parent._mid += 1
                        parent.sent.append(("reply", msg.chat.id, txt))
                        parent.markups.append(kw.get("reply_markup"))
                        return _S(message_id=parent._mid)
                return _Sc()

        f_llm = _FakeLLM([json.dumps({
            "create": [
                {"title": "Подготовить тексты", "owner": "Иван", "due": "2026-12-04", "waiting_for": None, "msg_id": 101},
                {"title": "Отчёт клиенту", "owner": "Мария", "due": "2026-12-08", "waiting_for": None, "msg_id": 101},
            ], "update": [], "close": [],
        }, ensure_ascii=False)])
        f_out = _FakeOut()
        res_m = asyncio.run(project_live.tick_all(
            st_p, f_out, owner_uid, datetime(2026, 12, 4, 9, 30, tzinfo=tz), tz, llm=f_llm,
        ))
        p_items = pi_mod.ProjectItems(st_p).list("alphaclient", status="open")
        check(len(p_items) == 2 and len(res_m) == 1 and "@ivan_dev" in f_out.sent[0][2],
              "публичный Сириус: автосинк дел из чата и утренний разбор в 09:30")

        # Ответ на утренний разбор обновляет дело с понятным текстом
        card_mid = int(res_m[0].split(":")[-1])
        fb_llm = _FakeLLM([json.dumps({
            "update": [{"id": p_items[0]["id"], "due": "2026-12-09", "note": "Иван дописывает, сдвинули срок"}],
            "close": [], "create": [], "reply": "",
        }, ensure_ascii=False)])
        rep_msg = _S(
            chat=_S(id=proj_cid, type="supergroup"),
            from_user=_S(id=curator_uid, is_bot=False, username="maria_lead", first_name="Мария"),
            message_id=105,
            reply_to_message=_S(message_id=card_mid, from_user=_S(id=9999, is_bot=True)),
        )
        ok_fb = asyncio.run(project_live.handle_command_or_feedback(
            st_p, f_out, fb_llm, cfg, rep_msg, "Тексты перенесли на 09.12",
            bot_id=9999, tz=tz, is_owner=False,
        ))
        apply_btn = f_out.markups[-1].inline_keyboard[0][0].callback_data
        check(ok_fb and pi_mod.ProjectItems(st_p).get("alphaclient", p_items[0]["id"])["due"] == "2026-12-04"
              and apply_btn.startswith("plp:apply:") and "срок → до 09.12" in f_out.sent[-1][2],
              "публичный Сириус: ответ на утренний разбор предлагает правку через кнопку «Применить»")
        edited = []
        async def _fake_edit(t, **kw): edited.append(t)
        async def _fake_ans(t="", **kw): pass
        cb_p = _S(data=apply_btn, from_user=rep_msg.from_user,
                  message=_S(chat=_S(id=proj_cid), edit_text=_fake_edit), answer=_fake_ans)
        asyncio.run(project_live.handle_callback(st_p, f_out, cb_p, tz, is_owner=False))
        check(pi_mod.ProjectItems(st_p).get("alphaclient", p_items[0]["id"])["due"] == "2026-12-09"
              and any("Применил:" in t for t in edited),
              "публичный Сириус: после «Применить» дело обновляется и подтверждается")

        # v0.56.1: project_sync (deep_model + 16K), смена title и снятие waiting_for, гибкие роли со словом «ведёт»
        from sirius.llm import LLM as _PubLLM
        _p_llm = _PubLLM("sk-test")
        _m_sync, _tok_sync = _p_llm._pick_model("project_sync", think=True)
        check(_m_sync == _p_llm.deep_model and _tok_sync >= 16384,
              "публичный Сириус: project_sync включает deep_model с бюджетом >= 16K")
        pi_mod.ProjectItems(st_p).update("alphaclient", p_items[0]["id"], waiting_for="клиент")
        pi_mod.ProjectItems(st_p).update("alphaclient", p_items[0]["id"], title="Получить ОС клиента по текстам", waiting_for=None)
        _upd_p = pi_mod.ProjectItems(st_p).get("alphaclient", p_items[0]["id"])
        check(_upd_p["title"] == "Получить ОС клиента по текстам" and _upd_p["waiting_for"] is None,
              "публичный Сириус: ProjectItems.update поддерживает title и снятие waiting_for")
        roles_msg = _S(chat=_S(id=proj_cid, type="supergroup"), from_user=rep_msg.from_user, message_id=109, reply_to_message=None)
        ok_r_pub = asyncio.run(project_live.handle_command_or_feedback(
            st_p, f_out, f_llm, cfg, roles_msg, "роли: Иван ведёт клиента, Мария — куратор",
            bot_id=9999, tz=tz, is_owner=False,
        ))
        check(ok_r_pub and "Иван ведёт клиента" in projects_mod.get_project_roles(st_p, "alphaclient"),
              "публичный Сириус: команда «роли: …» со словом «ведёт» сохраняет roles_note без перехвата парсером")

        # Эскалация куратору в 11:00 + дубль владельцу (будущий срок не эскалируется раньше времени)
        with st_p._lock, st_p.db:
            st_p.db.execute("UPDATE project_items SET last_movement=? WHERE id=?",
                            ("2026-12-01T09:00:00+00:00", p_items[1]["id"]))
        f_out.sent.clear()
        esc_early = asyncio.run(project_live.tick_all(
            st_p, f_out, owner_uid, datetime(2026, 12, 4, 11, 0, tzinfo=tz), tz,
        ))
        check(esc_early == [], "публичный Сириус: дело с будущим сроком не эскалируется раньше срока")
        with st_p._lock, st_p.db:
            st_p.db.execute("UPDATE project_items SET due='2026-12-03' WHERE id=?", (p_items[1]["id"],))
        esc_r = asyncio.run(project_live.tick_all(
            st_p, f_out, owner_uid, datetime(2026, 12, 4, 11, 0, tzinfo=tz), tz,
        ))
        sent_cids = [c for _, c, _ in f_out.sent]
        check(esc_r == ["alphaclient:escalate:Мария"] and curator_uid in sent_cids and owner_uid in sent_cids,
              "публичный Сириус: эскалация в 11:00 куратору и копия владельцу")

        # 11. Регрессионный тест: Store.list_chats() и Brain._is_chat_status_question (route='chat')
        chats_list = st_p.list_chats()
        check(isinstance(chats_list, list) and len(chats_list) >= 1,
              "Store.list_chats() возвращает список подключённых чатов")
        from sirius import answer as answer_mod
        brain_test = answer_mod.Brain(cfg, st_p, _FakeLLM([]), wm, None, None)
        check(brain_test._is_chat_status_question("А чего тебе не хватает для того, чтобы начать?") is False,
              "Brain._is_chat_status_question не падает на свободном вопросе владельца")
        check(brain_test._is_chat_status_question("Что сейчас происходит в чате Проект Альфа?") is True,
              "Brain._is_chat_status_question распознаёт вопрос по подключённому чату")

        # 12. Самосознание и гид онбординга: вопросы новичка о чатах, старте и настройке (вкл. ошибки STT)
        for q_ok in (
            "А чего тебе не хватает для того, чтобы начать?",
            "Чего тебя не хватает для старта расскажи",
            "А к чату какому нибудь тебя подключить нужно",
            "Сириус что нам надо для того чтобы начать работать чего не хватает",
            "Сириус что надо для того чтобы начать с тобой работать",
            "Как тебя подключить к чату команды?",
            "Как перенести тебя на VPS?",
        ):
            check(brain_test._is_self_onboarding_question(q_ok) is True,
                  f"гид онбординга перехватывает: {q_ok[:45]}")
        check(brain_test._is_self_onboarding_question("Что мы решили по клиенту Альфа на прошлой неделе?") is False,
              "гид онбординга не перехватывает рабочие вопросы по памяти команды")

        # При 0 чатах _owner_self_status и _owner_chats_snapshot честно говорят про 0 чатов и инструкцию
        empty_st = store_mod.Store(Path(tmp) / "empty.sqlite3")
        empty_brain = answer_mod.Brain(cfg, empty_st, _FakeLLM([]), wm, None, None)
        status_zero = empty_brain._owner_self_status()
        snap_zero = empty_brain._owner_chats_snapshot()
        check("Подключённых рабочих чатов: 0" in status_zero and "Group Privacy" in status_zero,
              "паспорт состояния при 0 чатах явно подсказывает добавить бота в чат и выключить Group Privacy")
        check("Подключённых групповых чатов сейчас: 0" in snap_zero,
              "_owner_chats_snapshot при 0 чатах возвращает справку, а не пустую строку")
        empty_st.close()

        # 13. Устойчивость LLM к http.client.IncompleteRead (полный partial + ретрай на обрывке)
        import http.client
        import urllib.request as _ur
        from sirius import llm as llm_mod

        valid_payload = json.dumps({
            "choices": [{"message": {"content": "Ответ из partial"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }).encode("utf-8")

        class _FakeResp:
            def __init__(self, data: bytes | None = None, err: Exception | None = None):
                self._data = data
                self._err = err
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def read(self):
                if self._err:
                    raise self._err
                return self._data

        orig_urlopen = _ur.urlopen
        try:
            llm_inst = llm_mod.LLM("test-key", store=st_p)
            # А: IncompleteRead с валидным JSON в partial — ответ восстанавливается мгновенно
            _ur.urlopen = lambda req, timeout=30: _FakeResp(err=http.client.IncompleteRead(valid_payload))
            txt_p, _ = llm_inst._sync_call("hi", "deepseek-chat", 100, 10)
            check(txt_p == "Ответ из partial", "LLM восстанавливает полный JSON из IncompleteRead.partial")

            # Б: IncompleteRead с обрывком на 1-й попытке → успешный ретрай на 2-й
            calls = {"n": 0}
            def _flaky(req, timeout=30):
                calls["n"] += 1
                if calls["n"] == 1:
                    return _FakeResp(err=http.client.IncompleteRead(b'{"choices": ['))
                return _FakeResp(data=valid_payload)
            _ur.urlopen = _flaky
            txt_r, _ = llm_inst._sync_call("hi", "deepseek-chat", 100, 10)
            check(txt_r == "Ответ из partial" and calls["n"] == 2,
                  "LLM автоматически повторяет запрос после обрыва IncompleteRead")
        finally:
            _ur.urlopen = orig_urlopen
        st_p.close()

        # 14. Напоминания в чатах и личке (строго по календарю, @username, кнопки, перенос)
        import asyncio as _aio
        from types import SimpleNamespace as _NS
        from zoneinfo import ZoneInfo as _ZI
        from sirius import modes as _modes, outbox as _outbox, reminders as _rem

        async def _test_reminders():
            st_r = store_mod.Store(Path(tmp) / "rem.sqlite3")
            mt_r = _modes.Modes(st_r, owner_id=9001)
            sent_log: list[dict] = []
            edit_log: list[dict] = []
            mid_box = [100]

            class _FakeRemBot:
                async def send_message(self, chat_id, text, **kw):
                    mid_box[0] += 1
                    rec = {"chat_id": chat_id, "text": text, "message_id": mid_box[0], **kw}
                    sent_log.append(rec)
                    return _NS(message_id=mid_box[0], chat=_NS(id=chat_id), text=text, html_text=text)

                async def edit_message_text(self, text, chat_id=None, message_id=None, **kw):
                    edit_log.append({"chat_id": chat_id, "message_id": message_id, "text": text, **kw})
                    return _NS(message_id=message_id, chat=_NS(id=chat_id), text=text)

            out_r = _outbox.Outbox(_FakeRemBot(), st_r, mt_r)
            tz_r = _ZI("Europe/Moscow")
            chat_g = -100555666
            st_r.register_chat(chat_g, "Проект Альфа", "active")
            st_r.touch_person(2001, "alex_dev", "Алексей", private_ok=True)
            now_f = datetime(2026, 12, 4, 10, 20, tzinfo=tz_r)

            msg_g = _NS(
                chat=_NS(id=chat_g, type="supergroup", title="Проект Альфа"),
                from_user=_NS(id=2001, first_name="Алексей", last_name="", username="alex_dev", is_bot=False),
                text="Напоминай каждый понедельник в 10:00 проверять отчёт",
                message_id=55,
                reply_to_message=None,
            )
            ok_h = await _rem.try_handle(st_r, out_r, None, msg_g, msg_g.text, owner_id=9001, tz=tz_r, now=now_f)
            check(ok_h is True, "reminders(public): просьба в чате создаёт регулярное напоминание")
            check(_rem.looks_like_reminder("Напомни, о чём мы договорились вчера") is False,
                  "reminders(public): вопрос к памяти не перехватывается")
            rems = st_r.list_reminders(chat_id=chat_g, status="active")
            check(len(rems) == 1 and rems[0]["schedule_kind"] == "weekly" and rems[0]["weekdays"] == [0],
                  "reminders(public): weekly расписание сохранено в БД")

            fired = await _rem.tick_due(st_r, out_r, tz=tz_r, now=datetime(2026, 12, 7, 10, 0, 5, tzinfo=tz_r))
            check(len(fired) == 1 and "@alex_dev" in sent_log[-1]["text"],
                  "reminders(public): тикер доставляет напоминание в чат с @username")
            rem_id = rems[0]["id"]
            cb_tom = _NS(
                id="cb1", data=f"rem:{rem_id}:tomorrow",
                from_user=_NS(id=2001, first_name="Алексей", username="alex_dev", is_bot=False),
                message=_NS(chat=_NS(id=chat_g), message_id=sent_log[-1]["message_id"],
                            text=sent_log[-1]["text"], html_text=sent_log[-1]["text"]),
                answer=lambda *a, **k: _aio.sleep(0),
            )
            await _rem.handle_callback(st_r, out_r, cb_tom, owner_id=9001, tz=tz_r,
                                       now=datetime(2026, 12, 7, 10, 1, tzinfo=tz_r))
            r_after = st_r.get_reminder(rem_id)
            check(r_after["override_run_ts"] is not None
                  and datetime.fromisoformat(r_after["next_run_ts"]).astimezone(tz_r).date().isoformat() == "2026-12-14",
                  "reminders(public): кнопка «На завтра» ставит override без поломки понедельничного графика")
            st_r.close()

        _aio.run(_test_reminders())

        # 15. Универсальные закрытые мини-вики активных проектов (v0.57.0)
        from datetime import timedelta as _td, timezone as _tz_utc
        from sirius import project_items as _pi, project_wiki as _pw, projects as _proj

        async def _test_project_wiki():
            st_w = store_mod.Store(Path(tmp) / "pwiki.sqlite3")
            w_root = Path(tmp) / "pw-vault"
            wm_w = wiki_mod.WikiManager(w_root, store=st_w)
            wm_w.ensure_initialized("ТестКоманда")
            tz_w = _ZI("Europe/Moscow")

            st_w.register_chat(-2001, "Проект Альфа", "active")
            prof_a = _proj.register_project(
                st_w, -2001, "Проект Альфа", code="alpha", mode=_proj.ACTIVE,
                curators=["Анна"], board_card_code="ID-101", board_card_title="Альфа",
            )
            _proj.set_project_roles(st_w, "alpha", "Анна — куратор; Борис — проджект. Пароль: Secret123")
            st_w.register_chat(-2002, "Проект Бета", "active")
            _proj.register_project(st_w, -2002, "Проект Бета", code="beta", mode=_proj.ACTIVE, curators=["Олег"])

            pi_w = _pi.ProjectItems(st_w)
            pi_w.create("alpha", title="Запустить релиз лендинга", owner="Борис", due="2026-12-10",
                        waiting_for="клиент", details="04.12: ждём макет; тел +7 999 111-22-33")
            now_w = datetime(2026, 12, 4, 19, 15, tzinfo=tz_w)
            st_w.save_message(
                -2001, 10, 301, "Борис", "boris_pm",
                "Согласовали бюджет 200К и медиаплан https://docs.google.com/spreadsheets/d/1AbCdEfGhIjKlMnOpQrStUvWxYz0123/edit",
                kind="text", ts=(now_w - _td(hours=2)).astimezone(_tz_utc.utc).isoformat(),
            )

            fake_pw_json = json.dumps({
                "summary": [
                    "Бюджет проекта 200К, релиз лендинга 10 декабря.",
                    "Ссылка на чужой блок [[проекты/beta/index]] и секрет [[закрыто/личное]].",
                ],
                "materials": [{
                    "title": "Медиаплан Альфа",
                    "url": "https://docs.google.com/spreadsheets/d/1AbCdEfGhIjKlMnOpQrStUvWxYz0123/edit",
                    "note": "Актуальная таблица",
                }],
                "questions": ["Ждём макет от клиента (+7 999 888-77-66)."],
                "new_chronicle": [{
                    "date": "2026-12-04",
                    "title": "Согласован бюджет",
                    "detail": "Борис подтвердил бюджет 200К.",
                    "who": "Борис",
                }],
            }, ensure_ascii=False)

            class _FakePWLLM:
                available = True
                async def run(self, prompt, **_kw):
                    return fake_pw_json

            res_w = await _pw.tick_all(st_w, wm_w, tz_w, llm=_FakePWLLM(), now=now_w, commit=True)
            check(res_w["status"] == "updated", "project_wiki(public): tick_all собрал закрытые блоки проектов")
            a_dir = w_root / "проекты" / "alpha"
            for fname in _pw.MANAGED_PAGES:
                check((a_dir / fname).is_file(), f"project_wiki(public): создана страница проекты/alpha/{fname}")

            dec_txt = (a_dir / _pw.DECISIONS).read_text(encoding="utf-8")
            card_txt = (a_dir / _pw.CARD).read_text(encoding="utf-8")
            check("Secret123" not in card_txt and "888-77-66" not in dec_txt,
                  "project_wiki(public): пароли и телефоны вырезаны")
            check("проекты/beta" not in dec_txt and "закрыто/личное" not in dec_txt,
                  "project_wiki(public): стена вырезала ссылки за пределы блока")
            check("https://docs.google.com/spreadsheets/d/1AbCdEfGhIjKlMnOpQrStUvWxYz0123/edit" in dec_txt,
                  "project_wiki(public): безопасная ссылка Google Sheets сохранена")

            # Изоляция от общего индекса и сохранение ручных правок
            wm_w.rebuild_index()
            root_idx = (w_root / "index.md").read_text(encoding="utf-8")
            check("проекты/alpha" not in root_idx and "проекты/beta" not in root_idx,
                  "project_wiki(public): закрытые блоки не попадают в общий index.md")
            (a_dir / _pw.DECISIONS).write_text(dec_txt + "\nРучная заметка владельца по Альфа.\n", encoding="utf-8")
            await _pw.compile_project(st_w, wm_w, prof_a, llm=None, tz=tz_w, now=now_w, commit=False)
            check("Ручная заметка владельца по Альфа." in (a_dir / _pw.DECISIONS).read_text(encoding="utf-8"),
                  "project_wiki(public): ручные правки в Obsidian сохраняются")

            # Чтение в Brain с проверкой стены и антидублирования
            from sirius.config import Config as _Cfg
            cfg_w = _Cfg(tg_bot_token="test", owner_chat_id=9001, team_chat_id=-1000, wiki_dir=w_root)
            brain_w = answer_mod.Brain(cfg_w, st_w, _FakePWLLM(), wm_w, None, None)
            in_chat = brain_w._matching_project_wiki(
                chat_id=-2001, is_private=False, is_owner=False, user=_NS(id=301, username="boris_pm"),
                question="Какой бюджет по Альфа?", project_prof=prof_a,
            )
            check(any("решения-и-история.md" in r for r, _, _ in in_chat)
                  and all("открытые-дела.md" not in r for r, _, _ in in_chat),
                  "project_wiki(public): в чате проекта читаются решения без дубля живых дел")
            stranger_dm = brain_w._matching_project_wiki(
                chat_id=777, is_private=True, is_owner=False, user=_NS(id=777, username="guest"),
                question="Что по Альфа?", project_prof=None,
            )
            check(stranger_dm == [], "project_wiki(public): посторонний в личке не видит чужой блок")
            owner_dm = brain_w._matching_project_wiki(
                chat_id=9001, is_private=True, is_owner=True, user=_NS(id=9001, username="owner"),
                question="Что по Альфа?", project_prof=None,
            )
            check(any("решения-и-история.md" in r for r, _, _ in owner_dm)
                  and any("открытые-дела.md" in r for r, _, _ in owner_dm),
                  "project_wiki(public): владелец в личке видит полную мини-вики проекта")
            st_w.close()

        _aio.run(_test_project_wiki())

        # 16. Умный утренний догон вики и фильтрация закрытых проектных чатов (v0.57.1)
        import ast as _ast
        main_src = (Path(__file__).resolve().parents[1] / "bot" / "main.py").read_text(encoding="utf-8")
        tree_m = _ast.parse(main_src)
        ns_m = {"datetime": datetime, "timedelta": _td}
        for fn_name in ("_open_ingest_chats", "_wiki_catchup_decision"):
            node_fn = next(n for n in tree_m.body if isinstance(n, _ast.FunctionDef) and n.name == fn_name)
            exec(compile(_ast.Module(body=[node_fn], type_ignores=[]), "bot/main.py", "exec"), ns_m)

        st_c = store_mod.Store(Path(tmp) / "catchup_pub.sqlite3")
        tz_c = _ZI("Europe/Moscow")
        from sirius.config import Config as _CfgC
        cfg_c = _CfgC(tg_bot_token="test", owner_chat_id=9001, team_chat_id=-1000)
        st_c.register_chat(-1000, "Команда", "active")
        st_c.register_chat(-2001, "Закрытый проект", "active")
        _proj.register_project(st_c, -2001, "Закрытый проект", code="closed_p", mode=_proj.ACTIVE)

        open_chats = ns_m["_open_ingest_chats"](st_c, cfg_c)
        check([c["chat_id"] for c in open_chats] == [-1000],
              "wiki_catchup(public): закрытые проектные чаты исключены из общего разбора дня")

        # 1) Тихий день (писали только в закрытом проектном чате) -> пропуск
        st_c.save_message(-2001, 1, 10, "А", "a", "Проектное 1", ts=datetime(2026, 12, 4, 12, 0, tzinfo=tz_c).isoformat())
        st_c.save_message(-2001, 2, 10, "А", "a", "Проектное 2", ts=datetime(2026, 12, 4, 13, 0, tzinfo=tz_c).isoformat())
        check(st_c.wiki_ingest_done("2026-12-04") is False, "wiki_catchup(public): wiki_ingest_done=False до события")
        check(ns_m["_wiki_catchup_decision"](st_c, cfg_c, "2026-12-04", tz_c)[0] is None,
              "wiki_catchup(public): тихий день в открытых чатах пропускается")

        # 2) Вчерашний разбор не завершился, днём в открытом чате писали -> missed
        st_c.save_message(-1000, 10, 11, "Б", "b", "Дневное 1", ts=datetime(2026, 12, 4, 11, 0, tzinfo=tz_c).isoformat())
        st_c.save_message(-1000, 11, 11, "Б", "b", "Дневное 2", ts=datetime(2026, 12, 4, 15, 0, tzinfo=tz_c).isoformat())
        check(ns_m["_wiki_catchup_decision"](st_c, cfg_c, "2026-12-04", tz_c) == ("missed", 2),
              "wiki_catchup(public): сорвавшийся вчерашний разбор помечается как missed")

        # 3) Разбор прошёл, после 19:00 тихо -> None
        st_c.log_event("wiki_ingest", "2026-12-04", True, detail="written=1")
        check(st_c.wiki_ingest_done("2026-12-04") is True, "wiki_catchup(public): wiki_ingest_done=True после события")
        check(ns_m["_wiki_catchup_decision"](st_c, cfg_c, "2026-12-04", tz_c)[0] is None,
              "wiki_catchup(public): после успешного разбора и тихого вечера пропуск")

        # 4) Разбор прошёл, но после 19:00 писали -> late
        st_c.save_message(-1000, 20, 11, "Б", "b", "Позднее 1", ts=datetime(2026, 12, 4, 20, 10, tzinfo=tz_c).isoformat())
        st_c.save_message(-1000, 21, 11, "Б", "b", "Позднее 2", ts=datetime(2026, 12, 4, 21, 5, tzinfo=tz_c).isoformat())
        check(ns_m["_wiki_catchup_decision"](st_c, cfg_c, "2026-12-04", tz_c) == ("late", 2),
              "wiki_catchup(public): после успешного разбора и поздних реплик добирается вечер")
        check("id=\"wiki_catchup\"" in main_src, "wiki_catchup(public): задача wiki_catchup зарегистрирована в планировщике")
        st_c.close()

        # 17. HTML-отчёты закрытых мини-вики проектов и /ingest projects (v0.58.0)
        from sirius import project_wiki as _pw2
        quiet_pub = {
            "status": "unchanged",
            "changed": [],
            "projects": [{"code": "alpha", "title": "Альфа", "folder": "проекты/alpha", "status": "unchanged", "changed": []}],
        }
        check(_pw2.format_daily_report(quiet_pub, "2026-12-06", include_unchanged=False) == "",
              "project_wiki_report(public): в тихий день отчёт пустой")
        manual_pub = _pw2.format_daily_report(quiet_pub, "2026-12-06", include_unchanged=True)
        check("Изменений нет" in manual_pub and "Альфа" in manual_pub,
              "project_wiki_report(public): при ручном запуске сообщает, что всё актуально")
        active_pub = {
            "status": "updated",
            "changed": ["проекты/alpha/решения-и-история.md"],
            "projects": [
                {
                    "code": "alpha", "title": "Альфа", "folder": "проекты/alpha",
                    "status": "updated", "created": True,
                    "changed": ["проекты/alpha/решения-и-история.md", "проекты/alpha/index.md"],
                    "labels": ["карточка и роли", "решения и история"],
                },
                {"code": "beta", "title": "Бета", "status": "error: RuntimeError", "error": "сбой", "changed": []},
            ],
        }
        rep_pub = _pw2.format_daily_report(active_pub, "2026-12-06")
        check("<b>🔒 Вики проектов · 06.12.2026</b>" in rep_pub
              and "🆕 <b>Альфа</b> · <code>проекты/alpha</code>" in rep_pub
              and "↳ решения и история" in rep_pub
              and "index.md" not in rep_pub
              and "<b>⚠️ Нужна проверка</b>" in rep_pub and "Бета" in rep_pub,
              "project_wiki_report(public): удобный HTML-формат с проектами и ошибками")
        boot_pub = _pw2.format_bootstrap_report(active_pub["projects"][0], "2026-12-06")
        check("<b>🔒 Создана закрытая вики проекта</b>" in boot_pub and "Альфа" in boot_pub,
              "project_wiki_report(public): квитанция первичной сборки проекта")
        check('id="project_wiki_daily", misfire_grace_time=3600' in main_src,
              "project_wiki_report(public): misfire_grace_time=3600 у project_wiki_daily")
        check('"projects", "project", "проекты", "закрытые"' in main_src,
              "project_wiki_report(public): поддержан /ingest projects")

        # 18. Согласованность разбора проектов и напоминаний (v0.59.0)
        from datetime import timezone
        from types import SimpleNamespace
        from sirius import project_items as _pi59, project_live as _pl59, reminders as _rem59
        st_59 = store_mod.Store(Path(tmp) / "v059.sqlite3")
        tz_59 = _ZI("Europe/Moscow")
        cid_59 = -10059001
        st_59.register_chat(cid_59, "Проект Альфа", "active")
        st_59.touch_person(501, "olga_lead", "Ольга", private_ok=True)
        st_59.touch_person(502, "ivan_dev", "Иван", private_ok=True)
        st_59.touch_person(503, "maria_an", "Мария", private_ok=True)
        prof_59 = _proj.register_project(
            st_59, cid_59, "Проект Альфа", code="alpha59", mode=_proj.ACTIVE, curators=["Ольга"],
        )
        items_59 = _pi59.ProjectItems(st_59)
        mv_59 = datetime(2026, 12, 4, 9, 0, tzinfo=tz_59).isoformat()
        it_59 = items_59.create("alpha59", title="Собрать сводный отчёт", owner="Мария", opened_on=date(2026, 12, 4), movement_ts=mv_59)
        it_59b = items_59.create("alpha59", title="Проверить бюджет кампании", owner="Иван", opened_on=date(2026, 12, 4), movement_ts=mv_59)

        # 18.1 is_feedback_reply + приоритет в bot/main.py
        st_59.kv_set(f"project_live:context:{cid_59}:777", json.dumps({"project": "alpha59", "pairs": [[it_59["id"], 1]]}))
        fake_rep = SimpleNamespace(
            chat=SimpleNamespace(id=cid_59, type="supergroup"),
            reply_to_message=SimpleNamespace(message_id=777, from_user=SimpleNamespace(id=999, is_bot=True)),
        )
        fake_other = SimpleNamespace(
            chat=SimpleNamespace(id=cid_59, type="supergroup"),
            reply_to_message=SimpleNamespace(message_id=888, from_user=SimpleNamespace(id=999, is_bot=True)),
        )
        check(_pl59.is_feedback_reply(st_59, fake_rep, 999) is True
              and _pl59.is_feedback_reply(st_59, fake_other, 999) is False,
              "v0.59.0(public): is_feedback_reply отличает Reply на разбор от чужих сообщений")
        check("is_feedback_reply" in main_src and "deferred_reminder" in main_src,
              "v0.59.0(public): приоритет ответа на разбор подключён в bot/main.py")

        # 18.2 snooze_until скрывает дело до даты и возвращает в указанный день
        _pl59.set_item_snooze(st_59, "alpha59", it_59["id"], date(2026, 12, 9))
        md_tue, pairs_tue = _pl59.render_morning_markdown(st_59, prof_59, date(2026, 12, 8), tz_59)
        md_wed, pairs_wed = _pl59.render_morning_markdown(st_59, prof_59, date(2026, 12, 9), tz_59)
        check(md_tue and it_59["id"] not in [p[0] for p in pairs_tue] and "на паузе: 1" in md_tue,
              "v0.59.0(public): snooze_until скрывает дело из утреннего разбора до даты")
        check(md_wed and it_59["id"] in [p[0] for p in pairs_wed],
              "v0.59.0(public): в день возврата дело снова попадает в утренний разбор")

        # 18.3 Проверка присутствия ответственного в чате (отсутствующий → куратор с пометкой)
        async def _check_59():
            async def _mem(cid, uid):
                return uid != 503  # Марии нет в чате

            absent = await _pl59._detect_absent_members(
                st_59, prof_59, items_59.list("alpha59", status="open"), is_member_fn=_mem,
            )
            check(absent == {"Мария"}, f"v0.59.0(public): _detect_absent_members: {absent}")
            md_abs, _ = _pl59.render_morning_markdown(st_59, prof_59, date(2026, 12, 9), tz_59, absent_members=absent)
            check(md_abs and "@maria_an" not in md_abs and "@olga_lead" in md_abs
                  and "исполнителя (Мария) нет в этом чате" in md_abs,
                  "v0.59.0(public): отсутствующий участник не тегается, пункт уходит куратору")

            # 18.4 Защита запасного парсера напоминаний + честный статус-ответ
            sent_59: list[tuple[str, object]] = []

            class _Out59:
                modes = SimpleNamespace(get=lambda f: "on")

                def to(self, feat):
                    class _Ch:
                        async def reply(self, msg, text, **kw):
                            sent_59.append((text, kw.get("reply_markup")))
                            return SimpleNamespace(message_id=300 + len(sent_59))
                    return _Ch()

            class _BadLLM59:
                available = True

                async def run(self, prompt, **kw):
                    raise RuntimeError("timeout")

            now_59 = datetime(2026, 12, 7, 9, 44, tzinfo=tz_59)
            m_comp = SimpleNamespace(
                chat=SimpleNamespace(id=cid_59, type="supergroup", title="Проект Альфа"),
                from_user=SimpleNamespace(id=501, first_name="Ольга", last_name="", username="olga_lead", is_bot=False),
                message_id=401, reply_to_message=None,
            )
            comp_txt = (
                "Марии нет в этом чате, срок до конца недели, каждый день не нужно напоминать по ней, "
                "в следующий раз напомни в среду. По бюджету сегодня посмотрю. Статьи ещё не прислали, тегай Ивана"
            )
            ok_c = await _rem59.try_handle(st_59, _Out59(), _BadLLM59(), m_comp, comp_txt, owner_id=9001, tz=tz_59, now=now_59)
            check(ok_c and not st_59.list_reminders(chat_id=cid_59, status="active")
                  and "Не уверен" in sent_59[-1][0],
                  "v0.59.0(public): при сбое LLM на составном ответе с отрицанием будильник не создаётся")

            rem_ok = st_59.add_reminder(
                chat_id=cid_59, source_chat_id=cid_59, author_id=501, author_name="Ольга",
                target_id=501, target_name="Ольга", target_username="olga_lead",
                text="проверить отчёт", schedule_kind="once", weekdays=[], day_of_month=None,
                time_hm="11:00",
                next_run_ts=datetime(2026, 12, 9, 11, 0, tzinfo=tz_59).astimezone(timezone.utc).isoformat(),
            )
            st_59.append_reminder_msg(rem_ok["id"], cid_59, 405)
            m_q59 = SimpleNamespace(
                chat=SimpleNamespace(id=cid_59, type="supergroup", title="Проект Альфа"),
                from_user=SimpleNamespace(id=501, first_name="Ольга", last_name="", username="olga_lead", is_bot=False),
                message_id=406, reply_to_message=SimpleNamespace(message_id=405),
            )
            ok_q59 = await _rem59.try_handle(
                st_59, _Out59(), None, m_q59, "что ты будешь напоминать в 10:00?",
                owner_id=9001, tz=tz_59, now=now_59,
            )
            check(ok_q59 and "сейчас активно" in sent_59[-1][0] and sent_59[-1][1] is not None
                  and st_59.get_reminder(rem_ok["id"])["time_hm"] == "11:00",
                  "v0.59.0(public): реплай-вопрос на напоминание отдаёт честный статус + кнопки и не переносит время")
            check("АКТИВНЫЕ НАПОМИНАНИЯ В ЭТОМ ЧАТЕ" in _pl59._format_reminders_block(st_59, cid_59, tz_59),
                  "v0.59.0(public): _format_reminders_block передаёт активные напоминания в контекст синка")

        asyncio.run(_check_59())
        st_59.close()

        # 19. Спокойный тон разбора, стриминг по доске, полная доска до 100 карточек и антидубль (v0.62.0)
        from sirius import __version__ as _ver62, answer as _ans62, modes as _m62, outbox as _ob62
        from sirius.boards.base import BoardColumn as _BC62, BoardSnapshot as _BS62, TaskItem as _TI62
        from sirius.boards.none import NullBoardAdapter as _NB62

        check(_ver62 == "0.63.3", f"v0.63.3(public): версия __version__ == 0.63.3 (получено {_ver62})")

        # 19.1 Спокойный тон в день срока и при просрочке
        q_due_today = _pl59._item_question(
            {"due": "2026-12-08", "last_movement": "2026-12-08T08:00:00+00:00"}, date(2026, 12, 8), tz_59
        )
        q_overdue = _pl59._item_question(
            {"due": "2026-12-05", "last_movement": "2026-12-07T08:00:00+00:00"}, date(2026, 12, 8), tz_59
        )
        check("сегодня срок" in q_due_today and "Что уже готово" not in q_due_today,
              f"v0.62.0(public): спокойный тон в день срока без «Что уже готово?» ({q_due_today})")
        check("срок прошёл 05.12" in q_overdue and "Как продвигается?" in q_overdue
              and "Что уже готово" not in q_overdue,
              f"v0.62.0(public): мягкий вопрос на просрочке ({q_overdue})")

        # 19.2 Очистка ACTIONS при живом стриме и расширенный хинт доски
        check(_ans62._strip_actions_preview("Готов поставить срок.\n\nACTIONS: [{\"op\":\"set_deadline\"}]")
              == "Готов поставить срок.",
              "v0.62.0(public): _strip_actions_preview вырезает полный блок ACTIONS")
        check(_ans62._strip_actions_preview("Готов закрыть задачу.\nACTIONS") == "Готов закрыть задачу.",
              "v0.62.0(public): _strip_actions_preview вырезает незавершённый хвост ACTIONS во время стрима")
        check(bool(_ans62._BOARD_HINT_RE.search("Что по 9-й цели?"))
              and bool(_ans62._BOARD_HINT_RE.search("Что по задаче с релизом?"))
              and bool(_ans62._BOARD_HINT_RE.search("Что в бэклоге?"))
              and not bool(_ans62._BOARD_HINT_RE.search("Что мы решили в понедельник на созвоне?")),
              "v0.62.0(public): _BOARD_HINT_RE ловит цели/задачи/бэклог и не путает «понедельник»")
        check(bool(_ans62._DEEP_RE.search("подумай глубже над сроками"))
              and bool(_ans62._LIST_RE.search("дай полный список задач")),
              "v0.62.0(public): детекторы глубокого ответа и полного перечня для qa:board")

        # 19.3 Полная доска до 100 карточек и защита обзорных вопросов
        cols_62 = [
            _BC62(
                id="c1", title="В работе", kind="work",
                tasks=[
                    _TI62(id=f"t{i}", short_id=f"T-{i}", title=f"Задача номер {i}", column_id="c1", column_title="В работе")
                    for i in range(1, 56)
                ],
            ),
            _BC62(
                id="c2", title="Бэклог", kind="backlog",
                tasks=[
                    _TI62(id=f"b{i}", short_id=f"B-{i}", title=f"Идея {i}", column_id="c2", column_title="Бэклог")
                    for i in range(1, 20)
                ],
            ),
        ]
        snap_62 = _BS62(provider="yougile", board_title="Декабрь", columns=cols_62)
        ctx_full = _NB62().format_context(snap_62, date(2026, 12, 8), query="срез ситуации на доске", terms=["ситуация", "декабрь"])
        check("T-55" in ctx_full and "B-19" in ctx_full,
              "v0.62.0(public): до 100 карточек и на обзорном вопросе доска отдаётся целиком")

        # 19.4 Защита от дублей в outbox (network_error + AnswerStream clean)
        check(_ob62.network_error(TimeoutError("timed out")) is True
              and _ob62.network_error(RuntimeError("TelegramNetworkError: bad gateway")) is True
              and _ob62.network_error(ValueError("can't parse entities")) is False,
              "v0.62.0(public): network_error отличает сетевые сбои от ошибок разметки")

        async def _check_62_stream():
            edits_62: list[str] = []
            sends_62: list[str] = []

            class _FakeBot62:
                async def edit_message_text(self, **kw):
                    edits_62.append(kw["text"])
                    return SimpleNamespace(message_id=10)

                async def send_message(self, **kw):
                    sends_62.append(kw["text"])
                    return SimpleNamespace(message_id=11)

            st_62 = store_mod.Store(Path(tmp) / "v062.sqlite3")
            m_62 = _m62.Modes(st_62, 1)
            ob_62 = _ob62.Outbox(_FakeBot62(), st_62, m_62)
            handle_62 = SimpleNamespace(chat=SimpleNamespace(id=1), message_id=10)
            stream_62 = _ob62.AnswerStream(ob_62, "qa", handle_62, is_group=False, clean=_ans62._strip_actions_preview)
            await stream_62.push("Готов перенести срок.\n\nACTIONS: [{\"op\":\"set_deadline\"}]")
            check(len(edits_62) == 1 and "ACTIONS" not in edits_62[0] and "Готов перенести срок." in edits_62[0],
                  "v0.62.0(public): AnswerStream.push скрывает хвост ACTIONS через clean")

            class _TimeoutBot62:
                async def edit_message_text(self, **kw):
                    raise TimeoutError("request timed out")

                async def send_message(self, **kw):
                    sends_62.append(kw["text"])
                    return SimpleNamespace(message_id=12)

            ob_62_to = _ob62.Outbox(_TimeoutBot62(), st_62, m_62)
            stream_to = _ob62.AnswerStream(ob_62_to, "qa", handle_62, is_group=False)
            raised_to = False
            try:
                await stream_to.finish("Итоговый ответ")
            except TimeoutError:
                raised_to = True
            check(raised_to and len(sends_62) == 0,
                  "v0.62.0(public): при тайм-ауте edit в AnswerStream.finish дубль через send не отправляется")
            st_62.close()

        asyncio.run(_check_62_stream())

        # 20. v0.63.0: формат 2В (3 блока), эскалации 11:00 без дубля сегодня, контекст лички 2ч, Zoom-защита и честная болталка
        from datetime import timedelta as _td63
        from sirius import llm as _llm63, prompts as _pr63, zoom as _zoom63

        # 20.1 Защита автосоздания Zoom от случайного «встреча» в рассказах
        check(not _zoom63.wants_zoom("Поднимем этот вопрос на встрече с клиентом. Встреча будет сегодня, надо сделать задачу."),
              "v0.63.0(public): wants_zoom не срабатывает на рассказ с «встреча» и «сделать» в разных фразах")
        check(not _zoom63.wants_zoom("Мы уже сделали встречу вчера и обсудили всё."),
              "v0.63.0(public): wants_zoom не срабатывает на прошедшее время")
        check(not _zoom63.wants_zoom("Не надо создавать зум на сегодня"),
              "v0.63.0(public): wants_zoom не срабатывает при отрицании")
        check(_zoom63.wants_zoom("Сириус, создай зум сейчас")
              and _zoom63.wants_zoom("Сделай встречу завтра в 15:00")
              and _zoom63.wants_zoom("Нужен зум на 30 минут"),
              "v0.63.0(public): wants_zoom срабатывает на явные просьбы создать Zoom")

        # 20.2 Честная быстрая болталка (потолок 4000) и живые фразы закрытия дел
        llm_test63 = _llm63.LLM("fake-key")
        check(llm_test63._pick_model("chitchat", think=False)[1] >= 4000,
              "v0.63.0(public): потолок токенов chitchat >= 4000")
        check("НИКОГДА не утверждай" in _pr63.CHITCHAT_PROMPT and "НЕ меняешь базу" in _pr63.CHITCHAT_PROMPT,
              "v0.63.0(public): CHITCHAT_PROMPT запрещает врать про закрытие дел и снятие с контроля")
        check(all(bool(_pl59._ACTION_HINT_RE.search(p)) for p in (
            "за пароль не переживай", "сними с контроля эту задачу", "про это не напоминай", "оцениваем в рамках отчёта"
        )), "v0.63.0(public): _ACTION_HINT_RE ловит живые фразы закрытия/снятия с контроля")

        # 20.3 Формат 2В (3 блока: Просрочено / На сегодня / На эту неделю) и эскалация 11:00
        st_63 = store_mod.Store(Path(tmp) / "v063.sqlite3")
        tz_63 = _ZI("Europe/Moscow")
        cid_63 = -10063001
        st_63.register_chat(cid_63, "Проект Дельта", "active")
        st_63.touch_person(601, "olga_cur", "Ольга", private_ok=True)
        st_63.touch_person(602, "ivan_exec", "Иван", private_ok=True)
        st_63.touch_person(603, "maria_exec", "Мария", private_ok=True)
        prof_63 = _proj.register_project(
            st_63, cid_63, "Проект Дельта", code="delta63", mode=_proj.ACTIVE, curators=["Ольга"],
        )
        items_63 = _pi59.ProjectItems(st_63)
        items_63.create("delta63", title="Запустить кампанию", owner="Иван", due=date(2026, 12, 8),
                        opened_on=date(2026, 12, 7), details="Ждём финальный макет",
                        movement_ts=datetime(2026, 12, 7, 10, 0, tzinfo=tz_63).isoformat())
        items_63.create("delta63", title="Получить доступы", owner="Мария", waiting_for="клиент",
                        opened_on=date(2026, 12, 4), movement_ts=datetime(2026, 12, 4, 10, 0, tzinfo=tz_63).isoformat())
        items_63.create("delta63", title="Согласовать условия", owner="Мария", due=date(2026, 12, 9),
                        opened_on=date(2026, 12, 8))
        items_63.create("delta63", title="Объединить дашборды", owner="Ольга", due=date(2026, 12, 11),
                        opened_on=date(2026, 12, 8))
        items_63.create("delta63", title="Свежее вчерашнее дело", owner="Ольга",
                        opened_on=date(2026, 12, 8), movement_ts=datetime(2026, 12, 8, 12, 0, tzinfo=tz_63).isoformat())
        items_63.create("delta63", title="Дальний дедлайн", owner="Ольга", due=date(2026, 12, 18),
                        opened_on=date(2026, 12, 8))

        md_63, _ = _pl59.render_morning_markdown(st_63, prof_63, date(2026, 12, 9), tz_63)
        check(md_63 is not None
              and "**Просрочено**" in md_63 and "**На сегодня**" in md_63 and "**На эту неделю**" in md_63
              and "🔻 Запустить кампанию (@ivan_exec) — срок прошёл 08.12. Как продвигается?" in md_63
              and "🔻 Получить доступы (@maria_exec) — ждём ответ с 04.12. Что говорит клиент?" in md_63
              and "\n·\n" in md_63
              and "🔸 Согласовать условия (@maria_exec)" in md_63
              and "🔸 Объединить дашборды (Ольга, до 11.12)" in md_63
              and "@olga_cur" not in md_63
              and "Свежее вчерашнее дело" not in md_63 and "Дальний дедлайн" not in md_63
              and all("**" not in ln for ln in md_63.splitlines() if ln.startswith(("🔻", "🔸"))),
              f"v0.63.0(public): формат 2В (3 блока, 🔻/🔸, точка, без жирного и шума): {md_63!r}")

        # 20.4 Эскалация 11:00: не дублирует due == today, показывает исполнителя и статус; dm_project_context 2ч
        esc_sent_63: list[tuple[int, str]] = []
        class _Out63:
            modes = SimpleNamespace(get=lambda f: "on")
            def to(self, feat):
                class _Ch:
                    async def send(self, cid, text, **kw):
                        esc_sent_63.append((cid, text))
                        return SimpleNamespace(message_id=9100 + len(esc_sent_63))
                return _Ch()

        asyncio.run(_pl59.tick_all(
            st_63, _Out63(), owner_id=9001,
            now=datetime(2026, 12, 9, 11, 0, tzinfo=tz_63), tz=tz_63, slot_override="escalate",
        ))
        dm_msgs_63 = [txt for cid, txt in esc_sent_63 if cid == 601]
        check(len(dm_msgs_63) == 1
              and "Запустить кампанию (Иван)" in dm_msgs_63[0]
              and "Ждём финальный макет" in dm_msgs_63[0]
              and "Получить доступы (Мария)" in dm_msgs_63[0]
              and "Согласовать условия" not in dm_msgs_63[0],
              f"v0.63.0(public): эскалация 11:00 без due==today и со статусом/исполнителем: {dm_msgs_63}")

        now_63 = datetime.now(timezone.utc)
        check(_pl59.dm_project_context(st_63, 601, reply_msg_id=9101, now=now_63 + _td63(hours=8)) == ("delta63", True)
              and _pl59.dm_project_context(st_63, 601, reply_msg_id=None, now=now_63 + _td63(minutes=25)) == ("delta63", False)
              and _pl59.dm_project_context(st_63, 601, reply_msg_id=None, now=now_63 + _td63(hours=3)) == (None, False),
              "v0.63.0(public): dm_project_context работает всегда по Reply и в окне 2 часа без Reply")
        check(bool(_ans62._EXPLICIT_BOARD_DM_RE.search("что у меня на доске YouGile?"))
              and not bool(_ans62._EXPLICIT_BOARD_DM_RE.search("зачем ты мне это прислал?")),
              "v0.63.0(public): _EXPLICIT_BOARD_DM_RE не перехватывает явные вопросы по общей доске")
        st_63.close()

    # 21. v0.63.2: кликабельные ссылки в Rich Messages + Markdown-ссылки в HTML + маршрут отчётов
    class _FakeRichUrl632:
        type = "url"
        def __init__(self, text, url):
            self.text = text
            self.url = url

    class _FakeRichCode632:
        type = "code"
        def __init__(self, text):
            self.text = text

    orig_url_632 = rich.RichTextUrl
    orig_code_632 = getattr(rich, "RichTextCode", None)
    if orig_url_632 is None:
        rich.RichTextUrl = _FakeRichUrl632
    if orig_code_632 is None:
        rich.RichTextCode = _FakeRichCode632
    try:
        r_bare = rich.inline("Посадка: https://example.org/landing — рабочая.")
        u_bare = [x for x in r_bare if getattr(x, "url", None)]
        check(len(u_bare) == 1 and u_bare[0].url == "https://example.org/landing",
              f"v0.63.2(public): голый URL превращается в RichTextUrl: {r_bare}")
        r_tail = rich.inline("См. (https://example.org/a_(b)).")
        u_tail = [x for x in r_tail if getattr(x, "url", None)]
        check(len(u_tail) == 1 and u_tail[0].url == "https://example.org/a_(b)" and r_tail[-1] == ").",
              f"v0.63.2(public): хвостовая пунктуация и лишняя скобка отделяются от URL: {r_tail}")
        r_code = rich.inline("Код: `https://example.org/raw`")
        check(not any(getattr(x, "url", None) for x in r_code),
              "v0.63.2(public): URL внутри кода не превращается в ссылку")
        r_md = rich.inline("Вот [документация](https://example.org/docs).")
        u_md = [x for x in r_md if getattr(x, "url", None)]
        check(len(u_md) == 1 and u_md[0].url == "https://example.org/docs" and u_md[0].text == "документация",
              f"v0.63.2(public): Markdown-ссылка превращается в RichTextUrl: {r_md}")
    finally:
        rich.RichTextUrl = orig_url_632
        if orig_code_632 is None:
            delattr(rich, "RichTextCode")
    h_md = fmt.to_html("Смотри [документацию **API**](https://example.org/a__b__c)!")
    check('<a href="https://example.org/a__b__c">документацию <b>API</b></a>' in h_md and "<u>" not in h_md,
          f"v0.63.2(public): fmt.to_html сохраняет Markdown-ссылку и не портит __ в URL: {h_md}")
    check("результат" in prompts.PREP_PROMPT.lower(),
          "v0.63.2(public): PREP_PROMPT направляет отчёты о результате на доску")

    # 22. v0.65.0: 3-е лицо vs прямое обращение, деэскалация тона, умные эскалации и фильтр обсуждений
    import bot.main as _bot_main65
    for third in (
        "Сириус не заводит задачи после созвона",
        "Сириус вчера прислал странное сообщение",
        "Сириус — это наш ассистент",
        "Сириус сам подхватит",
    ):
        m_hit, _ = _bot_main65._mentioned_bot(third, "testbot", "Сириус")
        check(not m_hit, f"v0.65.0(public): 3-е лицо не считается обращением: {third!r}")
    for direct in (
        "Сириус, что по доске?",
        "Сириус создай зум на 15:00",
        "Сириус на меня стоят задачи?",
        "Привет, Сириус, покажи задачи",
    ):
        m_hit, _ = _bot_main65._mentioned_bot(direct, "testbot", "Сириус")
        check(m_hit, f"v0.65.0(public): прямое обращение работает: {direct!r}")
    from sirius.team_profile import TeamProfile as _TP65
    p65 = prompts.build_persona(_TP65(bot_name="Сириус", team_name="Команда"))
    check("РАЗДРАЖЕНИЕ НА БОТА" in p65 and "не могу её найти" in prompts.PREP_PROMPT,
          "v0.65.0(public): build_persona содержит деэскалацию, а PREP_PROMPT — продолжения в личке")
    check("НЕ ЗАДАЧА (обсуждение в моменте" in _pl59._SYNC_PROMPT,
          "v0.65.0(public): _SYNC_PROMPT содержит фильтр обсуждений в моменте")
    with tempfile.TemporaryDirectory() as d65:
        st_65 = store_mod.Store(Path(d65) / "s65.sqlite3")
        tz_65 = _ZI("Europe/Moscow")
        cid_65 = -10099965
        st_65.register_chat(cid_65, "Проект Гамма", "active")
        st_65.touch_person(651, "elena_lead", "Елена", private_ok=True)
        prof_65 = _proj.register_project(st_65, cid_65, "Проект Гамма", code="gamma65", mode=_proj.ACTIVE, curators=["Елена"])
        items_65 = _pi59.ProjectItems(st_65)
        items_65.create(
            "gamma65", title="Согласовать макет", owner="Олег",
            due=date(2026, 12, 8), waiting_for="клиент",
            opened_on=date(2026, 12, 9),
            movement_ts=datetime(2026, 12, 9, 12, 0, tzinfo=tz_65).isoformat(),
        )
        md_early, _ = _pl59.render_morning_markdown(st_65, prof_65, date(2026, 12, 10), tz_65, include_all=False)
        check(not md_early or "Согласовать макет" not in md_early,
              f"v0.65.0(public): просрочка с ожиданием клиента со вчера не дёргает чат на следующее утро: {md_early!r}")
        md_3d, _ = _pl59.render_morning_markdown(st_65, prof_65, date(2026, 12, 14), tz_65, include_all=False)
        check(md_3d and "Согласовать макет" in md_3d and "Что говорит клиент?" in md_3d,
              f"v0.65.0(public): через 3 р.д. просроченное ожидание клиента спрашивает мягко: {md_3d!r}")
        st_65.close()

    print(f"✅ Пройдено проверок: {passed}, провалено: {failed}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(run_tests())
