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

    # -------------------------------------------------- выбор матчей для дет. скана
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

    def save(self):
        self.storage.save_state(self.matches)
