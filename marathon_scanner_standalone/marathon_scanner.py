#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""АВТОНОМНЫЙ СКАНЕР ФОР MARATHONBET — ТЕННИС (один файл, без зависимостей).

Следит за изменениями ФОР (геймы и сеты) на странице тенниса Marathonbet
и в лайве, пишет ТОЛЬКО изменения фор в дневные файлы по датам,
в конце каждого матча показывает результат (счёт + покрытие фор),
сохраняет итоговый анализ по каждому матчу (какая фора выиграла) и
подсказывает при повторении уже встречавшихся ситуаций — конкретно:
какая фора на какого игрока и с каким кэфом чаще выигрывала.

Нужен только Python 3.9+ — внешних пакетов НЕТ, pip install не требуется.

КОМАНДЫ:
    python3 marathon_scanner.py --selftest           офлайн-проверка (49 тестов)
    python3 marathon_scanner.py --once               один цикл сканирования
    python3 marathon_scanner.py --hints-only         обновить ТОЛЬКО табло
                                                     подсказок (лёгкий запуск:
                                                     один опрос линии, без
                                                     записи истории и состояний)
    python3 marathon_scanner.py                       вечный цикл (Ctrl+C — стоп)
    python3 marathon_scanner.py --status              сводка по состоянию
    sudo python3 marathon_scanner.py --setup          установить службу + автозапуск
    sudo python3 marathon_scanner.py --setup --dest /другой/каталог
    sudo python3 marathon_scanner.py --uninstall      остановить и снять службу
    python3 marathon_scanner.py --telegram ТОКЕН CHAT_ID   подключить бота
    python3 marathon_scanner.py --test-telegram      проверить бота

ФАЙЛЫ (появляются рядом с программой, в data/):
    data/изменения_фор/ГГГГ-ММ-ДД.txt   — только изменения фор
    data/результаты/ГГГГ-ММ-ДД.txt      — счёт + ПОКРЫТА / НЕ ПОКРЫТА / ВОЗВРАТ
    data/анализ/ГГГГ-ММ-ДД.txt           — итоговый анализ по каждому матчу:
                                           счёт, победитель, какая фора
                                           выиграла (исход каждого движения)
    data/подсказки/ГГГГ-ММ-ДД.txt         — ТАБЛО ПОДСКАЗОК игрового дня:
                                           только матчи, которые идут сейчас
                                           или стартуют сегодня; по каждому —
                                           конкретная подсказка (≥65% / ≤35%:
                                           какая фора на какого игрока и с
                                           каким кэфом чаще выигрывала)
    data/history.jsonl                   — машинная история (для подсказок)
    data/state.json                      — текущее состояние матчей

НАСТРОЙКА (по желанию): рядом с программой правьте config.json (создаётся
сам при первом запуске или --setup) — интервал опроса, Telegram-бот,
пороги движений кэфов. После правки: sudo systemctl restart marathon-scanner.

Данные берутся с публичных страниц marathonbet.ru (браузерный User-Agent,
паузы между запросами): листинги прематча и лайва тенниса, страницы матчей
(лестницы фор по геймам и сетам) и API результатов.
"""


# --- импорты стандартной библиотеки (единственная зависимость — сам Python) ---
import time
from dataclasses import dataclass, field
from typing import Optional, Dict, Any
import gzip
import json
import logging
import re
import urllib.error
import urllib.request
import zlib
from typing import Dict, List, Optional
from datetime import datetime, timedelta
from collections import defaultdict
from datetime import datetime
from typing import Dict, Any, List, Optional
import os
import tempfile
from typing import Dict, Any, Optional
import sys
from typing import List, Optional
import html as _html
import shutil
from zoneinfo import ZoneInfo
import argparse

log = logging.getLogger("scanner")


# ============================================================================
#  МОДЕЛИ ДАННЫХ
# ============================================================================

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

# ============================================================================
#  HTTP-КЛИЕНТ И ПАРСЕРЫ MARATHONBET (стандартная библиотека)
# ============================================================================

log = logging.getLogger("mbapi")

BASE = "https://www.marathonbet.ru"

DEFAULT_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
}

# ---------------------------------------------------------------- регэкспы

# Начало блока матча в листинге
RE_EVENT_DIV = re.compile(
    r'<div class="bg coupon-row" data-event-eventId="(\d+)"\s+'
    r'data-event-treeId="(\d+)"\s+'
    r'data-event-name="([^"]*)"\s+'
    r'data-live="(true|false)"(.*?)>',
    re.S,
)
# Игроки в блоке
RE_PLAYERS = re.compile(r'data-ellipsis=\'{"content": \{"text": "([^"]+)"\}\}\'')
# Время старта
RE_DATE = re.compile(r'<div class="date-wrapper">\s*([^<]+?)\s*</div>')
# Основная фора в листинге: (±X.X)<br/><span ... data-selection-price="Y"
RE_HANDICAP_CELL = re.compile(
    r'data-market-type="HANDICAP"[^>]*>\s*\(?\s*([+\-][\d.]+)\s*\)?<br/>\s*'
    r'<span[^>]*data-selection-price="([\d.]+)"',
    re.S,
)
# Текущий счёт в лайве: весь текст первого div cl-left (без тегов)
RE_LIVE_SCORE = re.compile(
    r'class="cl-left[^"]*"[^>]*>(.*?)</div>', re.S)
RE_TAG = re.compile(r"<[^>]+>")

# Заголовок категории (турнир)
RE_CATEGORY = re.compile(
    r'<div class="category-container"[^>]*data-category-treeId="(\d+)"(.*?)'
    r'(?=<div class="category-container"|\Z)',
    re.S,
)
RE_CATEGORY_LABEL = re.compile(
    r'<h2[^>]*class="category-label[^"]*"[^>]*>(.*?)</h2>', re.S)
RE_SPAN_TEXT = re.compile(r'<span[^>]*>\s*([^<]+?)\s*</span>')

# Ячейка рынка из лестницы (страница матча, доп. рынки)
# ключ вида 30527477@To_Win_Match_With_Handicap_By_Games15.HB_H
RE_LADDER_CELL = re.compile(
    r'<div class="coeff-value">\s*\(([+\-]?[\d.]+)\)\s*</div>\s*'
    r'<div class="coeff-price">\s*<span[^>]*?'
    r'data-selection-price="([\d.]+)"[^>]*?'
    r'data-selection-key="(\d+)@([A-Za-z_]+?)\d*\.(HB_H|HB_A)"',
    re.S,
)

MONTHS = {
    "янв": 1, "фев": 2, "мар": 3, "апр": 4, "май": 5, "июн": 6,
    "июл": 7, "авг": 8, "сен": 9, "окт": 10, "ноя": 11, "дек": 12,
}


def _html_unescape(s: str) -> str:
    return (s.replace("&amp;", "&").replace("&quot;", '"')
            .replace("&#39;", "'").replace("&lt;", "<").replace("&gt;", ">"))


def http_request(method: str, url: str, headers: Optional[dict] = None,
                 body: Optional[bytes] = None, timeout: float = 30):
    """HTTP-запрос на стандартной библиотеке (внешних зависимостей нет).

    Возвращает (status_code, text). Распаковывает gzip/deflate-ответы.
    """
    req = urllib.request.Request(url, data=body, method=method.upper())
    for k, v in DEFAULT_HEADERS.items():
        req.add_header(k, v)
    if headers:
        for k, v in headers.items():
            req.add_header(k, v)
    req.add_header("Accept-Encoding", "gzip, deflate")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = resp.status
            raw = resp.read()
            enc = (resp.headers.get("Content-Encoding") or "").lower()
    except urllib.error.HTTPError as e:
        status = e.code
        try:
            raw = e.read()
        except Exception:
            raw = b""
        enc = ""
    try:
        if enc == "gzip" or raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        elif enc == "deflate":
            raw = zlib.decompress(raw)
    except (OSError, zlib.error):
        pass
    return status, raw.decode("utf-8", errors="replace")


def parse_start_ts(text: str, now_struct, tz) -> Optional[int]:
    """'19:00' (сегодня) или '30 ноя 11:30' -> unix ts (в зоне сайта, МСК)."""
    import datetime as dt
    text = text.strip()
    m = re.match(r"^(\d{1,2}) (\S{3}) (\d{1,2}):(\d{2})$", text)
    try:
        if m:
            day, mon_s, hh, mm = m.group(1), m.group(2), int(m.group(3)), int(m.group(4))
            mon = MONTHS.get(mon_s.lower())
            if not mon:
                return None
            year = now_struct.year
            # если месяц уже прошёл — матчи показывают и на следующий год
            base = dt.datetime(year, mon, int(day), hh, mm, tzinfo=tz)
            if (base - dt.datetime.now(tz)).total_seconds() < -30 * 86400:
                base = dt.datetime(year + 1, mon, int(day), hh, mm, tzinfo=tz)
            return int(base.timestamp())
        m = re.match(r"^(\d{1,2}):(\d{2})$", text)
        if m:
            base = dt.datetime(now_struct.year, now_struct.month, now_struct.day,
                              int(m.group(1)), int(m.group(2)), tzinfo=tz)
            return int(base.timestamp())
    except Exception:
        return None
    return None


def parse_listing(html: str, tz) -> Dict[int, MatchSnapshot]:
    """Разбор листинга (прематч или лайв) -> {tree_id: MatchSnapshot}."""
    import datetime as dt
    now = dt.datetime.now(tz)
    # позиции категорий (турниров)
    cat_positions = []  # (pos, name)
    for m in RE_CATEGORY.finditer(html):
        lm = RE_CATEGORY_LABEL.search(m.group(2))
        if lm:
            name = " ".join(t for t in RE_SPAN_TEXT.findall(lm.group(1)))
            cat_positions.append((m.start(), name.strip()))
    events: Dict[int, MatchSnapshot] = {}
    matches = list(RE_EVENT_DIV.finditer(html))
    for i, m in enumerate(matches):
        event_id, tree_id, event_name, live_flag = (
            int(m.group(1)), int(m.group(2)), _html_unescape(m.group(3)), m.group(4))
        # границы блока
        block_start = m.start()
        block_end = matches[i + 1].start() if i + 1 < len(matches) else len(html)
        block = html[block_start:block_end]
        # ближайшая категория слева
        tournament = ""
        for pos, name in cat_positions:
            if pos < block_start:
                tournament = name
        snap = MatchSnapshot(tree_id=tree_id, event_id=event_id, live=(live_flag == "true"))
        snap.tournament = tournament
        # игроки: из data-ellipsis (надёжнее), иначе из data-event-name
        players = [p for p in RE_PLAYERS.findall(block)]
        players = [_html_unescape(p) for p in players][:2]
        if len(players) == 2:
            snap.players = players
        else:
            parts = [p.strip() for p in event_name.split(" - ")]
            snap.players = parts if 1 <= len(parts) <= 2 else [event_name]
        # время старта
        dates = RE_DATE.findall(block)
        if dates:
            snap.start_ts = parse_start_ts(dates[0], now, tz)
        # текущий счёт (лайв): весь текст из блока cl-left
        sc = RE_LIVE_SCORE.search(block)
        if sc:
            inner = RE_TAG.sub(" ", sc.group(1).replace("<img", " <img"))
            score = " ".join(inner.split())
            score = score.replace("( ", "(").replace(" )", ")")
            if score and score != "0:0":
                snap.live_score = score
        # основная фора (2 ячейки: Ф1 и Ф2)
        hc = RE_HANDICAP_CELL.findall(block)
        if len(hc) >= 2:
            snap.main_quote = Quote(
                f1_line=float(hc[0][0]), f1_price=float(hc[0][1]),
                f2_line=float(hc[1][0]), f2_price=float(hc[1][1]),
                ts=int(time.time()),
            )
        elif len(hc) == 1:
            snap.main_quote = Quote(f1_line=float(hc[0][0]),
                                     f1_price=float(hc[0][1]), ts=int(time.time()))
        # путь события (только прематч)
        pm = re.search(r'data-event-path="([^"]+)"', block)
        if pm:
            snap.event_path = _html_unescape(pm.group(1))
        events[tree_id] = snap
    return events


# семейства рынков фор, которые отслеживаем (match-level)
LADDER_FAMILIES = {
    "To_Win_Match_With_Handicap_By_Games": "games",
    "To_Win_Match_With_Handicap_By_Sets": "sets",
}


def parse_event_ladder(html: str) -> Dict[str, Dict[str, Dict[str, float]]]:
    """Разбор страницы матча -> {'games': {'-3.5': {'h': 1.85, 'a': 1.95}}, 'sets': {...}}

    Линия хранится в перспективе игрока 1 (Ф1). Ячейка HB_H даёт линию Ф1,
    ячейка HB_A — зеркальную линию Ф2, которая переводится в линию Ф1
    сменой знака. Дополнительно захватывается главная фора по геймам
    из основной таблицы рынка (формат '(±X.X)<br/>' в ячейках HANDICAP).
    """
    ladder: Dict[str, Dict[str, Dict[str, float]]] = {"games": {}, "sets": {}}
    for line_s, price_s, _ev_id, family, side in RE_LADDER_CELL.findall(html):
        kind = LADDER_FAMILIES.get(family)
        if not kind:
            continue
        try:
            line = float(line_s)
            price = float(price_s)
        except ValueError:
            continue
        if side == "HB_A":
            line = -line
        cell = ladder[kind].setdefault(f"{line:g}", {"h": None, "a": None})
        cell["h" if side == "HB_H" else "a"] = price
    # главная фора по геймам из основной таблицы (первые 2 ячейки: Ф1, Ф2)
    hc = RE_HANDICAP_CELL.findall(html)
    if len(hc) >= 2:
        try:
            f1_line, f1_price = float(hc[0][0]), float(hc[0][1])
            f2_line, f2_price = float(hc[1][0]), float(hc[1][1])
            cell = ladder["games"].setdefault(f"{f1_line:g}", {"h": None, "a": None})
            cell["h"] = f1_price
            cell["a"] = f2_price
        except ValueError:
            pass
    return ladder


def main_set_line(ladder: Dict[str, Dict[str, Dict[str, float]]]):
    """Главная фора по сетам = линия с максимально сбалансированными кэфами."""
    sets = ladder.get("sets") or {}
    best, best_gap = None, None
    for line, cell in sets.items():
        if cell.get("h") and cell.get("a"):
            gap = abs(cell["h"] - cell["a"])
            if best_gap is None or gap < best_gap:
                best, best_gap = (line, cell), gap
    return best


def _name_tokens(s: str) -> frozenset:
    """Токены имени: всё кроме букв/цифр — разделители."""
    return frozenset(t for t in re.split(r"[^а-яa-zё0-9]+", s) if t)


def player_norm(name: str):
    """Нормализация имени игрока → (инициал, все_токены, токены_фамилии).

    Понимает форматы:
      «Гильен Меса, Альваро» — листинг (фамилия, имя)
      «А.Гильен Меса»        — дерево результатов (инициал. фамилия)
    """
    s = (name or "").strip().lower().replace("ё", "е")
    s = re.sub(r"\s+", " ", s)
    surname, first = s, ""
    if "," in s:
        surname, _, first = s.partition(",")
    else:
        m = re.match(r"^([а-яa-z])\s*\.\s*(.+)$", s)
        if m:
            first, surname = m.group(1), m.group(2)
    surname = surname.replace("ё", "е")
    atoks = _name_tokens(s)
    stoks = frozenset(t for t in _name_tokens(surname) if len(t) > 1)
    init = ""
    if first:
        parts = [p for p in re.split(r"[^а-яa-z]", first.strip()) if p]
        init = parts[0][:1] if parts else ""
    return init, atoks, stoks


def players_match(a: str, b: str) -> bool:
    """Одно ли это имя игрока в разных форматах (листинг ↔ дерево результатов)."""
    return _norm_match(player_norm(a), player_norm(b))


def _norm_match(na, nb) -> bool:
    """Сравнение ПРЕДВЫЧИСЛЕННЫХ нормализованных имён (быстро)."""
    (ia, ta, sa), (ib, tb, sb) = na, nb
    if ta and ta == tb:
        return True
    return bool(sa) and sa == sb and (not ia or not ib or ia == ib)


class MarathonClient:
    def __init__(self, config: dict):
        self.config = config
        self.timeout = config.get("http_timeout_sec", 30)
        self.retries = config.get("http_retries", 3)
        self._resulttree_cache: Optional[dict] = None
        self._resulttree_by_name: Optional[dict] = None
        self._resulttree_ts = 0.0

    # ------------------------------------------------------------ базовые
    def _get(self, url: str, referer: Optional[str] = None) -> str:
        headers = {}
        if referer:
            headers["Referer"] = referer
        last_err = None
        for attempt in range(self.retries):
            try:
                status, text = http_request("GET", url, headers=headers,
                                            timeout=self.timeout)
                if status == 200 and text:
                    return text
                last_err = f"HTTP {status}"
            except Exception as e:
                last_err = str(e)
            time.sleep(1.5 * (attempt + 1))
        raise RuntimeError(f"GET {url}: {last_err}")

    # ------------------------------------------------------ публичные методы
    def fetch_prematch(self) -> Dict[int, MatchSnapshot]:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(self.config.get("timezone", "Europe/Moscow"))
        url = self.config.get("prematch_url",
                              BASE + "/su/betting/Tennis+-+2398?interval=ALL_TIME")
        html = self._get(url, referer=BASE + "/su/")
        return parse_listing(html, tz)

    def fetch_live(self) -> Dict[int, MatchSnapshot]:
        import datetime as dt
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(self.config.get("timezone", "Europe/Moscow"))
        url = self.config.get("live_url", BASE + "/su/live/22723")
        try:
            html = self._get(url, referer=BASE + "/su/")
            events = parse_listing(html, tz)
        except RuntimeError:
            # возможно, id лайв-страницы тенниса сменился — ищем заново
            url2 = self.discover_live_url()
            if not url2 or url2 == url:
                raise
            self.config["live_url"] = url2
            html = self._get(url2, referer=BASE + "/su/")
            events = parse_listing(html, tz)
        for snap in events.values():
            snap.live = True
        return events

    def discover_live_url(self) -> Optional[str]:
        """Поиск ссылки на лайв-теннис через страницу /su/live/popular."""
        try:
            html = self._get(BASE + "/su/live/popular", referer=BASE + "/su/")
            m = re.search(r'href="(/su/live/\d+)"[^>]*>\s*(?:<span[^>]*>)?\s*Теннис', html)
            if m:
                return BASE + m.group(1)
            m = re.search(r'Теннис[^<]{0,40}?<a[^>]*href="(/su/live/\d+)"', html)
            if m:
                return BASE + m.group(1)
        except Exception as e:
            log.warning("discover_live_url: %s", e)
        return None

    def event_page_url(self, snap: MatchSnapshot, live: bool) -> str:
        if live or not snap.event_path:
            return f"{BASE}/su/live/{snap.tree_id}"
        return f"{BASE}/su/betting/{snap.event_path}"

    def fetch_event_ladder(self, snap: MatchSnapshot, live: bool):
        """Все линии фор события -> {'games': {...}, 'sets': {...}}."""
        url = self.event_page_url(snap, live)
        html = self._get(url, referer=BASE + "/su/")
        return parse_event_ladder(html)

    # ------------------------------------------------------------- результаты
    def fetch_resulttree(self, force: bool = False) -> Dict[int, dict]:
        """{tree_id: {'name':..., 'date':..., 'score': '2:0 (7:6, 6:4)'}}.

        Дерево тяжёлое (~7 МБ), поэтому кэшируется на resulttree_cache_sec.
        """
        cache = self.config.get("resulttree_cache_sec", 600)
        if not force and self._resulttree_cache and \
                time.time() - self._resulttree_ts < cache:
            return self._resulttree_cache
        tree = None
        last_err = None
        for attempt in range(self.retries):
            try:
                status, text = http_request(
                    "POST", BASE + "/su/react/unionresults/resulttree",
                    headers={"Content-Type": "application/json",
                             "Accept": "application/json",
                             "X-Requested-With": "XMLHttpRequest",
                             "Referer": BASE + "/su/unionresults.htm"},
                    body=b"{}",
                    timeout=max(self.timeout, 60),
                )
                if status == 200:
                    tree = json.loads(text)
                    break
                last_err = f"HTTP {status}"
            except Exception as e:
                last_err = str(e)
            time.sleep(2 * (attempt + 1))
        if tree is None:
            raise RuntimeError(f"resulttree: {last_err}")
        out: Dict[int, dict] = {}

        def walk(node):
            childs = node.get("childs") or []
            for ch in childs:
                walk(ch)
            if node.get("scores") is not None:
                score = ""
                try:
                    s0 = (node["scores"] or [""])[0]
                    if isinstance(s0, dict):
                        score = str(s0.get("value", ""))
                    else:
                        score = str(s0)
                except (IndexError, TypeError):
                    score = ""
                out[int(node["treeId"])] = {
                    "name": node.get("name", ""),
                    "date": node.get("date"),
                    "score": score,
                }

        root = tree.get("root") or {}
        for sport in root.get("childs") or []:
            walk(sport)
        self._resulttree_cache = out
        self._resulttree_ts = time.time()
        self._build_resulttree_index()
        return out

    def _build_resulttree_index(self):
        """Индекс дерева результатов для поиска по именам игроков.

        treeId в дереве результатов НЕ совпадает с treeId листингов, поэтому
        результаты ищутся по именам игроков (± время старта матча).
        Имена преднормализуются один раз — поиск по 40k+ записей быстрый.
        """
        entries = []
        for tid, info in (self._resulttree_cache or {}).items():
            parts = re.split(r"\s+-\s+", info.get("name") or "")
            if len(parts) != 2 or not info.get("score"):
                continue
            entries.append({
                "tree_id": tid, "name": info["name"], "date": info.get("date"),
                "score": info["score"],
                "norm": (player_norm(parts[0]), player_norm(parts[1])),
            })
        self._resulttree_by_name = entries

    def resulttree_find(self, players: list, start_ts=None) -> Optional[dict]:
        """Найти результат матча по именам игроков (и времени старта).

        Возвращает {tree_id, name, date, score} или None. Если под имя подходит
        несколько матчей — выбирается ближайший по времени старта; без времени
        старта неоднозначный матч не подхватывается (чтобы не путать партии).
        """
        if self._resulttree_by_name is None:
            self.fetch_resulttree()  # заодно строит индекс
        if not players or len(players) < 2:
            return None
        t0 = player_norm(str(players[0]))
        t1 = player_norm(str(players[1]))
        candidates = []
        for e in (self._resulttree_by_name or []):
            na, nb = e["norm"]
            if (_norm_match(t0, na) and _norm_match(t1, nb)) or \
                    (_norm_match(t0, nb) and _norm_match(t1, na)):
                candidates.append(e)
        if not candidates:
            return None
        if start_ts:
            close = [c for c in candidates
                     if c.get("date") and abs(int(c["date"]) - int(start_ts)) <= 3 * 3600]
            if close:
                candidates = close
            candidates.sort(
                key=lambda c: abs(int(c.get("date") or 0) - int(start_ts)))
            return candidates[0]
        if len(candidates) == 1:
            return candidates[0]
        return None  # неоднозначно и без времени старта — не угадываем


# ------------------------------------------------------------- счёт и покрытие

def parse_score(score: str):
    """'2:0 (7:6, 6:4)' -> (sets=(2,0), games=(13,10) or None)."""
    if not score:
        return None, None
    m = re.match(r"\s*(\d+)\s*:\s*(\d+)", score)
    if not m:
        return None, None
    sets = (int(m.group(1)), int(m.group(2)))
    games = None
    gm = re.findall(r"(\d+)\s*:\s*(\d+)", score[score.find("("):] if "(" in score else "")
    if gm:
        g1 = sum(int(a) for a, b in gm)
        g2 = sum(int(b) for a, b in gm)
        games = (g1, g2)
    return sets, games


def cover_status(line_for_p1: float, s1: int, s2: int) -> str:
    """Покрытие форы Ф1=line: covered / push / lost."""
    margin = (s1 + line_for_p1) - s2
    if margin > 1e-9:
        return "covered"
    if abs(margin) < 1e-9:
        return "push"
    return "lost"


COVER_RU = {"covered": "ПОКРЫТА", "push": "ВОЗВРАТ", "lost": "НЕ ПОКРЫТА"}

# ============================================================================
#  ТРЕКЕР: ЖИЗНЕННЫЙ ЦИКЛ МАТЧА + ДЕТЕКЦИЯ ИЗМЕНЕНИЙ ФОР
# ============================================================================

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
        old_set = main_set_line(old_ladder) if old_ladder.get("sets") else None
        new_set = main_set_line(ladder)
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
        mset = main_set_line(st.ladder or {})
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
        mset = main_set_line(st.ladder or {})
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

# ============================================================================
#  АНАЛИЗАТОР: «УЖЕ БЫЛО?» + ПОДСКАЗКИ В ПРОЦЕНТАХ + ТАБЛО ПОДСКАЗОК
# ============================================================================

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

# ============================================================================
#  ХРАНЕНИЕ: ДНЕВНЫЕ TXT, ТАБЛО ПОДСКАЗОК, ИСТОРИЯ, СОСТОЯНИЕ
# ============================================================================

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

# ============================================================================
#  ОПОВЕЩЕНИЯ: ЦВЕТНАЯ КОНСОЛЬ + TELEGRAM
# ============================================================================

log = logging.getLogger("notifier")



def _esc(s: str) -> str:
    return _html.escape(str(s), quote=False)

# ------------------------------------------------------------------ цвета
RESET = "\033[0m"
RED = "\033[1;31m"
GREEN = "\033[1;32m"
YELLOW = "\033[1;33m"
CYAN = "\033[36m"
MAGENTA = "\033[1;35m"
BOLD = "\033[1m"
DIM = "\033[2m"


class ConsoleNotifier:
    def __init__(self, colors: bool = True):
        self.colors = colors and sys.stdout.isatty() or colors

    def _c(self, s: str, color: str) -> str:
        return f"{color}{s}{RESET}" if self.colors else s

    def info(self, msg: str):
        print(self._c(msg, CYAN), flush=True)

    def ok(self, msg: str):
        print(self._c(msg, GREEN), flush=True)

    def warn(self, msg: str):
        print(self._c(msg, YELLOW), flush=True)

    def change(self, change, hint_lines: List[str]):
        """Красивый вывод изменения форы в консоль."""
        head = self._c(
            f"ФОРА {change.kind_ru} | "
            + self._c_what(change), MAGENTA)
        print(self._c("─" * 72, DIM), flush=True)
        print(head, flush=True)
        print(f"  Матч : {' — '.join(p.split(',')[0] for p in change.players)}"
              + (f"   {change.tournament}" if change.tournament else ""), flush=True)
        ctx = []
        if change.start_ts:
            import datetime as dt
            from zoneinfo import ZoneInfo
            try:
                ctx.append("старт " + dt.datetime.fromtimestamp(
                    change.start_ts, ZoneInfo("Europe/Moscow")).strftime("%d.%m %H:%M"))
            except Exception:
                pass
        if change.phase == "live" and change.live_score:
            ctx.append("счёт " + change.live_score)
        if ctx:
            print("  " + " | ".join(ctx), flush=True)
        old_l = f"{change.old_line:+g}" if change.old_line is not None else "—"
        new_l = f"{change.new_line:+g}" if change.new_line is not None else "—"
        old_p = f"{change.old_price:g}" if change.old_price is not None else "—"
        new_p = f"{change.new_price:g}" if change.new_price is not None else "—"
        if change.what in ("odds", "ladder_odds"):
            side_ru = {"1": " (Ф1)", "2": " (Ф2)", "": ""}.get(change.side, "")
            print(f"  Линия: {self._c(old_l + side_ru, BOLD)}"
                  f"   кэф {old_p} → {new_p}", flush=True)
        else:
            print(f"  Фора : {self._c(old_l + ' → ' + new_l, BOLD)}"
                  f"   (кэф {old_p} → {new_p})", flush=True)
        for h in hint_lines:
            print(self._c("  " + h, YELLOW), flush=True)
        print(self._c("─" * 72, DIM), flush=True)

    def _c_what(self, change) -> str:
        return {
            "line": "СМЕНА ЛИНИИ (основная)",
            "odds": "ДВИЖЕНИЕ КЭФА (основная)",
            "main_set": "СМЕНА ЛИНИИ (сеты)",
            "ladder_odds": "ДВИЖЕНИЕ КЭФА (лестница)",
            "ladder_new": "НОВАЯ ЛИНИЯ",
            "ladder_gone": "ЛИНИЯ УШЛА",
        }.get(change.what, change.what)


class TelegramNotifier:
    """Отправка сообщений в Telegram через Bot API."""

    def __init__(self, bot_token: str, chat_id: str, enabled: bool = True):
        self.enabled = enabled and bool(bot_token and chat_id)
        self.token = bot_token
        self.chat_id = chat_id

    def _send(self, text: str):
        if not self.enabled:
            return False
        url = f"https://api.telegram.org/bot{self.token}/sendMessage"
        payload = json.dumps({
            "chat_id": self.chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }).encode("utf-8")
        for attempt in range(3):
            try:
                status, body = http_request(
                    "POST", url,
                    headers={"Content-Type": "application/json"},
                    body=payload, timeout=15)
                if status == 200:
                    return True
                if status == 429:
                    try:
                        retry = int(json.loads(body).get(
                            "parameters", {}).get("retry_after", 3))
                    except Exception:
                        retry = 3
                    time.sleep(retry)
                    continue
                log.warning("Telegram HTTP %s: %s", status, body[:200])
                return False
            except Exception as e:
                log.warning("Telegram error: %s", e)
                time.sleep(2)
        return False

    # ------------------------------------------------------------ сообщения
    def send_change(self, change, hint_lines: List[str]) -> bool:
        what_ru = {
            "line": "СМЕНА ЛИНИИ (основная)",
            "odds": "ДВИЖЕНИЕ КЭФА",
            "main_set": "СМЕНА ЛИНИИ (сеты)",
            "ladder_odds": "ДВИЖ. КЭФА (лестница)",
            "ladder_new": "НОВАЯ ЛИНИЯ",
            "ladder_gone": "ЛИНИЯ УШЛА",
        }.get(change.what, change.what)
        old_l = f"{change.old_line:+g}" if change.old_line is not None else "—"
        new_l = f"{change.new_line:+g}" if change.new_line is not None else "—"
        old_p = f"{change.old_price:g}" if change.old_price is not None else "—"
        new_p = f"{change.new_price:g}" if change.new_price is not None else "—"
        ph_ru = {"prematch": "прематч", "live": "лайв"}.get(change.phase, change.phase)
        msg = [f"🎯 <b>{_esc(what_ru)} — ФОРА ({change.kind_ru.lower()})</b> [{ph_ru}]"]
        msg.append("🎾 " + _esc(" — ".join(p.split(",")[0] for p in change.players))
                   + (f"\n📍 {_esc(change.tournament)}" if change.tournament else ""))
        ctx = []
        if change.start_ts:
            import datetime as dt
            from zoneinfo import ZoneInfo
            try:
                ctx.append("старт " + dt.datetime.fromtimestamp(
                    change.start_ts, ZoneInfo("Europe/Moscow")).strftime("%d.%m %H:%M"))
            except Exception:
                pass
        if change.phase == "live" and change.live_score:
            ctx.append("счёт " + change.live_score)
        if ctx:
            msg.append("⏱ " + " | ".join(ctx))
        msg.append(f"📊 Фора: <b>{old_l} → {new_l}</b> (кэф {old_p} → {new_p})")
        for h in hint_lines:
            msg.append(_esc(h))
        return self._send("\n".join(msg))

    def send_result(self, st, result) -> bool:
        vs = _esc(" — ".join(p.split(",")[0] for p in (st.players or ["?", "?"])))
        msg = [f"🏁 <b>МАТЧ ОКОНЧЕН</b> — {vs}"]
        if st.tournament:
            msg.append(f"📍 {_esc(st.tournament)}")
        msg.append(f"📈 Счёт: <b>{_esc(result.get('score', '?'))}</b>")
        for line_info in (result.get("cover") or []):
            msg.append("• " + _esc(line_info))
        return self._send("\n".join(msg))

    def send_info(self, text: str) -> bool:
        return self._send(text)


class Notifier:
    """Консоль + Telegram вместе."""

    def __init__(self, console: ConsoleNotifier, telegram: Optional[TelegramNotifier]):
        self.console = console
        self.tg = telegram

    def change(self, change, hint_lines: List[str]):
        self.console.change(change, hint_lines)
        if self.tg and self.tg.enabled:
            self.tg.send_change(change, hint_lines)

    def result(self, st, result):
        vs = " — ".join(p.split(",")[0] for p in (st.players or ["?", "?"]))
        self.console.ok(f"🏁 МАТЧ ОКОНЧЕН: {vs} | счёт {result.get('score', '?')}")
        for line_info in (result.get("cover") or []):
            print("    " + line_info, flush=True)
        if self.tg and self.tg.enabled:
            self.tg.send_result(st, result)

    def info(self, msg: str):
        self.console.info(msg)

    def warn(self, msg: str):
        self.console.warn(msg)

# ============================================================================
#  ВСТРОЕННЫЕ ФИКССТУРЫ: сохранённые реальные страницы (для --selftest)
# ============================================================================
import base64 as _b64
import gzip as _gzip

FIXTURES_B64 = {
    "prematch_listing.html": (
        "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"
        "X+vX3z51G/rdutC+1Kq/hvFTv8vH642Nd94+defaa+dbN9Zb+saS06i9ttSHeemvrF/f4r/1hhGv+zwer1atfZGPk3N7Deap"
        "e+OtSwSf1zTS7lE4s+Lzeam1cu76LdKPprEF/VJXXntzs7se/s6layvalc3oXbD02BhG7d0yFFxO6N/6O8jpQ9/aDdNQ2Vie"
        "h3mCOm80Vi5q//TOhbP+jbfObtXPnW9B286vrF/aXHmr1b9hK+0z8XuX629faa8gdu+nG0oNfremYbxcuXvbbQnYWFZgXjs3"
        "rkFd0P538HuLjLtvIkddab+52Dn3bgPe5Usr6MoGtK1146K9uLh4rvla/eKbPdO4BWX7eByvn2v1brzlqPWLytXm4okTs5EM"
        "fq0JcqizNSyGyYYcr9tn3sXyDoToVrfncZUM3ivfAGlLVrsz/Q4cDKoX/W4N1g6qiMLbfaLkuXRG1EfAwhrpSV5vhzsa4Wev"
        "8BPPOXbgoZqk5F5txFFk1MGMHOWx+iB2IGt23/JWFqFhW3BGTm5q12Gv1PLOerA3JbstfoRe9X0YldhhOtw0kbVq9h5ZT9+A"
        "3005xOCT3Sk4aF67ckE46+HWrOOt9TIslvjAHtuF01vV2VALk9x/U1Vr08X6U3G1OfXOpdl7r2LV7c9/fhLreKtUnQsfJen4"
        "31Uq0jnfX2t5EmzBpItuG36lI1UqXBtM1L7SaW8VtgYS7DrdC+4WFHHbdanX8KS1Hjy32m+TA608I92Bfa1/R+YFTwxf+ud/"
        "ln72c2hT+Bip5MjR96IS8ka/2zjidtb66zBp3aOv3psJW4GXZsmt38SwhbZKPV+aAyg1vfoc/DqpaK5G1ZBzC/gWeQI+vjcj"
        "zfHn5o5Fjy3gGyECUu7PSPeOvhobuHBkjoQdOHJnob7QXWgtNI++d+dnrZ+fwP/553+GTuIPtDfvza311mU4d3Z6c8fgQCnB"
        "q+AdOSqveT188DtydIEg9Bgpdqs7Bz+66Xak1RN1XORMyyNDAecWdw2D+0j36M+Uny/cgts1OPL1PFYCri/UWydaf3diLhrO"
        "uX+Ye6V1Ym6+dWxu7tVbsotPuCcwbuBLt1M7MSdu7dYIHGAc1ykY5Jq/XqVt+odmHWppztdbr67K8BLhdw9QJjdhuDs9qjo+"
        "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"
        "b91kI9x6It4t6tS4X5INX1Kjydjf6MRNrvS6V0TvxCe56/NbbfmEhIxjK9XC5j/EtVAjoWkhSZjl7I+tKsLlaPCFpCSCb4IH"
        "wX0neBTsOsNbwd+Cx9K9JBxFQ5bCee5yWwwzIWejxnfzI1e6/Y58/uJ4qqNPbZ/vX3l2Tf/LRFDZKJjRBdvvBQm+DGtC3x/e"
        "srib5NWAI6+GDU3zAhjF+egLI0B2odsVo9eys5y3UT2R4pV5sT2INv6j+ku9C5dSB00NFnogWB10xf+uiEf6mr5pVy866iUs"
        "7qzojH5j/3SZLjsyDu54919+uuw5ngOgIzZd6GxtiQspXtzLzr9c3trux7fw2rVr7jWkbiH0PG9NHFYdXkofjujBaQAccoo4"
        "4JT497LTH/S6lwQArm2Kqxf9Kaes7fWWuJA9ycfJ9edz8kCJHqWv3MgLGu+h3qzRlRQ3rd07J97dl9rnNjqtre7FZbPy7vcV"
        "XeiEjJU6f+k69Tj4TkDjRzG2/aBq2O+uOAIo38ha9nKsC+6Jh0eZAD0c3nbEUyQrRdx3n1u7kmbcQpYh/iW5clc/o79JtnO2"
        "u06/I+mMy90NMZCvb3VlhKN+zF55OX5KdetxmOpsX21tdTYm320Z6y5GDFUXQ2x4NLw9/IN1LeboEmx3z8WLmH5h3z+QHd0d"
        "/k7066HopOjP32RleNnjR9KDzJFjwvC3YttdGew/h91sb5y7IOY559uD4t7+SbyylVai7+qKM/yNBHDwte6q6vY3w3eCr8XW"
        "3eDRHN1V2b2tzpVzF+W0sbV1rt3rdXvFyJb1hkT/vhfg/V3woxzq5QfZ4QfBruuMgL6EwN/Url+r7eoBkBu/F43vzdFV6Yvf"
        "EzA/N9CT5GK0K6iLGcBb6jm+LaZtu8M7jrrbX4tL87b+85aUNKSoof9Qj37w2BHd31U5L49EQznzuzW8M/Iaiveq2PowGj4+"
        "Cz4SaHtb/CEv6jtOeH3vipsSziG/UYPLw8Tv721s1UTGznmxLJCz2GldfKmjiWsfn0bB1c/d59zlvpwS1w0o0ykxvbnYEz9a"
        "4t2xR97Z4pyjl89dhaC70aCkHrUUolxXIyE6Y/Wq/8nqqvNCt+e89LzznCOmHaurPzmqN/9KrJ9/8tLzvz4q/zgar7ePdi4c"
        "Xvsvf7++fq67/ZO//y9raq3/tFhoXm31HEmjOT81i9V1MXEctMN55uFD8utDchEoP7iX2+ICidaHxIHb7e1D0fZee0ttHVzf"
        "avc32+1B/I2cB8uv1GJ/vd+Pv5BTe/mFnNzr/dbE7RID3rlO2w0bxie1KSazrlQAtzdObHa2Ng7LQ6ilqVmYqivw3E9+Jdp0"
        "Lvxa9l/NkUswDmK66Pzkp2LZvXVBrb/F32I5LVbWYpCxL020Lb0kFhPTgp9ZWxMnduLksbPHfrXkiAu8rqmNnzpvLl/ZkTO2"
        "V8XVaPfa2yH7eqF1tdsTM8fTihQ6fv3MlW5vcFat68XXN1biBsc2NtSMvLWlm/bPts4fv67YBrt5KPG8kDpsqp1ouN7aWt/Z"
        "ag26vVOis1udN1p6QiHOadAZbLWXn1kOPlIYfVdNG34c3pGD2/CmowbOW2qIfSiGyneGv41nissr8kV2VlwbufuXYoD7m/2d"
        "mrXJb77Q86pgVzLRXbn+EE/ja+3BTk+egTR8fayO/2j4r+IY+iQeqbFbvb7/Jl91SlRfkSPO+c52dPLynB+LA3+tJgG7anf1"
        "y2bGJNr8KZryDN8R33U3NqI9h78XE4bfuGLjNbH2Eds+EL92X7IB8hg7ly+3etfl5s/ED8h3rtq82b12uttrh+ctX7zyRaIH"
        "ffHSkScv51+iqYB+/6RYdHW2+rmtH6ouR61lCs+41sljty6LlcYgfXGvdZLdEHfrd/Kcr/fFUu+4uVVfWLd0N7pTx7KHtO+m"
        "ljRzLqh1S050++EB3lITlYfiot3Sp/8g90bp+IxXLpzIua3yVfq2enW+JWZ5j/MO8YPus1Rl00dIXAOJ23DWn3MS4ghnBmJs"
        "zLt08tUTfxnNv8zXV7udjfjrz8SJqnsqwz8E0sVr4lq3J74Xz//Fwebp7kZ7Sz5w0Re/lGub8LptX+hclN+tb7bXL73Wvvj8"
        "v1wRh/y/3TfJyo2/kxd5syVeV/YXTH9xpd3ry2FCjjvi5XFevc5e2n41/I3lUEPP+dHXdrbkoPQrGdayITtw+qVfnDvx4rHX"
        "jp04+/xrZ86deOUffnFWXQIzYLzcVg/EQz3plkslsc5gaowQG79Rd036S0i4pE71xq9XdO/+od/eONXqD6JT7C9HUr4YHK7s"
        "XDkbjUdqehdBUIHfUe/WH+W0NXgkf1W+bGXs1Hf6KXlmOTxGfM3FIyhZS3G0T8PinN+JM49RaY59J9o1Oq0TmhuXIR69y6rz"
        "+rG0TkYtMMafkaMCutQqU+33KFxrKspKzB+Ht8UEQV7IO3L1Ik5RXlqJ/D84+oP8AXmk247a/zvVB7ngubM86npanS5xut/I"
        "ixD+iDjdW4mLIk9nRU+oxd5y//uablNj9Pdq910xSP9O3X85qNwJSbnfqyHgofyNXb3mUM9EGNb4qjg/8zyEG1/obIk3Zry5"
        "I9+fYv3f19vlpmiJ+FL4lXy9LR87derc2ZdOPy+uR6d/RgzP6u13Qg9mihk3h1Jw76T2UvyaevZvDd+3Zu5SRLUOBRC4sRLu"
        "/aLy+At3hPj//7Naa9xSg2liH4/G+5x95eSxf7J+7gvxK98qvDzK/BaC5qcANDsBGP+UfswSOyGzEzH7kHG7WL9j/Qwc2SHo"
        "WSdmnVe0Q7r/8Mav5exjq93qHdvaOj7YPqVCQtRo+Xb4FopXTOLyi/0HrfP6Pm1FTT+QSyiNVrHYUnvICyZnmuJrOdFsbW1p"
        "dau/tixPMN71c7X21fOZm+FrYNyBJMOoD+RuDi4vq7MPZ/pnVcDfckIweKD55/hw6o0kTkbKPKfEVPZFc+RkoN+R1SMQcfZf"
        "I2T+1MKjtX98tb6wT1ktXcMLZuP1Rnjxz4hxYUOM7ubBUZvFKyLcJIlqNfeLr9Of1d3+m3q8lfuDvk6if/IdHDww90UM4+r2"
        "b7Su98+FCzv5y+IXdtr91PHVxhfFJF+ehgyV1K/zx9GCWXNyZkDrtdbbsu9mlw/idbR6WB5Jmls+6foXfvXrGzduPCum4b/+"
        "9VFFukZilo4v0JP39KLu9f7a6/9jp927vopc6gL3cmfbfb2/PGqSb60HnBILj8SSIBI9X/9v8veedv7n/zSrjmtyxn740KTO"
        "8v+KTlOt6tQVSch7qcshEPl6X0aODyTQ14ArfrPEJTDrUbUcHX3uZ9TS76XnS13Z1Oqu8BrvWYE9KwB2STyFz29f7Gy33UGv"
        "c/Gi2Cu1+flfPv+Ls+4vXzrz0tlzrx772fPygor/yKn/qfbF1taxi2JpJX//pGIVDut197NSJlG6at5VL4eXPXfM0Wvsl7Y7"
        "g8NPP+uIDRfbgzOD7uUrem75YntLzBQPP+3KFlJ6H/P1YdVf0eCXWok9EwmxeQcZ2yY+kupLX771844x4lu9940YzkcrXtk9"
        "X8y/O7zsbrXeuC6/Xn5afZQxCf/9rDqjv7M2uFqbOhHFUUjiQyA+1K5NfIUkPVJHFT+2HP+ZPYPBZqf/tHulJeNOxfUQU6Tu"
        "1fYJST0dFtO+ztbG6nZ3EEZ5LBtFPwM/SSrJK+tstCXLIo7m/PyM07ksiYe+Y7NJeU+xJvjWrmztiAejX26ULHE4hdV9Hy2D"
        "X3V59n3YfERP5thppE/gqOIAbTHtEQcXx97o9iZ2OHGzZKSTnApN6IjiWL3r5Q6W5fhaV65sdTRPt7a1cUTG2y8fFbPEvx9o"
        "UkNRaX11gc289NhOf9ATq9fWtvOKgL/rQA9S1wn+TVEv/0sZX70TrnH1Eu/NEbvKednGhuSSrTZiY/Tzr3b7A/FmCJvcsL7Y"
        "EnMatUFp72oOmQkfEAfa6W2F3/RDWTrKFJDPSm/nGYxRTsLIKzvyJbY5WDPne0Seb/rvI6rnR/6xK0ZEOfkkVOa/4/+6M7h8"
        "br11+Uqrc3H7p73O+uY5Pf3VrFBPTRrlikDsveqBVUDPet4z6n9HPM9Tk+0qdyC6AZ+I6fN3cgXwpN2A09blp/7UL78ipR4o"
        "vuotsfj5wVHT+Ydypq9m07tSKP1KL/A1IVblGal+9Lm/i691t1rbG0d+1ur1un33yAuSu9/UN9T67KYfJ8Y5Q5hWu5++up98"
        "RvezxCP3xN/P09bdpHDqd/MfzlQdFMM95v6y/8MZfY3DfycuLwIUewCyapeXrSLvLED25f21LdVZSvZmaxBFlyUCz+wvrLCz"
        "59aiEGuxEt46uvR/AEgMkIEYVggA"
    ),
    "live_listing.html": (
        "H4sIANI1EGsC/+y96XZcRZYw+t9PcUrVX9kuMlNnHoztblk2YMo2LssDmKa1UsojKe1UpjoHG0F7LQ9QRV9GA93FZyjAFLWq"
        "77q3+pMHYXkSa/UTZL7CfZK7946IM8bJTMmSM22yKJAUESfGHTv2vPf+6uBrkyffOH5IWWguVvbv2Is/lEqxOr9vrN4awwK/"
        "WNq/Q9nbmK2Xl5pKc3nJ3zfW9N9ujp8rXiiyUminjI/v/dWbkwcnTk68uUMpV8vNg8VmUdmnvDvWfOd43Z8rvz22Z+zloydf"
        "MMZyY+XGAb9SrLcaY3vmipWGnxurLfnViVLpaLF+3m82pvylYr3Y9CvLQYNztXJ1slUvzhZrv68fqhZnKn4pqGz4lbnjrWrT"
        "r5/w58uNJnxbrlWDVs16y8dBj2KnC7Vq8N2FcqNVrJTfoeYnYWkwx4kTJ147A3OslC/4p5ZKMIvj8BFUjDda41jYosJxXXd0"
        "tpZXi0vFsM9yg08zKAl7OlkvVhtLtXoTunt16rVjx+H7i/7MCb/kN8rz1VP1ClQsNJtLjT3j41X/YmGRz3jGbxbqLZgBfDDb"
        "qtf96uzyYViZxjbmeHHeT6y2UpsvVw8sTy3AaEdgAqWJVnPhZO28DzMdm60tFmDO2CsMD7/O+40CfVE4kv0d7HO56U81lyu4"
        "T0dPHTl5+OjEid8dOjlF23DQr8J0zwfLhkOv+42FidlZv9GgHk6WF/0D/lyt7h96e6lch14MFf6XG2s1/IlzxbeP1IqlcnV+"
        "qllstqC7SnFZrKYInSw1/dJkrdrwq83JWu182T9eq5Rnl6f8ZhM+AlB6N2jGj/LYayenJyYnDx0/eejg2KXI0RyvFJswjcVg"
        "rksEPIdLByq12fN+6WhjHj5v/61ztb3evtX5UGn/DL/gvw/bjzufdq52PlI6Vzp/bK92rirtNaV9r73SftB+2PkEylaoGlqv"
        "dC6313JKex26+Rl+X2nf7nwEv68q7bvQ1YPOtfaj9ip0eLXzIW4ubBOA4UTFrzcP43QuFAEcbLZDxTkoeKlWnymXSn4VAAa2"
        "b7YZAgzAy8WLEngZh47PterlRqk8i0AOzU+cmpo6PEEDFquz/vQSHJSPEOVPM9CeblG3+PU8XEZqFTYqAIqAj5f8eqNWLVYO"
        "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"
        "n3399xfOnrHOwxhLM9Up6+zrZysz1RMvv/H62QuzixUVxgvWdOplOLNj5+ePGKffOfv64QtnX184x+pOXTi7+JI+Y7y6VIJ1"
        "H1k8rUOf6uzy+NlXX4Z9WTx9evblE7Cnp0+eff0E7m81c8+b5xfjcIbfn2qVXj9wHtZdOVI9Vim9gvBTeifcr9eW3nj9wMVT"
        "r7xaObtYMZcmvYXZVyZbcC6tmcXTy+FYr1nxvl/F/arMVo+G++Sdn4dzapw9c4zg85RB886CMyd+nscqMy+fPkfrKFvLsC5t"
        "5pXfX2gsinGOnZoxTlwI7oJjxvYwmO+ypWK7yPoW39C9FqytumBbGt/LV+GcoM+zCzNHjX9948hLtbNnXlouvfxqBeb26szi"
        "sQszZyqts65aPRSvO156/UR1Rud1v1tSZ2HcWQPh5cQ754uVCGxMqXCu9bOnoC+Y/xt4b3Xrnd/rnjZT/f1EfTEoP1U8o1Xw"
        "nr9z4rXD9ZffXoA7fmxGP7EEc66cPepOTEy8XH7l9aXJ0sS+fWMBDn6lDHiovpxGw8RV4Lt96G3Ed4BElxtNPxQxIcV+FrAt"
        "vXaHWnXgbsaP1hqz8HYwwRryLFB15PDpQ0ReTAGxW1wErHt4NvXkBjgfnt1AKnS4KsijyKROhIzfy5zvY3KzJEGYwW1l8ac+"
        "NkVhSYwvLTfO+DMTMLHlZnk2SVAvAiVV8V/ygS4m0i2UJMzVarBnMZmCIKnoJRu7RK/tazCuhE9DBvcA8NunThyJsLw4m0Uk"
        "66fgKUW5RYxRYFVxTkFIEiWiBxRLJdkDJsEuF1EsHX2uDrxxbOzSiygRf+ut/Sg6H2dScvhVUfb+Kp9XXq7V5iu+AjSccrRY"
        "hYnUlXw+FLKTNF056M8BbaHAxIpHisvQpFgtKc0FX5lvwndzrSqx/oUdykWgr2sXC2HDfemif/s35c23YE7iM+pk1+53gxaF"
        "pVZjYVexPt9ahHNt7H7x0g4xC3zblWJpGuEe5qo0a8pOgLayX9oJo1NHO2eZXHZnDqvoC/j13R3KzvC7nXuCz3JYIYBEUr9D"
        "ubT7xdjGiZ3ZJRaw62KulGvkKrny7ncvvll5ax/+59/+DRaJv7DVvLtzvrlYAPa53ty5B/hiBW6Lv2t3Yd5vIv+6a3eOgHgP"
        "NTvX2AmDXijWlbl9JWxyqOLTVgD/VJxH+N/V2P2m+lbuHFTPws1s+rwFlOdKlX2VX+3bGWznzn/c+ZvKvp0vVPbs3PniuUIR"
        "GfV9CDfwR6M+u29nlDacJ3CAfVxkwFCYrS2Oszn9Y7kEvZRfKFVenCvAPcPrCVBWKMN215tMlr7rXG4Ozmv3LnbquVJtlg4x"
        "t5Nt2s5cZF65nS+fPJo//rrze33q9eM7d78Y3WSAzbzCbiAceEO5uOBXlbGpkxMnD0+dPDw5NabMMtHeslJuKA2/4s8Cwwaw"
        "mw++bvi+ItZWgu2t1BBV8SXSwmCd+SUuf8cm8y0geBvjHIL+caGyr976NTbiuzGtZQ7AxJL8SyDsgR8DTFikYYqlC8hRlcZZ"
        "N3m2SiJ7K79eqF3MN2v5GZQL8nHyRd4kj9crH72PUaUXzBzYIrqVebEZ+6JbtF9yJRhnK70R8/UiYJsuVyLSIHUpEJccAqyQ"
        "iU+a5WbF349qnHznSucqaiDaD1Bf8bi9orR/QOUD/LPWuZJT4vU/t9eVzvvt9fbdzjWl/Yh0Gn/Eb5If7h1nY+zYuwgQrOCD"
        "sA8YAjZH5KwV2Icm7MO+sfaX8NlDGOM+04F8jb+2byu7cH67+5rAavs+n8I37c/a38O/P7a/bf+5/R8FpX0zub7Oe51rUHYL"
        "tTY51tkD+Af6yClQutK5gn+JFqTGudu53LnWvtNeg/lBNUwCCq7Cn7fbjzsfskJSCGFh51MFZt+5DD3+BE0eYTX+sdJ+2PkI"
        "ZrAOHa1DEyokRU97rTCmjIu9QijOo3Twwr6xSbZJeWLiwy0jkEOIfVGZXSjWG35z36mTL+Vd6kVJd/N6/tREfhLYJHhfkTYJ"
        "ezp8aJ9fmvfHgs/YSc0R55cHntCfTRwXyhyXgGP191Vr+Fnsuwtl/yLpMcP2F8ul5sI+uNDw1ubpjxzpgcvFCtysYsXfp2E3"
        "2BEQIeeVul/ZNzZbrNaqZagdUxbq/ty+LjxzIE9mitfx5JRIL5KfrVWAOw1n9es5+l9qActFFErBXYdtKrZwvoDyI98BZ17b"
        "FxEpcnphrgjLq1XHxyNzy79BfR2o1y4CUs7XW4Wl6nxOoZnsi40frhs7GeN4hboeb1yYf+HtxWAfsofmPwvwAZ1m2CmQp0h4"
        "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"
        "Wr060W7W5DxsjhWKp96cOnl24s3pM9Nn/+fpyWNT0KHy/1oXGu/NVM9X5ifPy2UE9b9Sq8w3zo/hPJQPyab/EZ7ler2/+bLr"
        "D7MuV+rnqu3peq09duhXliw4X22faTcuXYbw/Nr549X5y/IthybgCeuf/qnbz2P4vfIBWLlvXJ6rtKtnqm0Ax2lxr+nxVO5t"
        "pr/n/+KIlifTcqJyf2p+gN7xx3QpvDzgqOx6IP5x7MWJ+cofrsDPLx7C2xl5+69nsUX/mCmYkLU15uflALQrctY1rV9bL8nV"
        "Mk7F47O6/KVfld4qK3sx/We5Be0LtdahicuVpmyn7I9m9VLj3erR+UqrNUZb2ni90R6nD3gRmvXH9H+KK906XTlfteaql+X6"
        "lG+zfnPGql2iRBBYq91k7Gzj0qVG/fDl+QW5qFr9Sdg+XofzfM9vK8197J49v9a0Fob39mG+j1k+Q3ix/Itm5XCreXoekmwO"
        "V9599/L8+GX8x95eLFtWbbeg4XJBzjWarWG9Tk6ty426nN5De6N8V/NKfy+TC00uo7nau1Zt7tdyeVbab9XmpGx70ZLTqDL+"
        "Hv4j/4Ncd1LXkX8CKs+5xtwVuMpdfP7lF/4/tyIqgBNCBAA="
    ),
    "event_page.html": (
        "H4sIANI1EGsC/+y9e5Mcx3Un+v98ivbIawABdE++HxRB3wEwBEDhJcyAICFrO3qmG5gme7rH3T0AhzIjTGl97RvyvV479kZs"
        "KOzVyuGI/WPvjaBlcU2JEh3hTzD4CveT3JOZVZVZ3dWPmq6qmaEgSmJPVVZWVubJ88pzfuftP7j18ObOh4+2avvjg947a2+b"
        "f9V6rf6L6+vDo3VzodNqv7NWe3u0N+wejmvj48PO9fVx55Pxxketly13FdrVNjbe/oMf3Ly1ubP5g7Vat98d32qNW7XrtR+t"
        "jz99NOw8736y/tb67fs7V+n6tfXu6Ean1xoejdbfet7qjTrX1geHnf5mu32/Nfy4Mx5tdw5bw9a40ztOGnw06PZvHg1be63B"
        "94db/dZur9NObo46veePjvrjzvBx50V3NIZnu4N+0mo8POqYl943ne4P+slzL7ujo1av+6ltvgOfBmPcfPz44VM7xvdahy3f"
        "tjuKXp9cedXZfdxpd0bdF/0nwx48uj8eH47e2tjod141DqJ37XbGjeHRxugIutw7Gg47/b3juzAm7D7pUetFZ2KcvcGLbv/G"
        "8fb+YDi+133ZaW8ejfd3Bh93YCzre4ODBozK9Aqvh58vOqOGfaJxb/ZzMEPdcWd7fNwzX3j/yb2du/c3H39va2fbfuitTh+G"
        "+3HyYbBcw85of3NvrzMa2R52ugedG53ng2Fn65PD7hB6oQj+c239aNTZ/Kj1yb1Bq93tv9get8ZH0F2vdRx/TQs6ORx32jcH"
        "/VGnP745GHzc7Twa9Lp7x9ud8RgeAiL4UdIsWoQHD3eamzdvbj3a2bq1/lkw+Y96rTEM4yAZ66Fd9rvtG73B3sed9v3RC3j8"
        "5H+8/vHJNyf//PqntZN/gx/mf1+f/O7137z+8eu/rr3+/PVfnnz5+se1k69qJ/968sXJb06+fv1/wbUv7G1o/cXrPz/56lrt"
        "5Bvo5t/g9xcnv3z91/D7y9rJr6Cr37z+yclvT76EDn/8+qdmcmGagIA2e53h+K4ZzssWkINwM9R6DhfeHQx3u+12pw8EA9O3"
        "N/YEA/Ty6lUGvWxAxx8dDbujdnfPkCc0f/xke/vupn1hq7/XaR7CQnUMRXWaR4dt2C/NI9utefoFbCPbyjdqwOaGhw87w9Gg"
        "3+rd6oxb3d7oQefVLUvDE2S4ezTsw+rsdPfMjnwwGHefd/fsRnncOWh13b0DRwl2RMO9fdh9nU8OYQT/8Qf/8T80f/gjeu2z"
        "P4Q3/ulR99Otl7D6hvCJZkRyJGD/dMf77WHrVat3o9UzQ525YW/2uvB0sub9frPbb3eAo1CBzIbZa/U6zX7LjGbd7rTxYNAb"
        "dw9hL7yKqBHbxdgbALkMj28O2qbpne+ZTbnf2fv4yajTvtcajR+1RqNXg2HbMyZ7ews+uDcxuo75ILN9I5Ldvvvg9r2t5tb7"
        "Ww927K56fARU0YqbGz7aGd7ojGBv9juPhoODwUSH4/2O/QD4/2Gr14Y+Dga73V4nzVvctQxyGR3Cvt/owcbfOBwcHgF7NYQC"
        "E+AYYzTF0aLH79yz29Es7l4Hdujz7guzGTsTX+r+vHF8E0jsxWDY7fjp6Vh2cKt1DJewInarPui+6AzNl0dtdlv9PtDcY8dV"
        "pjZIuHuixYqYS8wvt48PdgdmEv6/H/8/dmofpTe9lwP+cwf9o9HkN0etWrCfXnZu7rfGm8NOy4ilJ1vbZs3GnX6/O9o+Gj5v"
        "7XUetwxz2nwJj5rPT7ZFa9Rpwh5222x9tuRynO6BI8qIZZu2rXa7a3ZRq3fgHhl5YQdje9F5DDQyjPc8VsCOX7QOdnswmDud"
        "3iFQz8fRFt+HPzdgSg+BtXZhiM24nWEdh4bCDJ0/7Nu56Iw2+21LdqbjkSHc0aQYjec72h5bTx7b2b47bgWCGLoabs+WJuYT"
        "7V43Xx7KcTd9UwQZyNdHreG42+rdbEGjo/EUMwD59iIYLBATiKTxaKrdIzuHwHOGHSMBA1KF9W132u+B2J1SII77e4abPUn4"
        "52hsxg2kuWHujQ2nAwKBf8HywAVPxZb9gcS/Yal8e3A0nGJke63D8d5+y3ceXTAqUsyUUyszRXUw5y87Q8dv1wki4hrG14i+"
        "BuQBP5iy6wRfO4gmb2ffbLVBrz01O98bWJpPb80nVnrABt8HzW+aLsYw1XcNT1ynVFJKtDZ8sx1pPRvwawPXgRUbuuv2dwef"
        "3Id5SxFYvHfs24AK20d7wM7Xn27dWDfqxmjQe9mB9R1AjzeOo/tTQ9/sAQftdzwptjuHA1Bs/LxGF6I5dXLhHnzSEQwGmgzN"
        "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"
        "P7h+KZnOS3986Y961y9d7b116dJ3P2q0jJV73dAN/DEa7l2/FKp2Lyw5wDweOGJo7A0ONtyY/rjbhl66V9u97z5vwCYyew+o"
        "rNGF6R6OnRP58kfXnsN6XbnsVv1ae7BnF/HaJTdpl64F47p26fbO/fqjD+T3yfYHjy5d+W44yUCb9ZrbXrDgo9qr/U6/tr69"
        "s7lzd3vn7s3t9dqec1od17qj2ggs+r1xpw20W0+eHnU6tfjb2jC9vYHhQ9En2g+D76wfRo5n0+TFEeiro42Igv54v3d9ePQd"
        "0yiajSae+QLncIueBL0czClgcy37mlb7pTGI2huum7r7Squ19r6zP3hVHw/qu8bjFb2n3oqa1M32qof7MTyngZGDVWN3ZT2e"
        "jOvhFL2TsSWcPzlzR7wYtkBVn7MlggZTm8Lwki3gCjP5ybg77nXeOfnF6x8br/vJb4yP/ncnX9ROfmvd839ZO/mnxsnPjHPf"
        "+vS/hvv12snPGif/+eTr138N7Y3v/ovXn1+rwW/jv//m9Z+//unJr2uvP4efn9tzga+go89f/02NaNP3N+YXIqJ28sua9fX/"
        "1vbyF7WT/3byq5OvbIu/PPmd68Tc/1fo8W9OfgUjsXe/OPm6dvJf7XhhNNCZvw4Dip778eufwLO/g/t/DqN9/RM7/N/UTv7L"
        "6/8TvvIrGBx84j+aMwXb6PO3N9xErL19ANusZkTSdTA63EQa30ENFmsMi3V9/Rx/Rdak513IBnQPPX4NI/m1PYKx/SW0Af/9"
        "JQzuq5N/sev8y6QZ/PztyZe2sXmmdvK3Jz+r/fv/PPn7qOP/BK/93b9/vV7biCfZ7NG6cRy+vL5+081u3XoY/FzbDWX243dr"
        "e/ut4agzvv5k5926sr3Uprv5oP5ks34TbDhQDYzi5Hu6u3W9037RWU8ec0v83JqldTBYO3sT62zckYdgTneu9wfmsdRzL7ud"
        "V+YAIGj/qtse718HdgVqQt3+cc0ezHZbPeAbrV7nOjbdmI5Af/q4Nuz0rq/vtfqDfhfurtf2h53n1+cY9EYl2XVHeBs71nO+"
        "cav1sju6evPocOPdLnCG0YZ1Hbs/NrahYQ/Y5ruNmwOwfHvdqy+hbWOztwfdfnq1fjVxLm5Mfp09GqnvDXpghfsP/M5z+5+p"
        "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"
        "IqryET1HqrAiTUFh/WQCyTzP4bs3tq83r6+/efXGxvrb4WHPRYef/Oc89yme+xQjnyLIm6PPXFMg+Ptp7ehX5kaOvqg6Izj8"
        "fCtJCDY9zpUQBLEqOwLFV2W4kpZA6WldZMbwi8N7nUHjbnu4NXzYba9ezA7dU8wl4hzzUC0QRdQCkasWqIzuu6n2u8q338Us"
        "0QqUVwqU777bgBGTS3EJxqbyqYSGqS/j6rNCVElLfPNdgEHzemt/t7PTOmhcv9K8bld8tYhOvIVwRkJXrCyCM5mPM6mynFw8"
        "6OMYtHn2Le6lx5kMcEbUNJwhxYgsoyN5fQk4kwvDmbOVpKqoHI1I2qxThBRFDN5XfjmaVcLCI56PMPW0RzxXLX8sJWjLC0yn"
        "PsMSlcXj5VxMYNPaQS+0ZsxdhJAFlIyNTVXVJWNYCIGRwirlBmJF9L38RGDNsqiXg3XYDnDrMPKxJruV+Z/ROozkFB5JbCiA"
        "JRJnMglYs7mWYde32bl00rm/mlWW+is1AJnCawz1uiIhdsnz9Tp6nHGepht0U8/lEzTopl6xowGXj5yS/ouU0syYhGcSUa6x"
        "eCmICjJ/zXlLK4UYE4BkcWvFW/BoEx4vkOh/GH3rnC1zLhqbP9t8c4bL/XvWpU40c7T4zJmPfZ6vHaweAkYcc/0luOZccjxb"
        "M9hkcP7qcexj177cGHYj7yvAfu3wVHMaBb4CPMWGw6bBsWFfhP0OwKUJ9pK+wkZvd9cJ9DANy7noy3mlGN6m0IQqHbzR2Zps"
        "JYNPyxutE8wMsbRytTWn9JW277f3J73Tckxi1qxjTomA14PJrDbxNk4f9XzEXfIe89w2/hHaxtP5nCs3nVOfazXMKxJhzBSs"
        "5Qu1ot1VpKILMaPT01a5Ha04rH+MMx3aPbqI3ZPPuSuPL5wynbQptXdoB3aPT9qUOnBoT7Z7sBYCppEIcSZpd2VZq3Nz1fOu"
        "XUzROZuLVGRUE6QJQySNLVWk0kKp/JicPE7rI1PYsiMitcyn6titzP+M1bLJ1CtgTDMhJSFnElrwkIuAVorXWcnKwiXcSk3Q"
        "+ikzGXIz6oYkfdTzqhumH/NcN/xR6obTOfoq1w5TH2w1aThMacQQpXSR2mF8FYkWoh2mp61q7ZAproWSmIYLOCmygOd2JmyI"
        "DKogn1EjvE9FeMVQeJ+KCHwqYopiqASSgiiKziRtmiht8Q6YMi6iMVJnURUJFWYaFEOsVcrqKJLELWU+w/3x6B0PonfRgIji"
        "nnmKe+YrbpSUnuJ+crpWXRlgISXOILbsNCwGXAEtn7nK0jhX8ETOFYImcK7geTlX8OnhXMHnnCs/Ys6Vf4KrwRkNj/Po2xqc"
        "8Tejx3DmJ6PHS6FhIWCbGBZUQZBx0kyuprjy1jtXbm42r62/c3N7K33M88PIMvkhz422H0MdhTPWRt8efWw+y/FaCrjB5Ns1"
        "HOzxt/v96EnV5lv6s62asUUJjDhFVCW0fBwX6AFiBi9NW5yh4A9hoRHYd+gsc7YU1yN5qEdyl4x9tXcI89K81oI7TNhbUsrj"
        "yUpWx/CLK8cvvGIhacK5y7mcnXPXDM7tYaNJVm5Z0MNG+x422vew0QG/AGUk6WGjZ+cXqHMtEMMa67NF4GKnpGTERkwu5tTl"
        "IpZUjljCGaE6lLi6iMTV+YwYx7MhMQ/TIaMhEScG9ZwYNOTEYJ4TgxbArGIAW0Lw2SZzsVNUMoYjVhdz6nIxXDGtC9OSkVSL"
        "YoAlLoJhfKrpiOAVIq454s8frUtxjqJcWEf8LiVwFY2hmi0H1SrUJUgRXSLfJY9FFvuFd8rb/RbTIiS/EJ77QsSYFsWo4OD9"
        "wcMxwX4M3C5YlI9xV7eIRbkY58vAOJUklNy8iOTOr8Xgx+09kqrt4b62RwnfCtzX9vCgtgdGFAC5gHeICRLPJ8ELZ6XDOiJ6"
        "4WyxPC+qKTQXShKKpngmr6acdmNEKP7454fwZbYHPvdYnnssp3ksTw0dTPCVV5OlDOYAZkoIRqvkg0kui0RFhDDhxC6fEEYz"
        "rbGEf0IlghVRIliu000c50HkdI2gxOkmEtJkInjidBMBaTJNqDrs9skFnZwxzAjT5CxSddiZKFcrSHN2oJgcxlxpaeQwDnME"
        "4RBzqgjm8hOeM5pTYRwqrr45FePeOgt6U/nWVKzBcyDHTFE6PZssRIQsHnLO3iJVtS03wtxQqmqw5PFUnpirV25ec0FlP/o5"
        "4ojJeLxzBfRH06L81ATG09/jQgljCBMaU8XZQmvdoqtguYBs5rHJqr7LuBBYaikijkCEmOaEzrY8x4Pza92O+5Voyq8kvV+J"
        "+uVZer+SDPxKdNryLAnW0nTDnH95pkuodZvPTeTSTsf8RC6dmcaFbpWxxxBElQZdSesAWUwWQBbLJ6XWx+OlOs0eoz17DPK0"
        "gNqzx+iAPQapKdCiHMw5Rbk8k9DStHxo2WTmGFm6PBqZMaFYHY1M5nNWwCeTd905iGXG5nIJxDIaw4eDiZARC4kQCM/WsT0Z"
        "fHpYSJDGCiPB5dJZSPI/0MUzzNQ1pRgzqVDwbjEv8G4xPzWcQdw66rhL2Tvtr3bRTDOGwLqOFaNIU8HkLFa1pV8JjniOKokn"
        "POK5dX1uXT85XZQzY99tRcEcsCEFR6DqL9QOjy8jyEIM8fTEVU46wwhcnFCZ8pPLIn7y/PJPdNxPznGY0I98wzXkG66hICFa"
        "K5wklyIyhXTGzGOSTDqXtYSrr/9EpOwVO4t9Bkd1oIhUxj4jTd2IwCmQiSIgy2fqF8fZZ0SafUZ49hmmfQG7Z58RAfsMjJis"
        "sknFKS7F27OEWIyQiwWZNc9xXMcuKwvHKCtIsTZOUzST5kjSRzyPmmP6Ec81x3PN8clpI6QZ+3KrIaRBArQETJhYKCFNdJWF"
        "0BWOT1vlMRzFTW0RTy/qpMiinu9gU8cd7SrtaFfe0U68H0Z5R7sKHO1kih+GEXhZppnlmVzUFS1/UQ8pRFKqo7lcVfQ0oGcR"
        "DHhJlb+hIihDpwhldU2R0lgyfo6yLJSldEdFF8VTM76U+3Vu7JgLx4/3w4zW99pgp985GNYMvQvI1/YvhmsftO633FYz+Z07"
        "tdUHnf3d3oNGZ78zvAqTVfvJT2pjmxo73Q4oNjdBFWnvXqx9eKE2aA+3O3vt3uFw9Q4oWWZqV2FHdNzmXmcIalCjDf+uvrQD"
        "+tzdXv9ho2uPf+lS7cNhv92+sfsKMb3GkaSXavdagw3Qu+Air5hV4FINfu53YNthf7hlX157d+uwf6e1037lpevrt66+dOmj"
        "ix9dqqGLr16ofVRrdwdtc1uxntZo7e5u3je33BnAmdp9uAv7CP4ewts+bc9j/8e8ePei4F1OgMuxt+/IjYbtPffG7w2HB6+s"
        "wWnutfdajV7/7tqVPizAO/3Dvdtmalbs2MFO7yDRjm4nAwbwCdohu9HWjeSw+IuediUz8Absz7lGJxly0O8dvL5ifplDN7tt"
        "8yajypfW2IiV2j1Q4EGHHhyuge5rJYgfYW2U4xermw9g5fLoj1YL/cpQ29RGz0aPTK66rYNJwomvrbXcdffa8EHsuDdpzKXg"
        "IonNYCbDHvWT/duDg1fX3D/jBSinaMJut4dDMDPWti0mX66/TKhW888i6PegmsJ/HieZ4RPmkTyP87h2tXUfZnPj8ABmFBMp"
        "tSg8p7835pi1gkb/dPRba6R9Mno0fTLp8z2Za9c6+62uQamSUmmqC0/q/wXT8pkxO8GoNORWf6mBsfsZ2JMGqR9Pn1x2Via3"
        "6Jw00vGZWh2M7Ma45R0oOOlp4ROnJWs5gvXDRGaHb8I7vduyQ+M7s9vr+8kO0K73Dnr77qlSmtKFCxlaVjjPcJU7vZ7xvnjd"
        "NNxoFcEHnd277WG88V3710rN+sDSJx1Tf2Eh7nW79WEP/v+gvt9+4DBw/y6oSrvDe7A0gExzpsPrK3Kldr/TfnCl94vXV1AN"
        "1TCpwaY7nW7XlHvuw3v5xV53f5Ag4sGDB40H1CKCIITW4LT29ActsOWNNY1xTdwUNXwT/l2pDYb93s8BTw/uwTuI/zTqcnvH"
        "FJT2jTm9smamD06UeqLxmZs4ockRVolMXqLxbTUHw9bP283dTqvbu5u8x732YNDev9vuR15Hd/+XDWnL6M/22/vMMA6bJeNS"
        "DeTaV7BUfGNcUKYT+Cew8+no6dFnphzVQO9x47W1g3FKucPhsLc/qCVXqsMWexm3Jz2utt+rDTp7B/CF9HZb3fpOtzdoR5Lj"
        "8lt/n3z0bvQ0THX2wabp7Jb/2PCZGZXjY9j0BDY8A5H0P4K5OEVTsN9rJgbUIPfZf2ce9JHxHI2ewkPC85ge8M/MEz8zGVs1"
        "s6gd/dr2hf9+9NUpfMz2bvMOKPSwIuU/7T+PvrMx7WfurV6qHf3KABgkq31U+9jWkWok6ujZKXqr5vG6nYPmXWMfgeHb7vd7"
        "/Xxk22rxx/DUxmf7V6P2eabIR43aBOgbCPxgD/2T3W4/ALPxOxj87SmalQFcD2DeHDprMB/tFupgQnxqv+PPjv4bbPiyZt+2"
        "cZ5/7v78BODwCfzvY/fHE1d1X4PHf2T+gK//c+uQ/+Toy4lzaHSYP4NwiMTHv4x+D2j73BbJ/unoi1o0v9+Y5dx68wF3Rrg8"
        "TV3/ZLLVOVEOb4P9W789XNjkw+K/B3Of3EbO7Gce09wb3DXRkCUDyj8UKEl3+3DRGdaOk8SGYFscHjJrfrT4fGMR9E0slOyn"
        "NoaoRsMhIb5ju9S/UK/XrvX6tRubtddqoHbU6y9cdpvf69ypvXBj8/3L5o/LiWvpcufO6trf/HRnp9nbf+Gnf7N2B3T19sUP"
        "L9Tut/o148Krve69Mjughw7bkdq6+pLZ/ZLxdZgfjb02TBCMfglO3G7vvxRv77e7dqsppxzca7eHyR6jVptd1q+1MxgkO4xV"
        "YXYYu8IdtwavCwRes9NuRAOTmzIRiYYJmu7vbtzrdHdXzSmsB8b7X+wMvPbCezCmc+d98/xW5Z7BuWYihS+8XoOF5Y51NMHf"
        "jW5vxyq74dTE28Y9P6CY5lxmbQ1ubOPq+vb6exdqMME7zov3eu3DlYNDo7G9nYQ6rf/4Tut+rw+a4xs2qnvl4dZBrz/ctg4s"
        "2P3RpWTA+u6u1etbXTd0sN26feWhdauFw/danf1bvQfXxk47Ng4G7rS6O4fd1rDXvwkP2+38suUUCrinYWfYba+8smICfc4E"
        "AZz+9ehLI9yOPq5ZwfmJFbFP45BhpCmuXDIL2TbMjTn8/4CA+yHcZ7U2s+ePTq8aPTK+9J6xYuBrvNUeHvbNHaxYdsFPbWjt"
        "H+EckbFoZbddvn8wS535aowHv7d3G2zS6OZXrCH1FIS9tTLt4fbKXmOCMf8cqzxHX8C+3u5ufOTRb0Fh+FUDNj4w4eeV0e/g"
        "ao9HXx99bM5xuLfX6pvwMkj7P9k1126+13vwRq/fju7bLLxmIXFCP2BZgKEA/cFVMN063UHm6Kc+mmgi2XDSaaPT527tmSSC"
        "8cl90Ek/Bryt35h7fjgAg/GKf1V/DF7po/hNrR8/Zfg2HRFNxoQGr2SjN4hO8KlVVJ6aoLG7/SeZL2ofzOJ2/607Gxmv1Syl"
        "n9ul81MTsM46xV/cM++DHB4/Q2oOYl7t7JuAM2yZvIesqTNLT7Iz1r/87vu9zm6y+1/gRu07hTmFT+4AlokHvT7sh+//7vDe"
        "G73ddtd8cPGOnxnbJpq3/TuduzYBwqRM3Grf3fzFAZzyvzQ+FJc+etFM8r0WLFfhDuV2HLT7AyMmjNyBxeO2Xc5u7L8dXWPl"
        "FbsoXMq46K3DrhFK75msi13zAG/ceLO5cX391vrG9uatrebGW++8uW2nwAuMv2/bD+KpU7qNqQR2hrIyAjZ+Zd8a2BUWLmO3"
        "+tH7l9zTvTNo795sDYbxLQ6iezRT1js4PNiO5ZFV72IIWvC7FIq/GrV19MyxnHxjWE7M8mpg9spKdI5kzuEThBXcnO0P8DHB"
        "YBj6zKPSn/vL+ND4tjZcKsqN/Tu9/p5znNjPMriZZ45MZdodmW4/f3VWpj3uWWRrWp/358YXdqlmJ/JLY73ALT515FBmSMQS"
        "9Y0902c1e/yf7TMYg+fLlUnzGTz0DLf7lZmE6CL/3fC/hJNibueSU6jhaHP8Y+evtzL6O3v4IxDSv7Hv3wiVLyOv/m9jAplP"
        "YIC1Oew30W/DXO7cexvuL/keIk1q23jH4J7/FxxgvrDP4PxPXIDAKtlwDvfFt7pdEy+6CarCdVhe4ZgZfJhrN4at7kP3x9oW"
        "DDSKybXGRu92r9vtvHwfxjbWuzutfuuXL9dfjlsz/IeOWcTvt7qvr9+82dy+8cZm+vo3W7fNMxiJmtyjmYLvjOz8CqbjfwaW"
        "gJkA63Pbgve2C1/ftU7XeMdgCuxm+ISjTcYvadfmbnz+fzMuQZh465O23963zpZ5ZGTk6Anc1rB123zO8JmZKPfKbuvhoBkp"
        "3ubKcIXD9mDs/HbjdZeAAlf535G4/T42aJzPxAOu39ppm2f3h/wusXNGX1t8P7EyteOu8N77H3300augJr3//mXrFItjajbU"
        "GilX40r3B4O1D/7rYbv/sE4bsoEbe539xgeDlUlKWKCv1WZQDFMqWxx//eA/mutdrP3DP3it8IHRqFZfKusu/3N8m1brtjOS"
        "ijKOTQcg+oPBDrw7UJKHe2u4AdecYQq8vWDNhcn3bhlSBjc2Z5rZMe07d45PHAreBoD9HD7Ozf27nf12Y9jv3AUjbXVssylW"
        "3G787MbWje3m2+t/u2kmFP7PqGY323db3XWw+ayZc9VafavOLnrVuLFteDdr1mfDy4kfrOZsoBv7neHqxVdNTqhlqentHbi1"
        "/3q7Cyv56sWGGWGyAKbsXrXPCwN+1ukPD1vdLesfh+nJOsnUMcmZ7LMMjFTOOseEve7ojxI4Xy44syeezBdXVxrd1i8f2vTM"
        "i/anSY/4T9v2jl4MNjRc7GAjTis1hikgvh6FFJJ0U2OUjp0VLraS/Hn8DgzT0MXGQatvrOmLYCjv9e63N4xrYBWWZTBl6/u9"
        "Yd09wIpPLDgGP2P0m5mt7baNFQxnq/3dVq2zZwzDQS209rO+YueAWTvoHsKHMZhNSs5wOovVuc92DL92euY+bTaiyzn3ONJL"
        "OCucAMx3c3I4926vX9rpkmhdaWeEc/UfznayC6ngFFgnwzielwr1hTuCQN9ra3GaMKxt3csX/j8TvlPF85oEAA=="
    ),
}


def _fixture(name: str) -> str:
    """Распаковка встроенной страницы (для --selftest)."""
    return _gzip.decompress(_b64.b64decode(FIXTURES_B64[name])).decode("utf-8")

# ============================================================================
#  ОФЛАЙН-ТЕСТ (--selftest): парсеры + логика на встроенных страницах
# ============================================================================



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


def run_selftest() -> int:
    tz = ZoneInfo("Europe/Moscow")

    # --- 1. листинг прематча
    html = _fixture("prematch_listing.html")
    pre = parse_listing(html, tz)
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
    lhtml = _fixture("live_listing.html")
    live = parse_listing(lhtml, tz)
    check("лайв: события найдены", len(live) >= 5, f"{len(live)} матчей")
    check("лайв: основная фора есть у большинства",
          sum(1 for s in live.values() if not s.main_quote.is_empty()) >= len(live) * 0.5,
          f"{sum(1 for s in live.values() if not s.main_quote.is_empty())} из {len(live)};")
    check("лайв: счёт матча есть",
          any(s.live_score for s in live.values()),
          next((s.live_score for s in live.values() if s.live_score), ""))

    # --- 3. лестница фор
    ehtml = _fixture("event_page.html")
    ladder = parse_event_ladder(ehtml)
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
          players_match("Гильен Меса, Альваро", "А.Гильен Меса")
          and players_match("Хаита, Стефан-Хориа", "С.Хаита")
          and players_match("Гентили, А. / Пьерони, С.", "А.Гентили / С.Пьерони"))
    stub = MarathonClient({"http_timeout_sec": 1, "http_retries": 1})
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

    # --- 10. режим --hints-only: табло обновляется, данные НЕ пишутся
    # «свежая линия» = снимки текущего состояния: изменения не фиксируются,
    # а состав табло обязан совпасть с табло из секции 9
    class _HintsFakeClient:
        def __init__(self, pre: dict, live: dict):
            self._pre, self._live = pre, live
        def fetch_prematch(self):
            return dict(self._pre)
        def fetch_live(self):
            return dict(self._live)

    fresh_pre = {tid: st for tid, st in tracker.matches.items()
                 if st.phase == "prematch"}
    fresh_live = {tid: st for tid, st in tracker.matches.items()
                  if st.phase == "live"}
    tracker.save()                       # зафиксировать состояние на диске

    def _data_bytes() -> bytes:
        """Все файлы данных, КРОМЕ табло подсказок (его как раз меняют)."""
        hints_abs = os.path.join(tmpdir, "подсказки")
        chunks = []
        for root, dirs, files in os.walk(tmpdir):
            dirs[:] = [d for d in dirs if os.path.join(root, d) != hints_abs]
            for fn in sorted(files):
                p = os.path.join(root, fn)
                with open(p, "rb") as f:
                    chunks.append(os.path.relpath(p, tmpdir).encode()
                                  + b":" + f.read() + b"\n")
        return b"".join(chunks)

    before = _data_bytes()
    hist_before = open(os.path.join(tmpdir, "history.jsonl"), "rb").read()
    summary = run_hints_refresh(cfg, storage, analyzer, notifier, tracker,
                                _HintsFakeClient(fresh_pre, fresh_live), tz)
    check("hints-only: сводка та же, что на табло (матчи и подсказки)",
          summary["total"] == board["total"] and summary["ready"] == board["ready"],
          f"матчей {summary['total']} из {board['total']}, "
          f"с подсказкой {summary['ready']} из {board['ready']}")
    board_txt2 = open(board_path, encoding="utf-8").read()
    check("hints-only: табло перезаписано — подсказка на месте",
          "С КОНКРЕТНОЙ ПОДСКАЗКОЙ" in board_txt2
          and "Бельтран Рубио" in board_txt2 and "Обновлено" in board_txt2)
    check("hints-only: история, состояние и дневные файлы не тронуты",
          open(os.path.join(tmpdir, "history.jsonl"), "rb").read() == hist_before
          and _data_bytes() == before)

    # --- счёт
    sets, games = parse_score("2:1 (6:7, 6:3, 7:5)")
    check("счёт: сеты и геймы", sets == (2, 1) and games == (19, 15), f"{sets} {games}")
    check("счёт: без деталей по геймам", parse_score("2:0") == ((2, 0), None))

    print()
    print(f"ИТОГО: OK={PASS} FAIL={FAIL} (данные: {tmpdir})")
    if os.environ.get("KEEP_TEST_DATA") != "1":
        shutil.rmtree(tmpdir, ignore_errors=True)
    return 0 if FAIL == 0 else 1


# ============================================================================
#  СКАНЕР: КОНФИГ, СБОРКА, ЦИКЛ ОПРОСА, СВОДКА
# ============================================================================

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


def run_hints_refresh(cfg, storage, analyzer, notifier, tracker, client,
                      tz) -> dict:
    """Лёгкое обновление ТАБЛО ПОДСКАЗОК (режим --hints-only).

    Один опрос линии и перезапись табло игрового дня с актуальными форами,
    счётом и подсказками. История (history.jsonl), дневные файлы, результаты
    и state.json НЕ трогаются — их пишут основные прематч/лайв циклы,
    поэтому параллельные запуски не конфликтуют по файлам: меняются
    только файлы табло в «подсказки …». Если линия не получена (сайт
    недоступен), табло строится из сохранённого состояния.
    """
    t0 = time.time()
    now = datetime.now(tz)
    notifier.info(f"▸ Табло подсказок {now.strftime('%d.%m.%Y %H:%M:%S')} "
                  "— опрашиваю линию…")
    track = str(cfg.get("track", "both")).strip().lower()
    if track not in ("prematch", "live", "both"):
        track = "both"
    pre: Dict[int, Any] = {}
    live: Dict[int, Any] = {}
    ok_pre = ok_live = False
    if track != "live":
        try:
            pre = client.fetch_prematch()
            ok_pre = True
            notifier.info(f"  прематч: {len(pre)} матчей")
        except Exception as e:
            notifier.warn(f"  ! прематч недоступен: {e}")
    if track != "prematch":
        try:
            live = client.fetch_live()
            ok_live = True
            notifier.info(f"  лайв:    {len(live)} матчей")
        except Exception as e:
            notifier.warn(f"  ! лайв недоступен: {e}")
    # обновляем известные матчи свежей линией; изменения НЕ фиксируем
    # (их запишет очередной основной цикл) и state.json не сохраняем.
    if (track != "live" and not ok_pre) or (track != "prematch" and not ok_live):
        notifier.warn("  ! линия не получена — табло строю из сохранённого состояния")
    else:
        try:
            tracker.process_listings(pre, live)
        except Exception as e:
            notifier.warn(f"  ! обновление состояний не удалось: {e}")
    board = tracker.hints_board()
    path = storage.save_hints_board(board)
    notifier.info(f"▾ Табло подсказок обновлено за {time.time() - t0:.1f} с")
    notifier.info(f"  табло: {path}")
    notifier.info(f"  матчей игрового дня: {board.get('total', 0)}"
                  f" | с конкретной подсказкой: {board.get('ready', 0)}")
    return {"prematch": len(pre), "live": len(live),
            "total": board.get("total", 0), "ready": board.get("ready", 0)}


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

# ============================================================================
#  АВТОНОМНАЯ УСТАНОВКА: --setup / --telegram / --uninstall
# ============================================================================

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

SYSTEMD_UNIT = """[Unit]
Description=Marathonbet — сканер фор (теннис)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User={user}
WorkingDirectory={dest}
ExecStart={python} {dest}/marathon_scanner.py --config {dest}/config.json
Restart=always
RestartSec=30

[Install]
WantedBy=multi-user.target
"""


def prepare_config(cfg: dict) -> dict:
    """Относительные каталоги (data_dir, hints_dir) считаем от каталога
    программы, а не от cwd."""
    for key in ("data_dir", "hints_dir"):
        val = cfg.get(key)
        if val and not os.path.isabs(val):
            cfg[key] = os.path.join(SCRIPT_DIR, val)
    return cfg


def _euid() -> int:
    try:
        return os.geteuid()
    except AttributeError:  # не Unix
        return 0


def _have_systemd() -> bool:
    return os.path.isdir("/run/systemd/system") and \
        shutil.which("systemctl") is not None


def cmd_setup(dest: str) -> int:
    """Установка как службы systemd: копия программы + конфиг + автозапуск."""
    import subprocess
    dest = os.path.abspath(dest)
    src = os.path.abspath(__file__)
    print(f"==> Установка автономного сканера: {src}")
    print(f"    каталог установки: {dest}")

    def fail(msg: str) -> int:
        print(f"✗ {msg}")
        return 1

    # 1. каталог
    try:
        os.makedirs(dest, exist_ok=True)
    except OSError as e:
        return fail(f"не удалось создать каталог {dest}: {e}. Запустите с sudo.")

    # 2. копия программы
    prog = os.path.join(dest, "marathon_scanner.py")
    try:
        if src != prog:
            shutil.copyfile(src, prog)
        os.chmod(prog, 0o755)
    except OSError as e:
        return fail(f"не удалось скопировать программу в {dest}: {e}")

    # 3. конфиг (существующий не трогаем — там правки пользователя)
    cfg_path = os.path.join(dest, "config.json")
    if not os.path.exists(cfg_path):
        try:
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(DEFAULT_CONFIG, f, ensure_ascii=False, indent=2)
        except OSError as e:
            print(f"! конфиг не записан ({e}); служба будет на встроенных настройках")

    # 4. системный пользователь службы
    user = "root"
    if _euid() == 0:
        try:
            import pwd
            try:
                pwd.getpwnam("scanner")
                user = "scanner"
            except KeyError:
                try:
                    subprocess.run(
                        ["useradd", "--system", "--create-home",
                         "--shell", "/usr/sbin/nologin", "scanner"],
                        check=True, capture_output=True)
                    user = "scanner"
                except Exception:
                    user = "root"
            if user != "root":
                subprocess.run(["chown", "-R", f"{user}:{user}", dest],
                               check=False, capture_output=True)
        except Exception:
            user = "root"

    # 5. systemd-юнит
    python = sys.executable or "/usr/bin/python3"
    if sys.base_prefix and sys.prefix != sys.base_prefix:
        # запуск из venv: службе надёжнее системный интерпретатор
        cand = os.path.join(sys.base_prefix, "bin", "python3")
        if os.path.exists(cand):
            python = cand
    unit_text = SYSTEMD_UNIT.format(user=user, dest=dest, python=python)
    unit_path = "/etc/systemd/system/marathon-scanner.service"
    if _euid() == 0 and _have_systemd():
        try:
            with open(unit_path, "w", encoding="utf-8") as f:
                f.write(unit_text)
            subprocess.run(["systemctl", "daemon-reload"], check=True)
            subprocess.run(["systemctl", "enable", "marathon-scanner"],
                           check=True, capture_output=True)
            subprocess.run(["systemctl", "restart", "marathon-scanner"],
                           check=True, capture_output=True)
            print(f"✓ служба marathon-scanner установлена и запущена (пользователь: {user})")
        except Exception as e:
            return fail(f"systemd: {e}")
    else:
        print("! нет root/systemd — файлы установлены, служба не заводилась.")
        print("  Юнит для ручной установки (сохраните как "
              "/etc/systemd/system/marathon-scanner.service):")
        print()
        print(unit_text)
        print("  затем:")
        print("    sudo systemctl daemon-reload")
        print("    sudo systemctl enable --now marathon-scanner")

    # 6. что дальше
    print()
    print("Готово. Дальше:")
    print(f"  Telegram:   sudo python3 {prog} --telegram <ТОКЕН> <CHAT_ID>")
    print(f"  проверка:   python3 {prog} --status")
    print(f"  журнал:     journalctl -u marathon-scanner -f")
    print(f"  дневные файлы: {os.path.join(dest, 'data', 'изменения_фор')} (после первого цикла)")
    return 0


def cmd_telegram(token: str, chat_id: str) -> int:
    """Вписать бота в конфиг и отправить тестовое сообщение."""
    candidates = [
        os.path.join(SCRIPT_DIR, "config.json"),
        "/opt/marathon-scanner/config.json",
    ]
    cfg_path = next((p for p in candidates if os.path.exists(p)), candidates[0])
    cfg = load_config(cfg_path)
    cfg.setdefault("telegram", {})
    cfg["telegram"]["enabled"] = True
    cfg["telegram"]["bot_token"] = token
    cfg["telegram"]["chat_id"] = str(chat_id)
    try:
        with open(cfg_path, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except OSError as e:
        print(f"✗ не удалось записать {cfg_path}: {e}")
        print("  если программа стоит в /opt — запустите команду с sudo")
        return 1
    print(f"✓ настройки Telegram сохранены: {cfg_path}")
    tg = TelegramNotifier(token, str(chat_id), enabled=True)
    print("  отправляю тестовое сообщение…")
    if tg.send_info("✅ Сканер фор Marathonbet: Telegram подключён — "
                    "оповещения включены"):
        print("✓ Telegram: OK")
        if os.path.exists("/etc/systemd/system/marathon-scanner.service"):
            print("  перезапустите службу: sudo systemctl restart marathon-scanner")
        return 0
    print("✗ Telegram: сообщение не ушло — проверьте токен и chat_id "
          "(настройки сохранены)")
    return 1


def cmd_uninstall() -> int:
    """Остановить и снять службу (программа и данные остаются)."""
    import subprocess
    unit = "/etc/systemd/system/marathon-scanner.service"
    if not os.path.exists(unit):
        print("служба не установлена (юнит не найден) — удалять нечего")
        return 0
    if _euid() != 0:
        print("✗ запустите с sudo")
        return 1
    subprocess.run(["systemctl", "stop", "marathon-scanner"], capture_output=True)
    subprocess.run(["systemctl", "disable", "marathon-scanner"], capture_output=True)
    os.remove(unit)
    subprocess.run(["systemctl", "daemon-reload"], capture_output=True)
    print("✓ служба marathon-scanner остановлена и снята")
    print("  программа и данные остались в каталоге установки — "
          "удалите вручную, если не нужны")
    return 0

# ============================================================================
#  ГЛАВНАЯ ФУНКЦИЯ: командная строка и цикл сканирования
# ============================================================================

def main():
    ap = argparse.ArgumentParser(
        prog="marathon_scanner.py",
        description="Автономный сканер фор Marathonbet (теннис): один файл, "
                    "только стандартная библиотека Python.",
        epilog="примеры:\n"
               "  python3 marathon_scanner.py --selftest    офлайн-проверка\n"
               "  python3 marathon_scanner.py --once        один цикл\n"
               "  python3 marathon_scanner.py --hints-only   обновить табло подсказок\n"
               "  sudo python3 marathon_scanner.py --setup   установить службу\n"
               "  python3 marathon_scanner.py --telegram <ТОКЕН> <CHAT_ID>\n",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=None,
                    help="путь к config.json (по умолчанию — рядом со скриптом)")
    ap.add_argument("--data-dir", default=None,
                    help="каталог данных (по умолчанию <каталог скрипта>/data)")
    ap.add_argument("--once", action="store_true", help="один цикл и выход")
    ap.add_argument("--hints-only", action="store_true",
                    help="обновить только табло подсказок (один опрос линии, "
                         "без записи истории, дневных файлов и состояний)")
    ap.add_argument("--cycles", type=int, default=0, help="сколько циклов выполнить")
    ap.add_argument("--status", action="store_true", help="показать состояние и выйти")
    ap.add_argument("--test-telegram", action="store_true",
                    help="тестовое сообщение в Telegram")
    ap.add_argument("--interval", type=int, default=0,
                    help="интервал опроса в секундах (переопределяет конфиг)")
    ap.add_argument("-v", "--verbose", action="store_true", help="подробный лог")
    ap.add_argument("--selftest", action="store_true",
                    help="офлайн-тест на встроенных страницах (без интернета)")
    ap.add_argument("--setup", action="store_true",
                    help="установить службу systemd и автозапуск (запускать с sudo)")
    ap.add_argument("--dest", default="/opt/marathon-scanner",
                    help="каталог установки для --setup (по умолчанию /opt/marathon-scanner)")
    ap.add_argument("--telegram", nargs=2, metavar=("BOT_TOKEN", "CHAT_ID"),
                    help="сохранить бота в конфиг и отправить тестовое сообщение")
    ap.add_argument("--uninstall", action="store_true",
                    help="остановить и снять службу (данные остаются)")
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(name)s: %(message)s")

    if args.selftest:
        return run_selftest()
    if args.setup:
        return cmd_setup(args.dest)
    if args.uninstall:
        return cmd_uninstall()
    if args.telegram:
        return cmd_telegram(args.telegram[0], args.telegram[1])

    # ---------------------- обычный запуск
    cfg_path = args.config or os.path.join(SCRIPT_DIR, "config.json")
    if args.config is None and not os.path.exists(cfg_path):
        # первый запуск: создаём конфиг рядом с программой (автономность)
        try:
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(DEFAULT_CONFIG, f, ensure_ascii=False, indent=2)
        except OSError:
            pass  # нет прав — работаем на встроенных настройках
    cfg = load_config(cfg_path)
    if args.data_dir:
        cfg["data_dir"] = args.data_dir
    prepare_config(cfg)
    if args.interval:
        cfg["poll_interval_sec"] = args.interval

    if args.status:
        cmd_status(cfg)
        return 0

    storage, analyzer, notifier, tracker, client, tz = build_app(cfg)

    if args.hints_only:
        # лёгкий режим: перезаписать только табло подсказок (см. run_hints_refresh)
        run_hints_refresh(cfg, storage, analyzer, notifier, tracker, client, tz)
        return 0

    if args.test_telegram:
        ok = notifier.tg.send_info("✅ Сканер фор Marathonbet: тестовое сообщение — "
                                   "связь установлена")
        print("Telegram: OK" if ok else "Telegram: ОШИБКА (см. лог)")
        return 0 if ok else 1

    interval = int(cfg.get("poll_interval_sec", 300))
    notifier.info("═" * 72)
    notifier.info("  АВТОНОМНЫЙ СКАНЕР ФОР MARATHONBET — ТЕННИС — запуск")
    notifier.info(f"  прематч: {cfg.get('prematch_url')}")
    notifier.info(f"  лайв:    {cfg.get('live_url')}")
    track_ru = {"prematch": "только прематч", "live": "только лайв"}.get(
        str(cfg.get("track", "both")).strip().lower(), "прематч + лайв")
    notifier.info(f"  учёт:    {track_ru}")
    notifier.info(f"  интервал: {interval} с | данные: {cfg.get('data_dir')}"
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
