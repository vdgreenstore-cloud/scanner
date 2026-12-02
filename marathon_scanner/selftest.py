#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Офлайн-тест сканера на сохранённых реальных страницах Marathonbet.

Проверяет без интернета:
  1) парсинг листинга прематча (76 матчей, основная фора)
  2) парсинг лайв-листинга (счёт, фора)
  3) парсинг лестницы фор со страницы матча (геймы + сеты)
  4) детекцию изменения форы + запись в дневной TXT
  5) анализатор: «уже было» + подсказки в % + конкретная подсказка
     (какая фора / кэф / игрок выигрывает)
  6) финализацию результата (счёт, покрытие фор) + итоговый
     анализ по матчу в файл «анализ/»
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import mbapi
from analyzer import Analyzer
from model import Change, MatchState, MatchSnapshot, Quote, now_ts
from notifier import ConsoleNotifier, Notifier
from storage import Storage
from tracker import Tracker

FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")
PASS = 0
FAIL = 0


def check(name: str, cond: bool, extra: str = ""):
    global PASS, FAIL
    mark = "OK " if cond else "FAIL"
    print(f"[{mark}] {name}" + (f"  {extra}" if extra else ""))
    if cond:
        PASS += 1
    else:
        FAIL += 1


def main() -> int:
    tz = ZoneInfo("Europe/Moscow")

    # --- 1. листинг прематча
    html = open(os.path.join(FIX, "prematch_listing.html"), encoding="utf-8").read()
    pre = mbapi.parse_listing(html, tz)
    check("прематч: события найдены", len(pre) >= 50, f"{len(pre)} матчей")
    with_quote = [s for s in pre.values() if not s.main_quote.is_empty()]
    check("прематч: есть основная фора", len(with_quote) >= 40, f"{len(with_quote)} с форой")
    q = with_quote[0].main_quote
    check("прематч: фора распарсена (линия+кэф)",
          q.f1_line is not None and q.f1_price is not None
          and q.f2_line is not None and q.f2_price is not None,
          f"Ф1={q.f1_line}@{q.f1_price} Ф2={q.f2_line}@{q.f2_price}")
    some = next(iter(pre.values()))
    check("прематч: игроки есть", len(some.players) == 2, str(some.players[:2]))
    check("прематч: турнир есть", bool(some.tournament.strip()), some.tournament[:50])
    check("прематч: время старта есть",
          sum(1 for s in pre.values() if s.start_ts) >= len(pre) * 0.8)

    # --- 2. лайв-листинг
    lhtml = open(os.path.join(FIX, "live_listing.html"), encoding="utf-8").read()
    live = mbapi.parse_listing(lhtml, tz)
    check("лайв: события найдены", len(live) >= 5, f"{len(live)} матчей")
    check("лайв: основная фора есть у большинства",
          sum(1 for s in live.values() if not s.main_quote.is_empty()) >= len(live) * 0.5,
          f"{sum(1 for s in live.values() if not s.main_quote.is_empty())} из {len(live)};")
    check("лайв: счёт матча есть",
          any(s.live_score for s in live.values()),
          next((s.live_score for s in live.values() if s.live_score), ""))

    # --- 3. лестница фор
    ehtml = open(os.path.join(FIX, "event_page.html"), encoding="utf-8").read()
    ladder = mbapi.parse_event_ladder(ehtml)
    check("лестница: геймы, много линий", len(ladder["games"]) >= 8,
          f"{len(ladder['games'])} линий")
    check("лестница: сеты есть", len(ladder["sets"]) >= 1, str(ladder["sets"]))
    full_cells = [c for c in ladder["games"].values() if c.get("h") and c.get("a")]
    check("лестница: у линий есть оба кэфа", len(full_cells) >= 6, f"{len(full_cells)} полных")
    main_line_in_ladder = any(
        abs(float(k) - with_quote[0].main_quote.f1_line) < 0.01
        for k in ladder["games"]) if with_quote else True
    check("лестница: основная линия матча входит в лестницу", main_line_in_ladder)

    # --- 4-6. конвейер: tracker + storage + analyzer
    tmpdir = tempfile.mkdtemp(prefix="mbtest_")
    storage = Storage(tmpdir, tz)
    analyzer = Analyzer(storage, min_samples=3, similar_delta=True)
    console = ConsoleNotifier(colors=False)
    notifier = Notifier(console, None)
    cfg = {"poll_interval_sec": 300, "odds_move_threshold": 0.05,
           "track_odds_moves": True, "track_ladder_appear_gone": False,
           "detail_scan": {"enabled": False}}
    tracker = Tracker(storage, analyzer, notifier, cfg)

    # первый листинг — все матчи новые
    ch = tracker.process_listings(pre, live)
    check("трекер: новые матчи зарегистрированы, изменений нет",
          len(tracker.matches) == len(pre) + len(live) - len(set(pre) & set(live)) and not ch,
          f"{len(tracker.matches)} матчей")

    # имитируем изменение основной форы у первого матча с форой
    victim_tree = with_quote[0].tree_id
    victim = tracker.matches[victim_tree]
    old_f1 = victim.main_quote.f1_line
    new_snap = MatchSnapshot(
        tree_id=victim_tree, event_id=victim.event_id, players=victim.players,
        tournament=victim.tournament, start_ts=victim.start_ts, live=False,
        event_path=victim.event_path,
        main_quote=Quote(f1_line=old_f1 - 1.0, f1_price=1.92,
                         f2_line=-old_f1 + 1.0 if old_f1 else None,
                         f2_price=1.90, ts=now_ts()))
    pre2 = dict(pre)
    pre2[victim_tree] = new_snap
    ch = tracker.process_listings(pre2, live)
    line_changes = [c for c in ch if c.what == "line"]
    check("трекер: смена основной форы обнаружена", len(line_changes) == 1,
          f"{len(line_changes)} (ожидалась 1)")

    # подсказок нет (история пуста) — записываем и в прошлую дату для анализатора
    tracker.commit_changes(ch)
    changes_txt = os.path.join(tmpdir, "изменения_фор",
                              storage.day_str(now_ts()) + ".txt")
    check("дневной TXT изменений создан", os.path.exists(changes_txt))
    content = open(changes_txt, encoding="utf-8").read()
    check("TXT: содержит смену линии",
          "СМЕНА ЛИНИИ" in content and "→" in content, content[:80].replace("\n", " "))

    # --- 4б. схлопывание одинаковых изменений (×N)
    # то же самое изменение ещё дважды: в дневном файле не должно появиться
    # новых блоков — только компактные строки «↑ то же изменение (×2/×3)»
    first = line_changes[0]
    for extra in (60, 120):
        rep = Change(
            ts=now_ts() + extra, tree_id=first.tree_id, event_id=first.event_id,
            players=first.players, tournament=first.tournament,
            kind=first.kind, what=first.what, phase=first.phase,
            main=first.main, side=first.side,
            old_line=first.old_line, new_line=first.new_line,
            old_price=first.old_price, new_price=first.new_price,
            start_ts=None)
        storage.save_change(rep, [])
    content = open(changes_txt, encoding="utf-8").read()
    check("схлопывание: повторы ×2 и ×3 записаны компактно",
          "×2" in content and "×3" in content,
          "компактные строки есть")
    check("схлопывание: дублей полного блока нет",
          content.count("Матч:") == 1 and content.count("↑ то же изменение") == 2,
          f"полных блоков: {content.count('Матч:')}, компактных: {content.count('↑ то же изменение')}")

    # --- 5. анализатор: сеем историю с результатами
    # похожее движение в прошлом: та же пара линий у другого матча, фора покрыта
    for i in range(5):
        rec = Change(
            ts=now_ts() - 86400 * (i + 1), tree_id=900000 + i, event_id=0,
            players=["Игрок, А", "Игрок, Б"], tournament="Тестовый кубок",
            kind="games", what="line", phase="prematch", main=True,
            old_line=old_f1, new_line=old_f1 - 1.0,
            old_price=1.85, new_price=1.92, start_ts=None)
        storage.append_history(rec.to_dict())
        storage.append_history({
            "type": "result", "ts": now_ts() - 86400 * (i + 1), "tree_id": 900000 + i,
            "players": ["Игрок, А", "Игрок, Б"], "tournament": "Тестовый кубок",
            "score": "2:0 (7:6, 6:4)", "sets": [2, 0], "games": [13, 10],
            "winner": 1})
    analyzer.reload()
    # повтор той же смены у второго матча — для ТОЧНОГО совпадения
    # вручную задаём ему старую линию, равную линии первого матча
    victim2_tree = with_quote[1].tree_id if len(with_quote) > 1 else None
    if victim2_tree:
        v2 = tracker.matches[victim2_tree]
        v2.main_quote = Quote(f1_line=old_f1, f1_price=1.85,
                              f2_line=-old_f1 if old_f1 else None,
                              f2_price=1.95, ts=now_ts())
        snap2 = MatchSnapshot(
            tree_id=victim2_tree, event_id=v2.event_id, players=v2.players,
            tournament=v2.tournament, start_ts=v2.start_ts, live=False,
            event_path=v2.event_path,
            main_quote=Quote(f1_line=old_f1 - 1.0, f1_price=1.95,
                             f2_line=None, f2_price=None, ts=now_ts()))
        pre3 = dict(pre2)  # не откатываем первый матч
        pre3[victim2_tree] = snap2
        ch2 = tracker.process_listings(pre3, live)
        ch2 = [c for c in ch2 if c.what == "line" and c.tree_id == victim2_tree]
        # фора Ф1 = old-1: (13 + old-1) - 10 > 0 при old=5.5 -> покрыта
        analysis = analyzer.analyze_change(ch2[0]) if ch2 else None
        hints = analyzer.hint_lines(analysis, ch2[0] if ch2 else None)
        joined = " ".join(hints)
        check("анализатор: «УЖЕ БЫЛО» найдено",
              analysis is not None and analysis.get("found") and analysis.get("exact"),
              "" if analysis is None else
              f"exact={analysis.get('exact')} pattern={analysis.get('pattern')}")
        check("анализатор: подсказка в % есть",
              "%" in joined and "из 5" in joined, joined[:120])
        check("подсказка: конкретная — фора, игрок, кэф",
              "ПОДСКАЗКА" in joined and "ВЫИГРЫВАЛА" in joined and "кэф ~" in joined,
              next((h for h in hints if "ПОДСКАЗКА" in h), "")[:130])
        tracker.commit_changes(ch2)
        content = open(changes_txt, encoding="utf-8").read()
        check("TXT: подсказка записана в дневной файл",
              "УЖЕ БЫЛО" in content and "%" in content)

    # --- 6. результат матча
    victim_state = tracker.matches[victim_tree]
    victim_state.phase = "awaiting_result"
    victim_state.main_quote = Quote(f1_line=-3.5, f1_price=1.85,
                                    f2_line=2.5, f2_price=1.95, ts=now_ts())
    victim_state.ladder = {"games": {"-3.5": {"h": 1.85, "a": 1.95},
                                     "3.5": {"h": 1.9, "a": 1.9}},
                            "sets": {"-1.5": {"h": 1.9, "a": 1.9}}}
    tracker._finalize(victim_state, "2:0 (7:6, 6:4)")
    check("результат: статус finished", victim_state.phase == "finished")
    check("результат: победитель определён", victim_state.result.get("winner") == 1)
    check("результат: покрытие форы посчитано",
          any("ПОКРЫТА" in c for c in victim_state.result["cover"]),
          "; ".join(victim_state.result["cover"])[:110])
    # Ф2 +2.5 для игрока 2 при геймах 13:10 → 10+2.5-13 < 0 → НЕ ПОКРЫТА
    # (проверяет, что фора Ф2 применяется ко ВТОРОМУ игроку, а не к первому)
    check("результат: фора Ф2 считается от правильного игрока",
          any("для Алькарас" in c and "НЕ ПОКРЫТА" in c
              for c in victim_state.result["cover"]),
          next((c for c in victim_state.result["cover"] if "Алькарас" in c), ""))
    res_txt = os.path.join(tmpdir, "результаты",
                           storage.day_str(now_ts()) + ".txt")
    check("дневной TXT результатов создан и заполнен",
          os.path.exists(res_txt) and "МАТЧ ОКОНЧЕН" in
          open(res_txt, encoding="utf-8").read())

    # --- 7. итоговый анализ по матчу (файл анализ/)
    ana_txt = os.path.join(tmpdir, "анализ", storage.day_str(now_ts()) + ".txt")
    check("анализ: файл итогового анализа создан", os.path.exists(ana_txt))
    ana_content = (open(ana_txt, encoding="utf-8").read()
                   if os.path.exists(ana_txt) else "")
    check("анализ: итог матча — счёт + покрытие фор",
          "ИТОГ ПО МАТЧУ" in ana_content and "2:0 (7:6, 6:4)" in ana_content
          and "ПОКРЫТА" in ana_content, ana_content[:80].replace("\n", " "))
    check("анализ: исход каждого движения форы",
          "Движения форы за матч" in ana_content and "→" in ana_content
          and "новая фора" in ana_content)

    # --- 8. поиск результата по именам игроков (treeId в дереве другие)
    check("результат: имена «листинг ↔ дерево» распознаются",
          mbapi.players_match("Гильен Меса, Альваро", "А.Гильен Меса")
          and mbapi.players_match("Хаита, Стефан-Хориа", "С.Хаита")
          and mbapi.players_match("Гентили, А. / Пьерони, С.", "А.Гентили / С.Пьерони"))
    stub = mbapi.MarathonClient({"http_timeout_sec": 1, "http_retries": 1})
    stub._resulttree_cache = {
        1: {"name": "А.Гильен Меса - С.Хаита", "date": 1000,
            "score": "1:2 (6:1, 3:6, 6:7)"},
        2: {"name": "М.Леонар - Т.Костович", "date": 5000,
            "score": "1:2 (4:6, 6:3, 1:6)"},
    }
    stub._build_resulttree_index()
    found = stub.resulttree_find(["Гильен Меса, Альваро", "Хаита, Стефан-Хориа"])
    check("результат: матч найден в дереве по именам",
          found is not None and "1:2" in (found or {}).get("score", ""),
          "" if not found else f"{found['name']} | {found['score']}")
    swapped = stub.resulttree_find(["Хаита, Стефан-Хориа", "Гильен Меса, Альваро"])
    check("результат: поиск устойчив к перестановке игроков",
          swapped is not None and "1:2" in (swapped or {}).get("score", ""))

    # --- 9. ТАБЛО ПОДСКАЗОК игрового дня (папка «подсказки …»)
    # 3-й матч: движение с НЕуверенной статистикой (2 из 4 = 50%)
    victim3_tree = with_quote[2].tree_id
    v3 = tracker.matches[victim3_tree]
    v3.main_quote = Quote(f1_line=1.5, f1_price=1.90, f2_line=-1.5, f2_price=1.90,
                         ts=now_ts())
    snap3 = MatchSnapshot(
        tree_id=victim3_tree, event_id=v3.event_id, players=v3.players,
        tournament=v3.tournament, start_ts=now_ts() + 5400, live=False,
        event_path=v3.event_path,
        main_quote=Quote(f1_line=2.5, f1_price=1.95, f2_line=-2.5,
                         f2_price=1.95, ts=now_ts()))
    pre4 = dict(pre3)
    pre4[victim3_tree] = snap3
    # история для слабой статистики: смена 1.5 → 2.5, 2 покрыли / 2 нет
    for i in range(4):
        covered = i % 2 == 0
        storage.append_history({
            "ts": now_ts() - 86400 * (i + 1), "tree_id": 910000 + i, "event_id": 0,
            "players": ["Слабый, С", "Соперник, С"], "tournament": "Тестовый кубок",
            "kind": "games", "what": "line", "phase": "prematch", "main": True,
            "old_line": 1.5, "new_line": 2.5, "old_price": 1.90, "new_price": 1.95,
            "side": "", "f2_line": -2.5, "f2_price": 1.95, "start_ts": None})
        storage.append_history({
            "type": "result", "ts": now_ts() - 86400 * (i + 1), "tree_id": 910000 + i,
            "players": ["Слабый, С", "Соперник, С"], "tournament": "Тестовый кубок",
            "score": "2:0 (10:5, 10:5)" if covered else "0:2 (5:10, 5:10)",
            "sets": [2, 0] if covered else [0, 2],
            "games": [20, 10] if covered else [10, 20],
            "winner": 1 if covered else 2})
    analyzer.reload()
    ch3 = [c for c in tracker.process_listings(pre4, live)
           if c.what == "line" and c.tree_id == victim3_tree]
    tracker.commit_changes(ch3)
    # сегодняшний матч без изменений + матч через 3 дня (не сегодняшний)
    v4_tree, v5_tree = with_quote[3].tree_id, with_quote[4].tree_id
    tracker.matches[v4_tree].start_ts = now_ts() + 7200
    tracker.matches[v5_tree].start_ts = now_ts() + 3 * 86400
    v2.start_ts = now_ts() + 3600   # victim2 — сегодняшний, с готовой подсказкой

    board = tracker.hints_board()
    check("табло: в сводке есть все группы матчей",
          board["ready"] == 1 and board["weak"] == 1 and board["plain"] >= 1
          and board["total"] == board["ready"] + board["weak"] + board["plain"],
          f"готовых {board['ready']}, слабых {board['weak']}, "
          f"без изменений {board['plain']} из {board['total']}")
    board_path = storage.save_hints_board(board)
    board_txt = open(board_path, encoding="utf-8").read()
    check("табло: файл создан в папке подсказок",
          os.path.basename(os.path.dirname(board_path)) == "подсказки"
          and os.path.exists(board_path))
    check("табло: конкретная подсказка называет игрока и кэф",
          "С КОНКРЕТНОЙ ПОДСКАЗКОЙ (1)" in board_txt
          and "Бельтран Рубио" in board_txt and "ПОДСКАЗКА" in board_txt
          and "кэф" in board_txt, board_txt[:80].replace("\n", " "))
    check("табло: неуверенная статистика — без подсказки, отдельная секция",
          "ЖДЁМ УВЕРЕННОЙ СТАТИСТИКИ (65% / 35%)" in board_txt
          and "Ганесан" in board_txt and "неуверенная" in board_txt)
    check("табло: матчи без изменений форы — компактным списком",
          "ИЗМЕНЕНИЙ ФОРЫ ПОКА НЕТ" in board_txt and "Андраде да Силва" in board_txt)
    check("табло: завершённый матч не показывается",
          "Коболли" not in board_txt, "матч из «результаты/» на табло не попал")
    check("табло: матчи будущих дней не показываются",
          "Бикнелл" not in board_txt, "старт через 3 дня — вне игрового дня")
    check("табло: лайв-матчи помечены «ИДЁТ»", "ИДЁТ" in board_txt)

    # отдельный каталог подсказок (конфиг hints_dir: «подсказки прематч»)
    custom_dir = os.path.join(tmpdir, "подсказки прематч")
    storage_pm = Storage(os.path.join(tmpdir, "прематч"), tz, hints_dir=custom_dir)
    pm_path = storage_pm.save_hints_board(board)
    check("табло: hints_dir из конфига используется",
          os.path.dirname(pm_path) == custom_dir and os.path.exists(pm_path))

    # пустой игровой день — файл с пометкой, что матчей нет
    tmpdir3 = tempfile.mkdtemp(prefix="mbempty_")
    storage3 = Storage(tmpdir3, tz)
    tracker3 = Tracker(storage3, Analyzer(storage3, min_samples=3,
                                          similar_delta=True),
                       notifier, cfg)
    empty_board = tracker3.hints_board()
    empty_path = storage3.save_hints_board(empty_board)
    empty_txt = open(empty_path, encoding="utf-8").read()
    check("табло: пустой день — файл с пометкой «матчей нет»",
          empty_board["total"] == 0 and "Матчей игрового дня сейчас нет" in empty_txt)

    # --- счёт
    sets, games = mbapi.parse_score("2:1 (6:7, 6:3, 7:5)")
    check("счёт: сеты и геймы", sets == (2, 1) and games == (19, 15), f"{sets} {games}")
    check("счёт: без деталей по геймам", mbapi.parse_score("2:0") == ((2, 0), None))

    print()
    print(f"ИТОГО: OK={PASS} FAIL={FAIL} (данные: {tmpdir})")
    if os.environ.get("KEEP_TEST_DATA") != "1":
        shutil.rmtree(tmpdir, ignore_errors=True)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
