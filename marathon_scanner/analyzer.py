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

    def match_moves(self, tree_id: int) -> List[Dict[str, Any]]:
        """Все смены линий форы одного матча (для итогового анализа по матчу)."""
        tree_id = int(tree_id)
        return [m for m in self.line_moves
                if int(m.get("tree_id", -1)) == tree_id]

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
    def _stats_for(self, kind: str, old_l: float, new_l: float,
                   phase: str, tree_id: int) -> Optional[Dict[str, Any]]:
        """Похожие ситуации в истории + статистика покрытия новой линии.

        Сначала ищем ТОЧНОЕ совпадение (kind, old, new, phase), при
        отсутствии — похожие движения (та же величина шага). Сам матч
        (tree_id) в свою статистику не входит.
        """
        out = None
        key = (kind, old_l, new_l, phase)
        moves = [m for m in self.exact.get(key, [])
                 if m.get("tree_id") != tree_id]  # сам себя не считаем
        if moves:
            out = {"exact": True, "stats": self._stats(moves, kind, new_l)}
        elif self.similar_delta:
            dkey = (kind, round(new_l - old_l, 3), phase)
            moves = [m for m in self.delta.get(dkey, [])
                     if m.get("tree_id") != tree_id]
            if moves:
                out = {"exact": False, "stats": self._stats(moves, kind, new_l)}
        return out

    def analyze_change(self, change) -> Optional[Dict[str, Any]]:
        """Анализ изменения ЛИНИИ форы. Возвращает {found, hint, level}."""
        if change.what not in ("line", "main_set"):
            return None
        old_l = _norm_line(change.old_line)
        new_l = _norm_line(change.new_line)
        if old_l is None or new_l is None:
            return None
        out = None
        found = self._stats_for(change.kind, old_l, new_l,
                                change.phase, change.tree_id)
        if found:
            pattern = (f"{_fmt_line(old_l)} → {_fmt_line(new_l)}" if found["exact"]
                       else f"Δ={new_l - old_l:+g}")
            out = {"found": True, "exact": found["exact"],
                   "stats": found["stats"], "kind": change.kind,
                   "pattern": pattern}
        return out

    def hint_lines(self, analysis: Optional[Dict[str, Any]],
                   change=None) -> List[str]:
        """Человекочитаемые подсказки (для TXT и Telegram).

        При достаточной статистике добавляется КОНКРЕТНАЯ подсказка:
        какая фора на какого игрока (и с каким кэфом) чаще выигрывала
        в таких же ситуациях раньше.
        """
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
            rec = self._recommend(change.to_dict() if change is not None else {},
                                  st, pct, kind_ru)
            if rec:
                lines.append("  ПОДСКАЗКА: " + rec)
        elif st["resolved"] > 0:
            lines.append(f"  Исходов пока мало: покрыта {st['covered']} из "
                         f"{st['resolved']} завершённых — статистика ненадёжна")
        else:
            lines.append("  Завершённых матчей с таким движением пока нет — данных для % нет")
        return lines

    def _recommend(self, rec: Dict[str, Any], st: Dict[str, Any],
                   pct: int, kind_ru: str) -> Optional[str]:
        """Конкретная подсказка: какая фора на какого игрока (и кэф) выигрывает
        в таких ситуациях чаще. Только при уверенной статистике (≥65% или ≤35%).

        rec — запись истории (dict): players, new_line, new_price, f2_line,
        f2_price (те же поля, что даёт Change.to_dict()).
        """
        if not rec or rec.get("new_line") is None:
            return None
        names = [p.split(",")[0].strip() for p in (rec.get("players") or ["?", "?"])]
        p1 = names[0] if names else "?"
        p2 = names[1] if len(names) > 1 else "соперник"
        new_l = float(rec.get("new_line"))
        n = st["resolved"]
        c = st["covered"]
        lost = n - c - st.get("pushes", 0)
        new_price = rec.get("new_price")
        if pct >= 65:
            odds = f" (кэф ~{new_price:g})" if new_price else ""
            return (f"в {c} из {n} ({pct}%) таких случаев ВЫИГРЫВАЛА новая фора "
                    f"{new_l:+g} на {p1}{odds} — {kind_ru}")
        if pct <= 35 and lost > 0:
            f2_l = rec.get("f2_line")
            f2_p = rec.get("f2_price")
            if f2_l is None:
                f2_l = -new_l
            odds = f" (кэф ~{f2_p:g})" if f2_p else ""
            return (f"в {lost} из {n} ({round(100.0 * lost / n)}%) таких случаев новая "
                    f"фора НЕ проходила — чаще выигрывала фора {float(f2_l):+g} "
                    f"на {p2}{odds} — {kind_ru}")
        return None

    # ------------------------------------------------- табло подсказок
    def board_hints(self, tree_id: int) -> List[Dict[str, Any]]:
        """Подсказки «табло» для матча: последний ход каждого рынка + свежая
        статистика по накопленной истории.

        Для каждого рынка (геймы, сеты) берётся ПОСЛЕДНЯЯ смена линии этого
        матча и пересчитывается: сколько раз такое уже встречалось и как
        часто новая фора покрывалась. Возвращает список записей вида
          {kind, kind_ru, move, status, recommend, ...}
        status:
          ready — есть КОНКРЕТНАЯ подсказка (статистика уверенная: ≥65% / ≤35%)
          weak  — ситуация повторялась, но статистика пока неуверенная
          none  — похожих ситуаций в истории ещё нет
        """
        out: List[Dict[str, Any]] = []
        last_by_kind: Dict[str, Dict[str, Any]] = {}
        for mv in sorted(self.match_moves(tree_id), key=lambda m: m.get("ts") or 0):
            last_by_kind[mv.get("kind") or "games"] = mv
        for kind in ("games", "sets"):
            mv = last_by_kind.get(kind)
            if not mv:
                continue
            old_l = _norm_line(mv.get("old_line"))
            new_l = _norm_line(mv.get("new_line"))
            if old_l is None or new_l is None:
                continue
            kind_ru = "геймы" if kind == "games" else "сеты"
            entry: Dict[str, Any] = {"kind": kind, "kind_ru": kind_ru, "move": mv,
                                     "status": "none", "recommend": None, "pct": None}
            found = self._stats_for(kind, old_l, new_l,
                                    mv.get("phase") or "prematch", int(tree_id))
            if not found:
                out.append(entry)
                continue
            st = found["stats"]
            entry["exact"] = found["exact"]
            entry["stats"] = st
            entry["status"] = "weak"
            if st["resolved"] >= self.min_samples:
                pct = round(100.0 * st["covered"] / st["resolved"])
                entry["pct"] = pct
                rec = self._recommend(mv, st, pct, kind_ru)
                if rec:
                    entry["recommend"] = rec
                    entry["status"] = "ready"
            out.append(entry)
        return out
