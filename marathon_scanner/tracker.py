# -*- coding: utf-8 -*-
"""Трекер: жизненный цикл матча + детекция изменений фор.

Жизненный цикл:
    prematch -> live -> awaiting_result -> finished
Матч, исчезнувший из обоих листингов после старта, помечается
awaiting_result; результат подтягивается из API результатов Marathonbet
(счёты с геймами по сетам), по нему считается покрытие последних фор.

Типы изменений (записываются ТОЛЬКО форы):
    line        — смена основной линии форы по геймам (листинг)
    main_set    — смена основной линии форы по сетам (страница матча)
    odds        — движение кэфа основной форы (порог в конфиге)
    ladder_odds — движение кэфа конкретной линии из лестницы фор
    ladder_new / ladder_gone — появление/уход линии (по конфигу, выкл.)
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta
from typing import Dict, List, Optional

import mbapi
from model import Change, MatchState, MatchSnapshot, now_ts
from mbapi import cover_status, parse_score, COVER_RU

log = logging.getLogger("tracker")


class Tracker:
    def __init__(self, storage, analyzer, notifier, config: dict):
        self.storage = storage
        self.analyzer = analyzer
        self.notifier = notifier
        self.config = config
        self.matches: Dict[int, MatchState] = storage.load_state()
        self.odds_threshold = float(config.get("odds_move_threshold", 0.05))
        self.track_odds = bool(config.get("track_odds_moves", True))
        self.track_ladder_appear = bool(config.get("track_ladder_appear_gone", False))
        self.keep_finished_days = int(config.get("keep_finished_days", 14))
        self.drop_after_hours = int(config.get("drop_missing_after_hours", 48))
        self._last_result_check = 0.0
        self._detail_cursor = 0

    # ------------------------------------------------------- приём листингов
    def process_listings(self, prematch: Dict[int, MatchSnapshot],
                         live: Dict[int, MatchSnapshot]) -> List[Change]:
        now = now_ts()
        snaps: Dict[int, MatchSnapshot] = dict(prematch)
        snaps.update(live)  # лайв важнее
        seen = set()
        changes: List[Change] = []

        for tree_id, snap in snaps.items():
            seen.add(tree_id)
            st = self.matches.get(tree_id)
            if st is None:
                st = MatchState(
                    tree_id=tree_id, event_id=snap.event_id, players=snap.players,
                    tournament=snap.tournament, start_ts=snap.start_ts,
                    live=snap.live, event_path=snap.event_path,
                    first_seen=now, last_seen=now, phase="live" if snap.live else "prematch")
                st.main_quote = snap.main_quote
                self.matches[tree_id] = st
                log.debug("новый матч %s: %s", tree_id, snap.players)
                continue
            # --- обновление известного матча
            st.event_id = snap.event_id or st.event_id
            if snap.players:
                st.players = snap.players
            if snap.tournament:
                st.tournament = snap.tournament
            if snap.start_ts:
                st.start_ts = snap.start_ts
            if snap.event_path:
                st.event_path = snap.event_path
            st.last_seen = now
            st.missing_streak = 0
            if snap.live:
                st.live = True
                st.phase = "live"
                st.last_seen_live = now
                if snap.live_score:
                    st.live_score = snap.live_score
            elif st.phase in ("prematch", "awaiting_result"):
                st.phase = "prematch"
            # изменения основной форы (листинг)
            if snap.live or st.phase == "live":
                ch = self._diff_quote(st, snap, "live")
            else:
                ch = self._diff_quote(st, snap, "prematch")
            changes.extend(ch)

        # --- матчи, которых нет в листингах
        for tree_id, st in list(self.matches.items()):
            if tree_id in seen:
                continue
            st.missing_streak += 1
            started = (st.start_ts is not None and st.start_ts + 900 <= now) or st.live
            if started and st.phase in ("prematch", "live"):
                # матч должен идти или закончиться; в листингах его нет
                st.phase = "awaiting_result"
            elif not started and st.missing_streak * self._poll_sec() > self.drop_after_hours * 3600:
                # так и не начался — убрали из линии
                del self.matches[tree_id]
                self.notifier.warn(
                    f"✗ матч убран из линии без старта: "
                    f"{' — '.join(p.split(',')[0] for p in st.players)}")
        return changes

    def _poll_sec(self) -> int:
        return int(self.config.get("poll_interval_sec", 300))

    # -------------------------------------------------- сравнение основной форы
    def _diff_quote(self, st: MatchState, snap: MatchSnapshot, phase: str) -> List[Change]:
        out: List[Change] = []
        old = st.main_quote
        new = snap.main_quote
        if new.is_empty():
            return out
        base = dict(tree_id=st.tree_id, event_id=st.event_id, players=st.players,
                    tournament=st.tournament, kind="games", phase=phase, main=True,
                    start_ts=st.start_ts, live_score=snap.live_score or st.live_score)
        if not old.is_empty() and new.f1_line is not None and old.f1_line is not None \
                and abs(new.f1_line - old.f1_line) > 1e-9:
            out.append(Change(
                ts=now_ts(), what="line", old_line=old.f1_line, new_line=new.f1_line,
                old_price=old.f1_price, new_price=new.f1_price,
                f2_line=new.f2_line, f2_price=new.f2_price, **base))
        elif self.track_odds and not old.is_empty():
            best = None
            for side, op, np_ in ((1, old.f1_price, new.f1_price),
                                  (2, old.f2_price, new.f2_price)):
                if op is not None and np_ is not None and abs(np_ - op) >= self.odds_threshold:
                    if best is None or abs(np_ - op) > abs(best[2] - best[1]):
                        best = (side, op, np_)
            if best:
                side, op, np_ = best
                line = old.f1_line if side == 1 else old.f2_line
                out.append(Change(
                    ts=now_ts(), what="odds", side=str(side),
                    old_line=line, new_line=line, old_price=op, new_price=np_, **base))
        st.main_quote = new
        return out

    # ----------------------------------------------------- лестница фор (детально)
    def process_ladder(self, st: MatchState, ladder: Dict[str, Dict[str, Dict[str, Optional[float]]]]) -> List[Change]:
        out: List[Change] = []
        phase = "live" if st.phase == "live" else "prematch"
        old_ladder = st.ladder or {}
        for kind in ("games", "sets"):
            old_kind = old_ladder.get(kind) or {}
            new_kind = ladder.get(kind) or {}
            for line, cell in sorted(new_kind.items(), key=lambda kv: float(kv[0])):
                oline = f"{float(line):g}"
                o = old_kind.get(oline) or {}
                for side_key, side in (("h", "1"), ("a", "2")):
                    op, np_ = o.get(side_key), cell.get(side_key)
                    if op is not None and np_ is not None and \
                            abs(np_ - op) >= self.odds_threshold:
                        out.append(Change(
                            ts=now_ts(), tree_id=st.tree_id, event_id=st.event_id,
                            players=st.players, tournament=st.tournament,
                            kind=kind, what="ladder_odds", phase=phase, main=False,
                            side=side, old_line=float(line), new_line=float(line),
                            old_price=op, new_price=np_, start_ts=st.start_ts,
                            live_score=st.live_score))
            if self.track_ladder_appear:
                for line in old_kind:
                    if line not in new_kind:
                        out.append(Change(
                            ts=now_ts(), tree_id=st.tree_id, event_id=st.event_id,
                            players=st.players, tournament=st.tournament,
                            kind=kind, what="ladder_gone", phase=phase, main=False,
                            side="", old_line=float(line), new_line=None,
                            old_price=None, new_price=None, start_ts=st.start_ts,
                            live_score=st.live_score))
                for line in new_kind:
                    if line not in old_kind:
                        out.append(Change(
                            ts=now_ts(), tree_id=st.tree_id, event_id=st.event_id,
                            players=st.players, tournament=st.tournament,
                            kind=kind, what="ladder_new", phase=phase, main=False,
                            side="", old_line=None, new_line=float(line),
                            old_price=None,
                            new_price=(new_kind[line].get("h") or new_kind[line].get("a")),
                            start_ts=st.start_ts, live_score=st.live_score))
        # смена основной форы по сетам (сбалансированная линия)
        old_set = mbapi.main_set_line(old_ladder) if old_ladder.get("sets") else None
        new_set = mbapi.main_set_line(ladder)
        if old_set and new_set:
            ol, ocell = old_set
            nl, ncell = new_set
            if abs(float(nl) - float(ol)) > 1e-9:
                out.append(Change(
                    ts=now_ts(), tree_id=st.tree_id, event_id=st.event_id,
                    players=st.players, tournament=st.tournament,
                    kind="sets", what="main_set", phase=phase, main=True, side="",
                    old_line=float(ol), new_line=float(nl),
                    old_price=ocell.get("h"), new_price=ncell.get("h"),
                    start_ts=st.start_ts, live_score=st.live_score))
        st.ladder = ladder
        return out

    # ------------------------------------------------------------ записи и оповещения
    def commit_changes(self, changes: List[Change]):
        for ch in changes:
            analysis = None
            hint_lines = []
            if ch.what in ("line", "main_set"):
                analysis = self.analyzer.analyze_change(ch)
                hint_lines = self.analyzer.hint_lines(analysis, ch)
            self.storage.save_change(ch, hint_lines)
            self.analyzer.add_move(ch.to_dict())
            self.notifier.change(ch, hint_lines)

    def commit_ladder_changes(self, changes: List[Change]):
        if not changes:
            return
        self.commit_changes(changes)

    # ------------------------------------------------------------- результаты
    def pending_results(self) -> List[MatchState]:
        return [st for st in self.matches.values() if st.phase == "awaiting_result"]

    def resolve_results(self, client) -> int:
        """Забрать результаты из API для матчей в статусе awaiting_result."""
        pending = self.pending_results()
        if not pending:
            return 0
        interval = int(self.config.get("results_check_interval_sec", 600))
        if time.time() - self._last_result_check < interval and self._last_result_check:
            return 0
        self._last_result_check = time.time()
        tree = client.fetch_resulttree()
        resolved = 0
        give_up = int(self.config.get("results_give_up_after_hours", 48))
        for st in pending:
            age_h = (now_ts() - (st.last_seen or now_ts())) / 3600.0
            info = tree.get(st.tree_id)
            if not info or not info.get("score"):
                # treeId в дереве результатов не совпадает с листингом:
                # ищем результат по именам игроков (+ время старта)
                found = client.resulttree_find(st.players, st.start_ts)
                if found:
                    info = {"score": found.get("score", "")}
            if not info or not info.get("score"):
                if age_h >= give_up:
                    st.phase = "unresolved"
                    st.result = {"score": "результат не найден", "resolved_ts": now_ts()}
                    self.notifier.warn(
                        f"⚠ результат не найден за {give_up} ч: "
                        f"{' — '.join(p.split(',')[0] for p in st.players)}")
                continue
            self._finalize(st, info["score"])
            resolved += 1
        return resolved

    def _finalize(self, st: MatchState, score: str):
        sets, games = parse_score(score)
        winner = None
        if sets:
            winner = 1 if sets[0] > sets[1] else 2
        cover: List[str] = []
        # покрытие финальной основной форы (геймы)
        if st.main_quote.f1_line is not None and games:
            status = cover_status(st.main_quote.f1_line, *games)
            cover.append(
                f"Фора (геймы) {st.main_quote.f1_line:+g} для "
                f"{(st.players[0] if st.players else '?').split(',')[0]}: "
                f"{COVER_RU[status]} (геймы {games[0]}:{games[1]}, разница {games[0] - games[1]})")
            if st.main_quote.f2_line is not None:
                # Ф2 — фора игрока 2: её линия применяется ко 2-му игроку
                status2 = cover_status(st.main_quote.f2_line, games[1], games[0])
                cover.append(
                    f"Фора (геймы) {st.main_quote.f2_line:+g} для "
                    f"{(st.players[1] if len(st.players) > 1 else '?').split(',')[0]}: "
                    f"{COVER_RU[status2]}")
        elif st.main_quote.f1_line is not None and sets:
            cover.append(f"Фора (геймы) {st.main_quote.f1_line:+g}: счёт по геймам "
                         f"недоступен, покрытие не рассчитано")
        # покрытие основной форы по сетам
        mset = mbapi.main_set_line(st.ladder or {})
        if mset and sets:
            line_s, _cell = mset
            status = cover_status(float(line_s), *sets)
            cover.append(
                f"Фора (сеты) {float(line_s):+g}: {COVER_RU[status]} "
                f"(сеты {sets[0]}:{sets[1]})")
        winner_ru = ""
        if winner and st.players:
            winner_ru = f"победил {(st.players[winner - 1]).split(',')[0]}"
        if winner_ru:
            cover.append(winner_ru)
        result = {
            "score": score, "sets": list(sets) if sets else None,
            "games": list(games) if games else None,
            "winner": winner, "cover": cover, "resolved_ts": now_ts(),
        }
        st.result = result
        st.phase = "finished"
        lines = self.storage.save_result(st, result)
        # итоговый анализ по матчу: результат + исход каждого движения форы
        self.storage.save_analysis(st, result, self._moves_summary(st, result))
        self.analyzer.add_result({
            "type": "result", "ts": result["resolved_ts"], "tree_id": st.tree_id,
            "players": st.players, "tournament": st.tournament, "score": score,
            "sets": result["sets"], "games": result["games"], "winner": winner})
        self.notifier.result(st, result)

    def _moves_summary(self, st: MatchState, result: Dict[str, Any]) -> List[str]:
        """Итог по каждому движению форы матча: выиграла ли новая фора.

        Источник — история смен линий этого матча (kind игры/сеты),
        итог — по фактическому счёту: ПОКРЫТА / НЕ ПОКРЫТА / ВОЗВРАТ.
        Одинаковые повторы схлопываются (×N), как и в дневном файле.
        """
        moves = self.analyzer.match_moves(st.tree_id)
        if not moves:
            return []
        sets, games = result.get("sets"), result.get("games")
        # схлопывание одинаковых движений: ключ = рынок + линии + кэфы
        uniq: Dict[tuple, List[Dict[str, Any]]] = {}
        order: List[tuple] = []
        for mv in sorted(moves, key=lambda m: m.get("ts") or 0):
            key = (mv.get("kind"), mv.get("old_line"), mv.get("new_line"),
                   mv.get("old_price"), mv.get("new_price"))
            if key not in uniq:
                uniq[key] = []
                order.append(key)
            uniq[key].append(mv)
        out = [f"Движения форы за матч: записей {len(moves)}, "
               f"уникальных {len(order)} (итог каждого — по счёту)"]
        for key in order:
            group = uniq[key]
            mv = group[-1]  # время последнего повтора
            kind = mv.get("kind") or "games"
            new_l = mv.get("new_line")
            if new_l is None:
                continue
            score = games if kind == "games" else sets
            status_ru = "— (счёта по геймам нет)"
            if score:
                status_ru = COVER_RU[cover_status(float(new_l), *score)]
            old_l = mv.get("old_line")
            op, np_ = mv.get("old_price"), mv.get("new_price")
            line_desc = (f"{old_l:+g} → {new_l:+g}" if old_l is not None
                         else f"{new_l:+g}")
            odds_desc = (f" (кэф {op:g} → {np_:g})"
                         if op is not None and np_ is not None else "")
            rep = f", повтор ×{len(group)}" if len(group) > 1 else ""
            kind_ru = "геймы" if kind == "games" else "сеты"
            out.append(f"  [{self.storage.time_str(mv.get('ts') or 0)}] "
                       f"Фора ({kind_ru}) {line_desc}{odds_desc}{rep}: "
                       f"новая фора {new_l:+g} — {status_ru}")
        return out

    # ------------------------------------------------------------- чистка
    def cleanup(self):
        now = now_ts()
        for tree_id, st in list(self.matches.items()):
            if st.phase == "finished" and st.result and \
                    now - (st.result.get("resolved_ts") or now) > self.keep_finished_days * 86400:
                del self.matches[tree_id]

    # ------------------------------------------- выбор матчей для дет. скана
    def pick_for_detail(self, limit: int) -> List[MatchState]:
        """Приоритет: лайв -> старт в ближайшие часы -> ещё не проверяли -> самые давно."""
        now = now_ts()
        cand = [st for st in self.matches.values()
                if st.phase in ("prematch", "live") and not st.result]

        def rank(st: MatchState):
            soon = 0
            if st.start_ts:
                soon = st.start_ts - now
            return (
                0 if st.phase == "live" else 1,
                0 if soon <= 2 * 3600 else 1,
                0 if not st.detail_checked else 1,
                st.detail_checked,
            )

        cand.sort(key=rank)
        return cand[:limit]

    # --------------------------------------- табло подсказок игрового дня
    def board_matches(self) -> List[MatchState]:
        """Матчи ИГРОВОГО ДНЯ для табло подсказок.

        Показываются ТОЛЬКО матчи, которые уже идут (live) или стартуют
        сегодня (прематч на текущие сутки). Завершённые и матчи будущих
        дней на табло не попадают.
        """
        now = now_ts()
        day0 = datetime.fromtimestamp(now, self.storage.tz).replace(
            hour=0, minute=0, second=0, microsecond=0)
        day1 = day0 + timedelta(days=1)
        t0, t1 = int(day0.timestamp()), int(day1.timestamp())
        board = []
        for st in self.matches.values():
            if st.phase == "live":
                board.append(st)                # уже идёт
            elif st.phase == "prematch" and st.start_ts and t0 <= st.start_ts < t1:
                board.append(st)                # стартует сегодня
        board.sort(key=lambda s: (0 if s.phase == "live" else 1,
                                   s.start_ts or 0, s.tree_id))
        return board

    def hints_board(self) -> Dict[str, Any]:
        """Собрать ТАБЛО ПОДСКАЗОК: матчи, которые идут сейчас или стартуют
        сегодня, — по каждому КОНКРЕТНАЯ подсказка при уверенной статистике
        (≥65% / ≤35%: какая фора на какого игрока и с каким кэфом чаще
        выигрывала в таких же случаях).

        Возвращает {label, lines, total, ready, weak, plain, ts} для записи
        в папку «подсказки …» (файл перезаписывается каждый цикл).
        """
        now = now_ts()
        track = str(self.config.get("track", "both")).strip().lower()
        label = {"prematch": "ПРЕМАТЧ", "live": "ЛАЙВ"}.get(track, "ПРЕМАТЧ + ЛАЙВ")
        ready: List[MatchState] = []
        weak: List[MatchState] = []
        plain: List[MatchState] = []
        lines_ready: List[str] = []
        lines_weak: List[str] = []
        lines_plain: List[str] = []
        for st in self.board_matches():
            hints = self.analyzer.board_hints(st.tree_id)
            if any(h.get("status") == "ready" for h in hints):
                ready.append(st)
                lines_ready.extend(self._board_block(st, hints))
            elif hints:
                weak.append(st)
                lines_weak.extend(self._board_block(st, hints))
            else:
                plain.append(st)
                lines_plain.append(self._board_oneliner(st))
        lines: List[str] = []
        if lines_ready:
            lines.append(self._board_section("С КОНКРЕТНОЙ ПОДСКАЗКОЙ", len(ready)))
            lines.append("")
            lines.extend(lines_ready)
        if lines_weak:
            if lines:
                lines.append("")
            lines.append(self._board_section("ЖДЁМ УВЕРЕННОЙ СТАТИСТИКИ (65% / 35%)",
                                             len(weak)))
            lines.append("")
            lines.extend(lines_weak)
        if lines_plain:
            if lines:
                lines.append("")
            lines.append(self._board_section("ИЗМЕНЕНИЙ ФОРЫ ПОКА НЕТ", len(plain)))
            lines.append("")
            lines.extend(lines_plain)
        if not lines:
            lines.append("Матчей игрового дня сейчас нет: идущих нет, "
                         "стартующих сегодня тоже")
        return {"label": label, "lines": lines, "ts": now,
                "total": len(ready) + len(weak) + len(plain),
                "ready": len(ready), "weak": len(weak), "plain": len(plain)}

    @staticmethod
    def _board_section(title: str, n: int) -> str:
        txt = f"── {title} ({n}) "
        return txt + "─" * max(3, 78 - len(txt) - 1)

    def _board_head(self, st: MatchState) -> str:
        """Первая строка блока матча на табло: статус + время + игроки."""
        vs = " — ".join(p.split(",")[0].strip()
                        for p in (st.players or ["?", "?"]))
        if st.phase == "live":
            score = f", счёт {st.live_score}" if st.live_score else ""
            return f"▸ ИДЁТ{score}: {vs}"
        hm = datetime.fromtimestamp(
            st.start_ts or now_ts(), self.storage.tz).strftime("%H:%M")
        return f"▸ старт {hm} МСК: {vs}"

    def _board_oneliner(self, st: MatchState) -> str:
        head = self._board_head(st)[2:]           # без «▸ »
        tour = f" — {st.tournament}" if st.tournament else ""
        return f"  • {head}{tour}"

    def _board_block(self, st: MatchState,
                     hints: List[Dict[str, Any]]) -> List[str]:
        """Блок матча на табло: матчи + текущие форы + ситуация + подсказка."""
        out = [self._board_head(st)]
        if st.tournament:
            out.append(f"  {st.tournament}")
        q = st.main_quote
        if not q.is_empty():
            parts = []
            if q.f1_line is not None:
                kef = f" (кэф {q.f1_price:g})" if q.f1_price is not None else ""
                parts.append(f"Ф1 {q.f1_line:+g}{kef}")
            if q.f2_line is not None:
                kef = f" (кэф {q.f2_price:g})" if q.f2_price is not None else ""
                parts.append(f"Ф2 {q.f2_line:+g}{kef}")
            if parts:
                out.append("  Текущая фора (геймы): " + " / ".join(parts))
        mset = mbapi.main_set_line(st.ladder or {})
        if mset:
            line_s, cell = mset
            kef = f" (кэф {cell.get('h'):g})" if cell.get("h") else ""
            out.append(f"  Текущая фора (сеты): {float(line_s):+g}{kef}")
        for h in hints:
            out.extend(self._board_hint_lines(h))
        return out

    def _board_hint_lines(self, h: Dict[str, Any]) -> List[str]:
        """Ситуация по одному рынку + статистика + конкретная подсказка."""
        mv = h.get("move") or {}
        t = self.storage.time_str(mv.get("ts") or 0)
        old_l, new_l = mv.get("old_line"), mv.get("new_line")
        op, np_ = mv.get("old_price"), mv.get("new_price")
        move_desc = (f"{old_l:+g} → {new_l:+g}" if old_l is not None
                     else f"{new_l:+g}")
        kef = f" (кэф {op:g} → {np_:g})" if op is not None and np_ is not None else ""
        lines = [f"  Ситуация [{t}] ({h.get('kind_ru', '')}): {move_desc}{kef}"]
        if h.get("status") == "none" or "stats" not in h:
            lines.append("    похожих ситуаций в истории пока нет — статистике взяться неоткуда")
            return lines
        st = h["stats"]
        pat = "" if h.get("exact") else " (похожие движения)"
        if st["resolved"]:
            cov = f", возвратов {st['pushes']}" if st["pushes"] else ""
            pct = round(100.0 * st["covered"] / st["resolved"])
            lines.append(f"    уже было {st['total']} раз{pat}: новая фора покрыта "
                         f"{st['covered']} из {st['resolved']} завершённых "
                         f"({pct}%){cov}")
        else:
            lines.append(f"    уже было {st['total']} раз{pat}, но завершённых "
                         f"матчей нет — статистики ещё нет")
        if h.get("status") == "ready" and h.get("recommend"):
            lines.append(f"  ➤ ПОДСКАЗКА: {h['recommend']}")
        elif st["resolved"] < self.analyzer.min_samples:
            lines.append(f"    исходов пока мало ({st['resolved']} < "
                         f"{self.analyzer.min_samples}) — ждём ещё исходов")
        else:
            lines.append("    статистика неуверенная (вне 65% / 35%) — подсказки нет")
        return lines

    def save(self):
        self.storage.save_state(self.matches)
