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

    print(f"✅ Пройдено проверок: {passed}, провалено: {failed}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(run_tests())
