# -*- coding: utf-8 -*-
"""Модели данных сканера фор Marathonbet (теннис)."""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Optional, Dict, Any


def now_ts() -> int:
    return int(time.time())


@dataclass
class Quote:
    """Основная (главная) фора матча: линия и кэф для обеих сторон."""
    f1_line: Optional[float] = None   # фора игрока 1 (например -3.5)
    f1_price: Optional[float] = None  # кэф на Ф1
    f2_line: Optional[float] = None   # фора игрока 2 (например +3.5)
    f2_price: Optional[float] = None  # кэф на Ф2
    ts: int = 0

    def is_empty(self) -> bool:
        return self.f1_line is None and self.f2_line is None


@dataclass
class MatchSnapshot:
    """Снимок матча, полученный из листинга."""
    tree_id: int
    event_id: int = 0
    players: list = field(default_factory=list)      # [имя1, имя2]
    tournament: str = ""
    start_ts: Optional[int] = None
    live: bool = False
    event_path: str = ""                              # Tennis/Davis+Cup/...+-+33733299
    main_quote: Quote = field(default_factory=Quote)  # основная фора по геймам
    live_score: str = ""                              # текущий счёт в лайве


@dataclass
class MatchState(MatchSnapshot):
    """Полное состояние матча, которое хранится между циклами."""
    first_seen: int = 0
    last_seen: int = 0
    last_seen_live: bool = False
    missing_streak: int = 0                            # сколько циклов подряд нет в листингах
    phase: str = "prematch"                            # prematch | live | finished | unresolved
    ladder: Dict[str, Dict[str, Dict[str, float]]] = field(default_factory=dict)
    # ladder = {"games": {"-3.5": {"h": 1.85, "a": 1.95}}, "sets": {...}}
    detail_checked: int = 0                            # ts последней детальной проверки
    result: Optional[Dict[str, Any]] = None            # {"score": "2:0 (7:6, 6:4)", ...}

    def to_dict(self) -> Dict[str, Any]:
        d = {
            "tree_id": self.tree_id,
            "event_id": self.event_id,
            "players": self.players,
            "tournament": self.tournament,
            "start_ts": self.start_ts,
            "live": self.live,
            "event_path": self.event_path,
            "first_seen": self.first_seen,
            "last_seen": self.last_seen,
            "last_seen_live": self.last_seen_live,
            "missing_streak": self.missing_streak,
            "phase": self.phase,
            "ladder": self.ladder,
            "detail_checked": self.detail_checked,
            "result": self.result,
            "main_quote": {
                "f1_line": self.main_quote.f1_line,
                "f1_price": self.main_quote.f1_price,
                "f2_line": self.main_quote.f2_line,
                "f2_price": self.main_quote.f2_price,
                "ts": self.main_quote.ts,
            },
        }
        return d

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "MatchState":
        q = d.get("main_quote") or {}
        st = cls(
            tree_id=int(d["tree_id"]),
            event_id=int(d.get("event_id") or 0),
            players=list(d.get("players") or []),
            tournament=d.get("tournament") or "",
            start_ts=d.get("start_ts"),
            live=bool(d.get("live")),
            event_path=d.get("event_path") or "",
            first_seen=int(d.get("first_seen") or 0),
            last_seen=int(d.get("last_seen") or 0),
            last_seen_live=bool(d.get("last_seen_live")),
            missing_streak=int(d.get("missing_streak") or 0),
            phase=d.get("phase") or "prematch",
            ladder=d.get("ladder") or {},
            detail_checked=int(d.get("detail_checked") or 0),
            result=d.get("result"),
        )
        st.main_quote = Quote(
            f1_line=q.get("f1_line"), f1_price=q.get("f1_price"),
            f2_line=q.get("f2_line"), f2_price=q.get("f2_price"),
            ts=q.get("ts") or 0,
        )
        return st


@dataclass
class Change:
    """Обнаруженное изменение форы."""
    ts: int
    tree_id: int
    players: list
    tournament: str
    kind: str            # games | sets
    what: str            # line | odds | ladder_odds | ladder_gone | ladder_new | main_set
    phase: str           # prematch | live
    main: bool = True    # основная фора или линия из лестницы
    old_line: Optional[float] = None
    new_line: Optional[float] = None
    old_price: Optional[float] = None
    new_price: Optional[float] = None
    side: str = ""       # "" | 1 | 2 (для лестницы: чья сторона)
    # зеркальная сторона (Ф2) для смены основной линии — нужна для
    # конкретной подсказки «какая фора/кэф/игрок выиграет»
    f2_line: Optional[float] = None
    f2_price: Optional[float] = None
    start_ts: Optional[int] = None
    live_score: str = ""
    event_id: int = 0
    analysis: Optional[Dict[str, Any]] = None

    KIND_RU = {"games": "ГЕЙМЫ", "sets": "СЕТЫ"}

    @property
    def kind_ru(self) -> str:
        return self.KIND_RU.get(self.kind, self.kind)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ts": self.ts, "tree_id": self.tree_id, "event_id": self.event_id,
            "players": self.players, "tournament": self.tournament,
            "kind": self.kind, "what": self.what, "phase": self.phase,
            "main": self.main,
            "old_line": self.old_line, "new_line": self.new_line,
            "old_price": self.old_price, "new_price": self.new_price,
            "side": self.side, "f2_line": self.f2_line, "f2_price": self.f2_price,
            "start_ts": self.start_ts,
            "live_score": self.live_score,
        }
