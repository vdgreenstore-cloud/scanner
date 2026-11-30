# -*- coding: utf-8 -*-
"""Анализатор: «уже были такие показатели?» + подсказки по исходам.

Идея (по выбору пользователя): та же смена линии форы
(например -3.5 → -4.5 по геймам) уже встречалась раньше, и мы знаем,
как часто НОВАЯ фора покрывалась. На каждое изменение линии анализатор
ищет в history.jsonl:
  1) точные совпадения  (kind, old_line, new_line, phase)
  2) похожие движения   (kind, направление, величина шага, phase) —
     если точных нет

Подсказка формируется только по завершённым матчам (кэшируется % покрытие).
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from typing import Dict, Any, List, Optional


def _fmt_line(x) -> str:
    return "—" if x is None else f"{x:+g}"


def _norm_line(x) -> Optional[float]:
    """Линии +3.5 и -3.5 — разные форы. Нормализуем: сравниваем по модулю,
    направление учитываем отдельным полем (фаворит/аутсайдер)."""
    try:
        return round(float(x), 3)
    except (TypeError, ValueError):
        return None


class Analyzer:
    def __init__(self, storage, min_samples: int = 3, similar_delta: bool = True):
        self.storage = storage
        self.min_samples = max(1, int(min_samples))
        self.similar_delta = bool(similar_delta)
        self.reload()

    def reload(self):
        """Загрузить историю: изменения линий + результаты матчей."""
        self.line_moves: List[Dict[str, Any]] = []
        results_by_tree: Dict[int, Dict[str, Any]] = {}
        for rec in self.storage.load_history():
            if rec.get("type") == "result":
                results_by_tree[int(rec["tree_id"])] = rec
            elif rec.get("what") in ("line", "main_set"):
                self.line_moves.append(rec)
        self.results_by_tree = results_by_tree
        # индексы: точный ключ и ключ «похожих» движений
        self.exact: Dict[tuple, List[Dict[str, Any]]] = defaultdict(list)
        self.delta: Dict[tuple, List[Dict[str, Any]]] = defaultdict(list)
        for mv in self.line_moves:
            self._index_move(mv)

    def _index_move(self, mv: Dict[str, Any]):
        old_l, new_l = _norm_line(mv.get("old_line")), _norm_line(mv.get("new_line"))
        if old_l is None or new_l is None:
            return
        self.exact[(mv.get("kind"), old_l, new_l, mv.get("phase"))].append(mv)
        dkey = (mv.get("kind"), round(new_l - old_l, 3), mv.get("phase"))
        self.delta[dkey].append(mv)

    def add_move(self, rec: Dict[str, Any]):
        """Инкрементально добавить новое изменение линии (после записи в историю)."""
        if rec.get("what") not in ("line", "main_set"):
            return
        self.line_moves.append(rec)
        self._index_move(rec)

    def add_result(self, rec: Dict[str, Any]):
        """Инкрементально добавить результат матча."""
        self.results_by_tree[int(rec["tree_id"])] = rec

    # ------------------------------------------------------------- расчёты
    @staticmethod
    def _cover_from_result(result: Optional[Dict[str, Any]], kind: str, new_line: float) -> Optional[bool]:
        """Была ли НОВАЯ линия (в перспективе Ф1) покрыта в этом матче."""
        if not result:
            return None
        sets, games = result.get("sets"), result.get("games")
        if kind == "games":
            s = games
        else:
            s = sets
        if not s:
            return None
        s1, s2 = s
        margin = (s1 + new_line) - s2
        if margin > 1e-9:
            return True
        if abs(margin) < 1e-9:
            return None  # возврат
        return False

    def _stats(self, moves: List[Dict[str, Any]], kind: str, new_line: float):
        """N раз, из них завершено K, покрыто C. Последний пример."""
        total = len(moves)
        resolved = covered = pushes = 0
        last = None
        for mv in moves:
            res = self.results_by_tree.get(int(mv.get("tree_id", -1)))
            cov = self._cover_from_result(res, kind, new_line)
            if res and res.get("score"):
                resolved += 1
                if cov is True:
                    covered += 1
                elif cov is None:
                    pushes += 1
            if last is None or (mv.get("ts") or 0) > (last.get("ts") or 0):
                last = mv
        return {"total": total, "resolved": resolved,
                "covered": covered, "pushes": pushes, "last": last}

    # --------------------------------------------------------------- API
    def analyze_change(self, change) -> Optional[Dict[str, Any]]:
        """Анализ изменения ЛИНИИ форы. Возвращает {found, hint, level}."""
        if change.what not in ("line", "main_set"):
            return None
        old_l = _norm_line(change.old_line)
        new_l = _norm_line(change.new_line)
        if old_l is None or new_l is None:
            return None
        out = None
        key = (change.kind, old_l, new_l, change.phase)
        moves = [m for m in self.exact.get(key, [])
                 if m.get("tree_id") != change.tree_id]  # сам себя не считаем
        if moves:
            st = self._stats(moves, change.kind, new_l)
            out = {"found": True, "exact": True, "stats": st, "kind": change.kind,
                   "pattern": f"{_fmt_line(old_l)} → {_fmt_line(new_l)}"}
        elif self.similar_delta:
            dkey = (change.kind, round(new_l - old_l, 3), change.phase)
            moves = [m for m in self.delta.get(dkey, [])
                     if m.get("tree_id") != change.tree_id]
            if moves:
                st = self._stats(moves, change.kind, new_l)
                out = {"found": True, "exact": False, "stats": st, "kind": change.kind,
                       "pattern": f"Δ={new_l - old_l:+g}"}
        return out

    def hint_lines(self, analysis: Optional[Dict[str, Any]]) -> List[str]:
        """Человекочитаемые подсказки (для TXT и Telegram)."""
        if not analysis or not analysis.get("found"):
            return []
        st = analysis["stats"]
        if not st or st["total"] == 0:
            return []
        kind_ru = "геймы" if analysis.get("kind") == "games" else "сеты"
        lines = []
        last = st.get("last")
        last_txt = ""
        if last:
            day = datetime.fromtimestamp(last.get("ts") or 0).strftime("%d.%m")
            pl = last.get("players") or []
            last_txt = f" (последний: {day}"
            if pl:
                last_txt += (", " + " — ".join(p.split(",")[0] for p in pl[:2]))
            last_txt += ")"
        exact_word = "такая же смена форы" if analysis.get("exact") \
            else f"похожее движение ({analysis['pattern']})"
        lines.append(f"⚠ УЖЕ БЫЛО: {exact_word} встречалась {st['total']} раз{last_txt}")
        if st["resolved"] >= self.min_samples:
            pct = round(100.0 * st["covered"] / st["resolved"])
            n = st["resolved"]
            c = st["covered"]
            lines.append(f"  Статистика исходов: новая фора ({kind_ru}) покрыта в "
                         f"{c} из {n} ({pct}%)" + (f", возвратов {st['pushes']}" if st['pushes'] else ""))
            if pct >= 65:
                lines.append(f"  Подсказка: исторически такая смена линии чаще "
                             f"«проходила» для новой форы ({pct}% ≥ 65%) — против ставки "
                             f"на плюсовую сторону движение было слабым")
            elif pct <= 35:
                lines.append(f"  Подсказка: исторически новая фора после такого "
                             f"движения НЕ покрывалась в {100 - pct}% случаев — "
                             f"ставки против новой линии выглядели лучше")
        elif st["resolved"] > 0:
            lines.append(f"  Исходов пока мало: покрыта {st['covered']} из "
                         f"{st['resolved']} завершённых — статистика ненадёжна")
        else:
            lines.append("  Завершённых матчей с таким движением пока нет — данных для % нет")
        return lines
