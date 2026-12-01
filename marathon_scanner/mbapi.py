# -*- coding: utf-8 -*-
"""HTTP-клиент и парсеры Marathonbet (теннис).

Используются три источника данных:
  1. Листинг прематча  GET /su/betting/Tennis+-+2398?interval=ALL_TIME
     -> события, игроки, время старта, основная фора (геймы)
  2. Листинг лайва     GET /su/live/<id спорта>  (теннис = 22723)
     -> live-события, текущий счёт, основная фора
  3. Страница матча    GET /su/betting/<path>  или  GET /su/live/<treeId>
     -> все линии фор: по геймам и по сетам (лестница)
  4. Результаты        POST /su/react/unionresults/resulttree
     -> финальные счёты матчей (с геймами по сетам), ~за 8 дней

Парсинг HTML регулярными выражениями: разметка Marathonbet стабильна,
все ключевые данные лежат в data-атрибутах.
"""
from __future__ import annotations

import gzip
import json
import logging
import re
import time
import urllib.error
import urllib.request
import zlib
from typing import Dict, List, Optional

from model import MatchSnapshot, Quote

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
