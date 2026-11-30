# -*- coding: utf-8 -*-
"""Оповещения: цветная консоль + Telegram."""
from __future__ import annotations

import logging
import json
import sys
import time
from typing import List, Optional

from mbapi import http_request

log = logging.getLogger("notifier")

import html as _html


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
        from mbapi import COVER_RU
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
