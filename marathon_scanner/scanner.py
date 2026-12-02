#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Сканер фор Marathonbet — теннис.

Следит за изменениями фор (геймы + сеты) по странице
  https://www.marathonbet.ru/su/betting/Tennis+-+2398?interval=ALL_TIME
и лайв-теннису, записывает ТОЛЬКО изменения фор в дневные TXT-файлы,
в конце каждого матча показывает результат и подсказывает,
если такие же показатели (смены линии) уже встречались раньше.

Запуск:  python3 scanner.py            — вечный цикл
         python3 scanner.py --once     — один цикл
         python3 scanner.py --cycles 3 — три цикла
         python3 scanner.py --status   — текущее состояние
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from analyzer import Analyzer
from mbapi import MarathonClient
from notifier import ConsoleNotifier, Notifier, TelegramNotifier
from storage import Storage
from tracker import Tracker

DEFAULT_CONFIG = {
    "prematch_url": "https://www.marathonbet.ru/su/betting/Tennis+-+2398?interval=ALL_TIME",
    "live_url": "https://www.marathonbet.ru/su/live/22723",
    "poll_interval_sec": 300,
    "timezone": "Europe/Moscow",
    "data_dir": "data",
    # папка ТАБЛО ПОДСКАЗОК игрового дня (по умолчанию data/подсказки;
    # при раздельном запуске задают «подсказки прематч» / «подсказки лайв»)
    "hints_dir": "",
    # что отслеживать: both (прематч + лайв) | prematch | live
    "track": "both",
    "odds_move_threshold": 0.05,
    "track_odds_moves": True,
    "track_ladder_appear_gone": False,
    "detail_scan": {
        "enabled": True,
        "max_per_cycle": 40,
        "delay_sec": 1.2,
    },
    "results_check_interval_sec": 600,
    "results_give_up_after_hours": 48,
    "keep_finished_days": 14,
    "drop_missing_after_hours": 48,
    "analysis": {
        "min_samples": 3,
        "similar_delta": True,
    },
    "telegram": {
        "enabled": False,
        "bot_token": "",
        "chat_id": "",
    },
    "http_timeout_sec": 30,
    "http_retries": 3,
    "console_colors": True,
    "resulttree_cache_sec": 600,
}


def load_config(path: str) -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            user = json.load(f)
        for k, v in user.items():
            if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                cfg[k].update(v)
            else:
                cfg[k] = v
    return cfg


def build_app(cfg: dict):
    tz = ZoneInfo(cfg.get("timezone", "Europe/Moscow"))
    storage = Storage(cfg.get("data_dir", "data"), tz,
                      hints_dir=str(cfg.get("hints_dir") or "") or None)
    analyzer = Analyzer(
        storage,
        min_samples=cfg.get("analysis", {}).get("min_samples", 3),
        similar_delta=cfg.get("analysis", {}).get("similar_delta", True),
    )
    console = ConsoleNotifier(colors=cfg.get("console_colors", True))
    tg_cfg = cfg.get("telegram", {})
    tg = TelegramNotifier(
        bot_token=tg_cfg.get("bot_token", ""),
        chat_id=str(tg_cfg.get("chat_id", "")),
        enabled=bool(tg_cfg.get("enabled")),
    )
    notifier = Notifier(console, tg)
    tracker = Tracker(storage, analyzer, notifier, cfg)
    client = MarathonClient(cfg)
    return storage, analyzer, notifier, tracker, client, tz


def run_cycle(cfg, storage, analyzer, notifier, tracker, client, tz) -> dict:
    """Один цикл сканирования. Возвращает сводку."""
    t0 = time.time()
    now = datetime.now(tz)
    notifier.info(f"▸ Цикл {now.strftime('%d.%m.%Y %H:%M:%S')} — опрашиваю линию…")

    pre = {}
    live = {}
    track = str(cfg.get("track", "both")).strip().lower()
    if track not in ("prematch", "live", "both"):
        track = "both"
    if track != "live":
        try:
            pre = client.fetch_prematch()
            notifier.info(f"  прематч: {len(pre)} матчей")
        except Exception as e:
            notifier.warn(f"  ! прематч недоступен: {e}")
    if track != "prematch":
        try:
            live = client.fetch_live()
            notifier.info(f"  лайв:    {len(live)} матчей")
        except Exception as e:
            notifier.warn(f"  ! лайв недоступен: {e}")

    changes = tracker.process_listings(pre, live)
    tracker.commit_changes(changes)
    notifier.info(f"  изменений основной форы: {len(changes)}")

    # ---- детальный скан лестниц фор (страницы матчей)
    detail = cfg.get("detail_scan", {})
    ladder_changes = 0
    if detail.get("enabled", True):
        limit = int(detail.get("max_per_cycle", 40))
        delay = float(detail.get("delay_sec", 1.2))
        picks = tracker.pick_for_detail(limit)
        ok = 0
        for st in picks:
            try:
                ladder = client.fetch_event_ladder(st, st.phase == "live")
                chs = tracker.process_ladder(st, ladder)
                tracker.commit_ladder_changes(chs)
                ladder_changes += len(chs)
                st.detail_checked = int(time.time())
                ok += 1
            except Exception as e:
                log = logging.getLogger("scanner")
                log.debug("лестница %s: %s", st.tree_id, e)
            time.sleep(delay)
        notifier.info(f"  лестницы фор проверены: {ok} матчей, изменений: {ladder_changes}")

    # ---- результаты завершившихся матчей
    try:
        resolved = tracker.resolve_results(client)
        if resolved:
            notifier.info(f"  результатов получено: {resolved}")
    except Exception as e:
        notifier.warn(f"  ! результаты недоступны: {e}")

    # ---- ТАБЛО ПОДСКАЗОК игрового дня (папка «подсказки …»)
    # перезаписывается каждый цикл: только матчи, которые идут сейчас
    # или стартуют сегодня, — с конкретной подсказкой ≥65% / ≤35%
    try:
        board = tracker.hints_board()
        storage.save_hints_board(board)
        if board.get("total"):
            notifier.info(f"  табло подсказок: {board['total']} матчей игрового дня, "
                          f"с конкретной подсказкой: {board['ready']}")
    except Exception as e:
        notifier.warn(f"  ! табло подсказок: {e}")

    tracker.cleanup()
    tracker.save()
    dt = time.time() - t0
    notifier.info(f"▾ Цикл завершён за {dt:.1f} с; отслеживается матчей: {len(tracker.matches)}")
    return {"prematch": len(pre), "live": len(live), "changes": len(changes),
            "ladder_changes": ladder_changes}


def cmd_status(cfg):
    storage, analyzer, notifier, tracker, client, tz = build_app(cfg)
    by_phase = {}
    for st in tracker.matches.values():
        by_phase[st.phase] = by_phase.get(st.phase, 0) + 1
    print(f"Отслеживается матчей: {len(tracker.matches)} | по статусам: {by_phase}")
    hist = storage.load_history()
    moves = [h for h in hist if h.get("what") in ("line", "main_set")]
    results = [h for h in hist if h.get("type") == "result"]
    print(f"История: {len(moves)} смен линий, {len(results)} результатов")
    today = datetime.now(tz).strftime("%Y-%m-%d")
    import os
    for d in ("изменения_фор", "результаты", "анализ"):
        p = os.path.join(cfg.get("data_dir", "data"), d, f"{today}.txt")
        print(f"{p}: {'есть' if os.path.exists(p) else '—'}")
    hints_dir = cfg.get("hints_dir") or os.path.join(
        cfg.get("data_dir", "data"), "подсказки")
    p = os.path.join(hints_dir, f"{today}.txt")
    print(f"{p}: {'есть' if os.path.exists(p) else '—'}")


def main():
    ap = argparse.ArgumentParser(description="Сканер фор Marathonbet (теннис)")
    ap.add_argument("--config", default="config.json", help="путь к config.json")
    ap.add_argument("--once", action="store_true", help="один цикл и выход")
    ap.add_argument("--cycles", type=int, default=0, help="сколько циклов выполнить")
    ap.add_argument("--status", action="store_true", help="показать состояние и выйти")
    ap.add_argument("--test-telegram", action="store_true", help="тестовое сообщение в Telegram")
    ap.add_argument("--interval", type=int, default=0,
                    help="интервал опроса в секундах (переопределяет конфиг)")
    ap.add_argument("-v", "--verbose", action="store_true", help="подробный лог")
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(name)s: %(message)s")

    cfg_path = args.config
    if not os.path.exists(cfg_path) and os.path.exists(
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")):
        cfg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
    cfg = load_config(cfg_path)
    if args.interval:
        cfg["poll_interval_sec"] = args.interval

    if args.status:
        cmd_status(cfg)
        return 0

    storage, analyzer, notifier, tracker, client, tz = build_app(cfg)

    if args.test_telegram:
        ok = notifier.tg.send_info("✅ Сканер фор Marathonbet: тестовое сообщение — связь установлена")
        print("Telegram: OK" if ok else "Telegram: ОШИБКА (см. лог)")
        return 0 if ok else 1

    interval = int(cfg.get("poll_interval_sec", 300))
    notifier.info("═" * 72)
    notifier.info("  СКАНЕР ФОР MARATHONBET — ТЕННИС — запуск")
    notifier.info(f"  прематч: {cfg.get('prematch_url')}")
    notifier.info(f"  лайв:    {cfg.get('live_url')}")
    track_ru = {"prematch": "только прематч", "live": "только лайв"}.get(
        str(cfg.get("track", "both")).strip().lower(), "прематч + лайв")
    notifier.info(f"  учёт:    {track_ru}")
    notifier.info(f"  интервал: {interval} с | данные: {os.path.abspath(cfg.get('data_dir', 'data'))}"
                  f" | часовой пояс: {cfg.get('timezone')}")
    notifier.info(f"  Telegram: {'включён' if notifier.tg.enabled else 'выключен'}")
    notifier.info("═" * 72)
    if notifier.tg.enabled and not (args.once or args.cycles):
        # в однократных режимах (--once/--cycles: GitHub Actions, планировщики)
        # сообщение о старте не шлём — процесс короткоживущий, был бы спам
        notifier.tg.send_info("🚀 Сканер фор Marathonbet (теннис) запущен.\n"
                              f"Интервал опроса: {interval} с.")

    n = 0
    try:
        while True:
            run_cycle(cfg, storage, analyzer, notifier, tracker, client, tz)
            n += 1
            if args.once or (args.cycles and n >= args.cycles):
                break
            # спим до следующего цикла мелкими порциями (Ctrl+C — быстрый выход)
            for _ in range(interval):
                time.sleep(1)
    except KeyboardInterrupt:
        notifier.info("\nОстановлено пользователем (Ctrl+C). Состояние сохранено.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
