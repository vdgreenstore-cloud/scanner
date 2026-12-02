# -*- coding: utf-8 -*-
"""Хранение данных сканера фор Marathonbet.

  data/
    state.json                       — текущее состояние матчей (между циклами)
    history.jsonl                    — машинная история изменений + результаты
                                      (источник для анализатора)
    изменения_фор/2026-11-29.txt    — дневной файл ИЗМЕНЕНИЙ ФОР (только форы)
    результаты/2026-11-29.txt        — дневной файл РЕЗУЛЬТАТОВ матчей
    анализ/2026-11-29.txt            — дневной файл ИТОГОВОГО АНАЛИЗА:
                                      результат матча + исход каждого
                                      движения форы (какая фора выиграла)
    подсказки/2026-11-29.txt         — ТАБЛО ПОДСКАЗОК игрового дня: только
                                      матчи, которые идут сейчас или стартуют
                                      сегодня; перезаписывается каждый цикл
                                      (в прематч- и лайв-режимах каталог
                                      задаётся конфигом hints_dir — напр.
                                      «подсказки прематч» и «подсказки лайв»)
"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime
from typing import Dict, Any, Optional

from model import Change, MatchState

CHANGE_DIR = "изменения_фор"
RESULT_DIR = "результаты"
ANALYSIS_DIR = "анализ"              # итоговый анализ по каждому матчу
HINTS_DIR = "подсказки"               # табло подсказок игрового дня
COLLAPSE_FILE = "collapse.json"   # реестр последних записей (для схлопывания ×N)

WHAT_RU = {
    "line": "СМЕНА ЛИНИИ",
    "odds": "ДВИЖЕНИЕ КЭФА",
    "ladder_odds": "ДВИЖЕНИЕ КЭФА (лестница)",
    "ladder_new": "НОВАЯ ЛИНИЯ В ЛЕСТНИЦЕ",
    "ladder_gone": "ЛИНИЯ УШЛА ИЗ ЛЕСТНИЦЫ",
    "main_set": "СМЕНА ЛИНИИ (сеты)",
}


def _g(v) -> str:
    """Число в короткой строковой форме (для ключей и вывода)."""
    return "—" if v is None else f"{v:g}"


class Storage:
    def __init__(self, data_dir: str, tz, hints_dir: Optional[str] = None):
        self.data_dir = data_dir
        self.tz = tz
        self.changes_dir = os.path.join(data_dir, CHANGE_DIR)
        self.results_dir = os.path.join(data_dir, RESULT_DIR)
        self.analysis_dir = os.path.join(data_dir, ANALYSIS_DIR)
        # табло подсказок игрового дня (по умолчанию — внутри data_dir;
        # для раздельного прематч/лайв запуска задаётся конфигом hints_dir)
        self.hints_dir = hints_dir or os.path.join(data_dir, HINTS_DIR)
        os.makedirs(self.changes_dir, exist_ok=True)
        os.makedirs(self.results_dir, exist_ok=True)
        os.makedirs(self.analysis_dir, exist_ok=True)
        os.makedirs(self.hints_dir, exist_ok=True)
        self.history_path = os.path.join(data_dir, "history.jsonl")
        self.state_path = os.path.join(data_dir, "state.json")
        self.collapse_path = os.path.join(data_dir, COLLAPSE_FILE)
        self._collapse = self._load_collapse()

    # ---------------------------------------------------- схлопывание ×N
    def _load_collapse(self) -> dict:
        try:
            with open(self.collapse_path, encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_collapse(self):
        d = os.path.dirname(self.collapse_path) or "."
        fd, tmp = tempfile.mkstemp(dir=d, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(self._collapse, f, ensure_ascii=False)
        os.replace(tmp, self.collapse_path)

    @staticmethod
    def _collapse_key(change: Change) -> str:
        """Ключ «того же самого» изменения: матч + рынок + те же значения."""
        return "|".join([
            str(change.tree_id or ""), change.what or "", change.kind or "",
            str(change.phase or ""), str(change.side or ""),
            "1" if change.main else "0",
            _g(change.old_line), _g(change.new_line),
            _g(change.old_price), _g(change.new_price),
        ])

    # ------------------------------------------------------------- время
    def day_str(self, ts: int) -> str:
        return datetime.fromtimestamp(ts, self.tz).strftime("%Y-%m-%d")

    def time_str(self, ts: int) -> str:
        return datetime.fromtimestamp(ts, self.tz).strftime("%H:%M:%S")

    def day_ru(self, ts: int) -> str:
        return datetime.fromtimestamp(ts, self.tz).strftime("%d.%m.%Y")

    # ------------------------------------------------------- state.json
    def load_state(self) -> Dict[int, MatchState]:
        if not os.path.exists(self.state_path):
            return {}
        try:
            with open(self.state_path, encoding="utf-8") as f:
                raw = json.load(f)
            return {int(k): MatchState.from_dict(v) for k, v in raw.items()}
        except Exception as e:
            backup = self.state_path + ".corrupt"
            try:
                os.replace(self.state_path, backup)
            except OSError:
                pass
            print(f"[!] state.json повреждён ({e}); сохранена копия {backup}, "
                  "начинаю с чистого состояния")
            return {}

    def save_state(self, matches: Dict[int, MatchState]):
        payload = {str(k): v.to_dict() for k, v in matches.items()}
        d = os.path.dirname(self.state_path) or "."
        fd, tmp = tempfile.mkstemp(dir=d, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        os.replace(tmp, self.state_path)

    # ------------------------------------------------------ history.jsonl
    def append_history(self, record: Dict[str, Any]):
        with open(self.history_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

    def load_history(self) -> list:
        if not os.path.exists(self.history_path):
            return []
        out = []
        with open(self.history_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        return out

    # --------------------------------------------- дневной TXT изменений
    def _write_change_line(self, change: Change, hint_lines: list):
        day = self.day_str(change.ts)
        path = os.path.join(self.changes_dir, f"{day}.txt")
        header_needed = not os.path.exists(path)
        lines = []
        if header_needed:
            lines.append("=" * 78)
            lines.append(f"  ИЗМЕНЕНИЯ ФОР — ТЕННИС (Marathonbet) — {self.day_ru(change.ts)}")
            lines.append("=" * 78)
        t = self.time_str(change.ts)
        what_ru = WHAT_RU.get(change.what, change.what)
        ph_ru = {"prematch": "прематч", "live": "лайв"}.get(change.phase, change.phase)
        start_ru = ""
        if change.start_ts:
            start_ru = datetime.fromtimestamp(change.start_ts, self.tz).strftime("%d.%m %H:%M")
        old_p = f"{change.old_price:g}" if change.old_price is not None else "—"
        new_p = f"{change.new_price:g}" if change.new_price is not None else "—"
        old_l = f"{change.old_line:+g}" if change.old_line is not None else "—"
        new_l = f"{change.new_line:+g}" if change.new_line is not None else "—"
        vs = " — ".join(p.split(",")[0] for p in (change.players or ["?", "?"]))
        lines.append("")
        lines.append(f"[{t}] {what_ru} | ФОРА ({change.kind_ru.lower()}, "
                     f"{ph_ru}{', основная' if change.main else ''})")
        lines.append(f"  Матч: {vs}"
                     + (f"  |  {change.tournament}" if change.tournament else ""))
        ctx = []
        if start_ru:
            ctx.append(f"старт {start_ru} МСК")
        if change.phase == "live" and change.live_score:
            ctx.append(f"счёт {change.live_score}")
        if ctx:
            lines.append("  " + " | ".join(ctx))
        if change.what in ("line", "main_set"):
            lines.append(f"  Фора: {old_l} → {new_l}   (кэф {old_p} → {new_p})")
        elif change.what == "odds":
            lines.append(f"  Линия {old_l}: кэф {old_p} → {new_p}")
        else:
            side_ru = {1: "Ф1", 2: "Ф2", "": ""}.get(change.side, "")
            lines.append(f"  Линия {old_l} {side_ru}: кэф {old_p} → {new_p}")
        for h in hint_lines:
            lines.append("  " + h)
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")

    def _write_collapse_line(self, change: Change, count: int):
        """Компактная строка: то же самое изменение уже записано — схлопываем."""
        day = self.day_str(change.ts)
        path = os.path.join(self.changes_dir, f"{day}.txt")
        t = self.time_str(change.ts)
        what_ru = WHAT_RU.get(change.what, change.what)
        ph_ru = {"prematch": "прематч", "live": "лайв"}.get(change.phase, change.phase)
        vs = " — ".join(p.split(",")[0] for p in (change.players or ["?", "?"]))
        old_l = f"{change.old_line:+g}" if change.old_line is not None else "—"
        new_l = f"{change.new_line:+g}" if change.new_line is not None else "—"
        old_p, new_p = _g(change.old_price), _g(change.new_price)
        line_desc = f"{old_l} → {new_l}" if old_l != new_l else old_l
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"[{t}] ↑ то же изменение (×{count}): {what_ru} | {vs} | "
                    f"ФОРА ({change.kind_ru.lower()}, {ph_ru}): {line_desc} "
                    f"(кэф {old_p} → {new_p})\n")

    def save_change(self, change: Change, hint_lines: Optional[list] = None):
        """Записать изменение форы в дневной TXT и в машинную историю.

        Если точно такое же изменение (матч + рынок + те же значения) уже
        записано в этот день — вместо повторного блока пишется компактная
        строка «↑ то же изменение (×N)».
        """
        hint_lines = hint_lines or []
        key = self._collapse_key(change)
        day = self.day_str(change.ts)
        entry = self._collapse.get(key)
        if entry and entry.get("day") == day:
            entry["count"] = int(entry.get("count", 1)) + 1
            self._write_collapse_line(change, entry["count"])
        else:
            # новое на сегодня изменение — чистим реестр от прошлых дней
            self._collapse = {k: v for k, v in self._collapse.items()
                              if v.get("day") == day}
            self._collapse[key] = {"day": day, "count": 1}
            self._write_change_line(change, hint_lines)
        self._save_collapse()
        rec = change.to_dict()
        rec["hint"] = " ".join(hint_lines) if hint_lines else ""
        self.append_history(rec)

    # --------------------------------------------- дневной TXT результатов
    def save_result(self, st: MatchState, result: Dict[str, Any]) -> list:
        """Записать результат матча в дневной TXT + историю. Возвращает строки."""
        ts = result.get("resolved_ts") or int(__import__("time").time())
        day = self.day_str(ts)
        path = os.path.join(self.results_dir, f"{day}.txt")
        header_needed = not os.path.exists(path)
        lines = []
        if header_needed:
            lines.append("=" * 78)
            lines.append(f"  РЕЗУЛЬТАТЫ МАТЧЕЙ — ТЕННИС (Marathonbet) — {self.day_ru(ts)}")
            lines.append("=" * 78)
        vs = " — ".join(p.split(",")[0] for p in (st.players or ["?", "?"]))
        lines.append("")
        lines.append(f"[{self.time_str(ts)}] МАТЧ ОКОНЧЕН: {vs}"
                     + (f"  |  {st.tournament}" if st.tournament else ""))
        lines.append(f"  Счёт: {result.get('score', '?')}")
        # покрытие финальных фор
        for line_info in result.get("cover", []):
            lines.append("  " + line_info)
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        self.append_history({
            "type": "result", "ts": ts, "tree_id": st.tree_id,
            "players": st.players, "tournament": st.tournament,
            "score": result.get("score", ""),
            "sets": result.get("sets"), "games": result.get("games"),
            "winner": result.get("winner"),
        })
        return lines

    # --------------------------------------------- дневной TXT итогового анализа
    def save_analysis(self, st: MatchState, result: Dict[str, Any],
                      move_lines: Optional[list] = None) -> None:
        """Сохранить ИТОГОВЫЙ АНАЛИЗ по матчу в дневной TXT «анализ/».

        Итоговый результат матча (счёт, победитель, покрытие фор) +
        исход каждого зафиксированного движения форы этого матча
        (какая фора в итоге выиграла — ПОКРЫТА / НЕ ПОКРЫТА / ВОЗВРАТ).
        """
        ts = result.get("resolved_ts") or int(__import__("time").time())
        day = self.day_str(ts)
        path = os.path.join(self.analysis_dir, f"{day}.txt")
        header_needed = not os.path.exists(path)
        lines = []
        if header_needed:
            lines.append("=" * 78)
            lines.append(f"  ИТОГОВЫЙ АНАЛИЗ МАТЧЕЙ — ТЕННИС (Marathonbet) — {self.day_ru(ts)}")
            lines.append("=" * 78)
        vs = " — ".join(p.split(",")[0] for p in (st.players or ["?", "?"]))
        lines.append("")
        lines.append(f"[{self.time_str(ts)}] ИТОГ ПО МАТЧУ: {vs}"
                     + (f"  |  {st.tournament}" if st.tournament else ""))
        lines.append(f"  Результат: {result.get('score', '?')}")
        # кто выиграл и какие форы покрыл финальный счёт
        for line_info in result.get("cover", []):
            lines.append("  " + line_info)
        # исход каждого движения форы, зафиксированного в матче
        if move_lines:
            for ml in move_lines:
                lines.append("  " + ml.strip())
        else:
            lines.append("  Движений форы за матч не зафиксировано")
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")

    # --------------------------------------------- ТАБЛО ПОДСКАЗОК (игровой день)
    def save_hints_board(self, board: Dict[str, Any]) -> str:
        """Перезаписать ТАБЛО ПОДСКАЗОК на сегодня (папка «подсказки …»).

        Это живое табло: файл на текущий день перезаписывается каждый
        цикл и содержит ТОЛЬКО матчи игрового дня — те, что уже идут
        (лайв) или стартуют сегодня. Завершённые и будущие дни на табло
        не попадают; их итоги — в «результаты/» и «анализ/».
        Возвращает путь к записанному файлу.
        """
        ts = int(board.get("ts") or __import__("time").time())
        day = self.day_str(ts)
        path = os.path.join(self.hints_dir, f"{day}.txt")
        head = [
            "=" * 78,
            f"  ПОДСКАЗКИ — {board.get('label', '')} — ТЕННИС (Marathonbet) — "
            f"{self.day_ru(ts)}",
            "  Только матчи игрового дня: идут сейчас или стартуют сегодня",
            f"  Обновлено: {self.day_ru(ts)} {self.time_str(ts)} МСК"
            f" | матчей: {board.get('total', 0)}"
            f" | с конкретной подсказкой: {board.get('ready', 0)}",
            "=" * 78,
        ]
        body_lines = board.get("lines") or []
        body = "\n".join(head + [""] + body_lines).rstrip("\n") + "\n"
        d = self.hints_dir
        fd, tmp = tempfile.mkstemp(dir=d, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(body)
        os.replace(tmp, path)
        return path
