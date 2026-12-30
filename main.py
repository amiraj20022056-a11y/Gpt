#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SELF ZENIS | Soroush Plus self-bot + web panel
Developer: ZENIS

Everything (self-bot and web panel) lives in this single file.
Library: splusthon only (no Telethon).

Environment variables:
  PORT            web panel port (default 3000)
  TZ_NAME         timezone for the clock (default Asia/Tehran)
  AI_API_KEY      optional, enables the smart assistant command
  AI_MODEL        optional, default claude-sonnet-5-5
  AI_API_URL      optional, default https://api.anthropic.com/v1/messages
"""

import asyncio
import hashlib
import hmac
import json
import logging
import os
import random
import re
import secrets
import shutil
import signal
import sys
import time
import unicodedata
from collections import deque
from datetime import datetime
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import aiohttp
from aiohttp import web

try:
    from splusthon import SoroushClient, events
except ImportError:
    print("splusthon is not installed. Run: pip install -r requirements.txt")
    sys.exit(1)

try:
    from splusthon.tl.functions.account import UpdateProfileRequest
except Exception:
    UpdateProfileRequest = None

# Panel password is kept outside the public source repository.
PANEL_PASSWORD = os.environ.get("PANEL_PASSWORD", "").strip()

BRAND = "SELF ZENIS"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", os.path.join(BASE_DIR, "data"))
MAX_ACCOUNTS = 10
TZ = ZoneInfo(os.environ.get("TZ_NAME", "Asia/Tehran"))
MSG_LIMIT = 3500
START_TIMEOUT = 90   # seconds splusthon may take before it asks for the login code

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("selfzenis")


# ---------------------------------------------------------------- helpers

_CHAR_FIX = str.maketrans({
    "\u064a": "\u06cc", "\u0649": "\u06cc",
    "\u0643": "\u06a9", "\u0640": "",
    "\u0660": "0", "\u0661": "1", "\u0662": "2",
    "\u0663": "3", "\u0664": "4", "\u0665": "5",
    "\u0666": "6", "\u0667": "7", "\u0668": "8", "\u0669": "9",
})


def fix_chars(s: str) -> str:
    """Normalize Arabic/Persian glyph variants without changing message meaning."""
    return unicodedata.normalize("NFC", (s or "").translate(_CHAR_FIX))


def telegram_fa(text: str) -> str:
    """Readable Persian text normalization; actual font rendering remains client-side."""
    text = fix_chars(text).replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+([،؛؟.!,:])", r"\1", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def to_fa_digits(s: str) -> str:
    return s.translate(str.maketrans("0123456789", "\u06f0\u06f1\u06f2\u06f3\u06f4\u06f5\u06f6\u06f7\u06f8\u06f9"))


def fmt_duration(sec: float) -> str:
    sec = int(sec)
    d, r = divmod(sec, 86400)
    h, r = divmod(r, 3600)
    m, s = divmod(r, 60)
    parts = []
    if d:
        parts.append("%dd" % d)
    if h:
        parts.append("%dh" % h)
    if m:
        parts.append("%dm" % m)
    parts.append("%ds" % s)
    return " ".join(parts)


def onoff(word: str) -> Optional[bool]:
    w = fix_chars(word or "").strip().lower()
    if w in ("روشن", "فعال", "on", "1"):
        return True
    if w in ("خاموش", "غیرفعال", "غیر فعال", "off", "0"):
        return False
    return None


def deep_merge(default: Any, loaded: Any) -> Any:
    """Merge persisted JSON into defaults without trusting its shape."""
    if isinstance(default, dict):
        if not isinstance(loaded, dict):
            return json.loads(json.dumps(default))
        out = json.loads(json.dumps(default))
        for k, v in loaded.items():
            out[k] = deep_merge(default[k], v) if k in default else v
        return out
    if isinstance(default, list):
        return loaded if isinstance(loaded, list) else list(default)
    if default is not None and not isinstance(loaded, type(default)):
        return default
    return loaded


def chunk_text(text: str, size: int = MSG_LIMIT) -> List[str]:
    if len(text) <= size:
        return [text]
    out, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > size and cur:
            out.append(cur)
            cur = ""
        while len(line) > size:
            out.append(line[:size])
            line = line[size:]
        cur = (cur + "\n" + line) if cur else line
    if cur:
        out.append(cur)
    return out


def decorate(text: str) -> str:
    text = telegram_fa(text)
    if "\n" in text:
        return text + "\n\n" + BRAND
    return text + " | " + BRAND


# ---------------------------------------------------------------- storage

class Store:
    """Small JSON store: one file per section, atomic writes."""

    def __init__(self, folder: str):
        self.folder = folder
        os.makedirs(folder, exist_ok=True)
        self.data: Dict[str, Any] = {}

    def _path(self, name: str) -> str:
        return os.path.join(self.folder, name + ".json")

    def section(self, name: str, default: Dict[str, Any]) -> Dict[str, Any]:
        loaded = {}
        p = self._path(name)
        if os.path.exists(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
            except Exception as e:
                log.error("could not read %s: %s", p, e)
                try:
                    os.replace(p, p + ".corrupt-" + str(int(time.time())))
                except OSError:
                    pass
        self.data[name] = deep_merge(default, loaded)
        return self.data[name]

    def save(self, name: str) -> None:
        p = self._path(name)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data[name], f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)

    def reset(self, name: str, default: Dict[str, Any]) -> None:
        self.data[name].clear()
        self.data[name].update(json.loads(json.dumps(default)))
        self.save(name)


FEATURES = {
    "font": "فونت پیام‌ها",
    "clock": "فونت ساعت",
    "react": "ری‌اکشن خودکار",
    "autoreply": "پاسخ خودکار",
    "afk": "دور از دسترس",
    "friends": "دوستان",
    "translate": "ترجمه",
    "spell": "تصحیح املا",
    "forward": "فوروارد خودکار",
    "ai": "دستیار هوشمند",
    "tools": "ابزارهای پیام",
}

# alias (typed by the user) -> feature key
FEATURE_ALIASES = {
    "فونت": "font", "ساعت": "clock", "ریاکشن": "react", "ری اکشن": "react",
    "پاسخ خودکار": "autoreply", "پاسخخودکار": "autoreply", "دور": "afk",
    "دوست": "friends", "دوستان": "friends", "ترجمه": "translate",
    "املا": "spell", "فوروارد": "forward", "هوش": "ai", "ابزار": "tools",
    "ابزارها": "tools",
}

DEFAULTS = {
    "settings": {
        "enabled": True,
        "features": {"font": False, "clock": False, "react": False, "autoreply": False,
                     "afk": False, "friends": False, "translate": True, "spell": False,
                     "forward": False, "ai": True, "tools": True},
        "font": 1, "clock_style": 1, "base_name": "", "translate_target": "fa",
    },
    "friends": {"ids": {}, "texts": [], "mode": 1, "exempt": True},
    "quick": {"items": {}},
    "react": {"users": {}},
    "auto": {
        "reply_text": "سلام، الان در دسترس نیستم. بعداً پیام می‌دم.",
        "reply_delay": 2, "reply_interval": 300, "exceptions": [],
        "afk_text": "الان دور از دسترس هستم، به محض برگشتن جواب می‌دم.",
        "afk_interval": 600, "afk_since": 0,
    },
    "groups": {"items": {}},
    "forward": {"sources": [], "dests": [], "batch_size": 20, "batch_delay": 5,
                "send_delay": 1.0, "stats": {"sources": {}, "dests": {}}},
    "spell": {"fixes": {
        "خاهش": "خواهش", "خاسته": "خواسته", "اطلاعت": "اطلاعات", "مسله": "مسئله",
        "متاسفانه": "متأسفانه", "بلخره": "بالاخره", "انشالله": "ان‌شاءالله",
    }},
    "ai": {"system": "به فارسی، کوتاه و دقیق جواب بده."},
}


# ---------------------------------------------------------------- fonts

def _range_font(upper: int, lower: int):
    m = {}
    for i in range(26):
        m[chr(65 + i)] = chr(upper + i)
        m[chr(97 + i)] = chr(lower + i)
    return m


def _small_caps():
    src = "abcdefghijklmnopqrstuvwxyz"
    dst = "\u1d00\u0299\u1d04\u1d05\u1d07\ua730\u0262\u029c\u026a\u1d0a\u1d0b\u029f\u1d0d\u0274\u1d0f\u1d18\u01eb\u0280\ua731\u1d1b\u1d1c\u1d20\u1d21x\u028f\u1d22"
    return dict(zip(src, dst))


def _fullwidth():
    m = {chr(c): chr(c - 0x21 + 0xFF01) for c in range(0x21, 0x7F)}
    m[" "] = "\u3000"
    return m


LATIN_FONTS = {
    "bold": _range_font(0x1D400, 0x1D41A),
    "bold_italic": _range_font(0x1D468, 0x1D482),
    "bold_script": _range_font(0x1D4D0, 0x1D4EA),
    "bold_fraktur": _range_font(0x1D56C, 0x1D586),
    "sans": _range_font(0x1D5A0, 0x1D5BA),
    "sans_bold": _range_font(0x1D5D4, 0x1D5EE),
    "sans_italic": _range_font(0x1D608, 0x1D622),
    "mono": _range_font(0x1D670, 0x1D68A),
    "circled": _range_font(0x24B6, 0x24D0),
    "small_caps": _small_caps(),
    "fullwidth": _fullwidth(),
}

_NON_JOINING = set("\u0627\u0622\u062f\u0630\u0631\u0632\u0698\u0648\u0621\u0623\u0624\u0625")
_FA_LETTER = re.compile("[\u0621-\u063a\u0641-\u064a\u067e\u0686\u0698\u06a9\u06af\u06cc]")


def kashida(text: str) -> str:
    out = []
    for i, ch in enumerate(text):
        out.append(ch)
        nxt = text[i + 1] if i + 1 < len(text) else ""
        if _FA_LETTER.match(ch) and ch not in _NON_JOINING and _FA_LETTER.match(nxt or " "):
            out.append("\u0640")
    return "".join(out)


FONT_LIST = [
    ("فارسی استاندارد و خوانا (سبک تلگرام)", "telegram"),
]


_PROTECT = re.compile(r"(https?://\S+|www\.\S+|@\w+|#\w+|`[^`]*`)")


def apply_font(text: str, font_no: int) -> str:
    return telegram_fa(text)


CLOCK_STYLES = [
    "{name} | HH:MM",
    "{name} HH:MM (ارقام فارسی)",
    "{name} (HH:MM)",
    "{name} | HH:MM (ارقام Bold)",
    "{name} HH:MM (ارقام Fullwidth)",
]


def format_clock(name: str, style: int) -> str:
    hhmm = datetime.now(TZ).strftime("%H:%M")
    if style == 2:
        return "%s %s" % (name, to_fa_digits(hhmm))
    if style == 3:
        return "%s (%s)" % (name, hhmm)
    if style == 4:
        bold = {str(i): chr(0x1D7CE + i) for i in range(10)}
        return "%s | %s" % (name, "".join(bold.get(c, c) for c in hhmm))
    if style == 5:
        fw = {str(i): chr(0xFF10 + i) for i in range(10)}
        fw[":"] = "\uff1a"
        return "%s %s" % (name, "".join(fw.get(c, c) for c in hhmm))
    return "%s | %s" % (name, hhmm)


# ---------------------------------------------------------------- splusthon adapter

class Unsupported(Exception):
    """The installed splusthon does not expose this capability."""


class Api:
    """The only place that talks to splusthon objects.

    The calls used by the original working script (jagi.py) are: start, get_me, on,
    send_message, forward_messages, get_entity, get_participants, run_until_disconnected,
    client(UpdateProfileRequest) and event.get_reply_message. Everything else is probed
    with getattr and reported as unsupported when missing, never faked.
    """

    def __init__(self, client):
        self.c = client

    def has(self, name: str) -> bool:
        return callable(getattr(self.c, name, None))

    def caps(self) -> Dict[str, bool]:
        return {
            "edit_message": self.has("edit_message"),
            "delete_messages": self.has("delete_messages"),
            "get_messages": self.has("get_messages"),
            "get_dialogs": self.has("get_dialogs") or self.has("iter_dialogs"),
            "forward_messages": self.has("forward_messages"),
            "send_reaction": self.has("send_reaction"),
            "download_media": self.has("download_media"),
            "update_profile": UpdateProfileRequest is not None,
        }

    async def send(self, chat, text, reply_to=None):
        if reply_to is None:
            return await self.c.send_message(chat, text)
        return await self.c.send_message(chat, text, reply_to=reply_to)

    async def edit(self, event, text):
        ed = getattr(event, "edit", None)
        if callable(ed):
            return await ed(text)
        if self.has("edit_message"):
            return await self.c.edit_message(event.chat_id, event.message.id, text)
        raise Unsupported("edit_message")

    async def delete(self, chat, ids):
        if not self.has("delete_messages"):
            raise Unsupported("delete_messages")
        return await self.c.delete_messages(chat, ids)

    async def messages(self, chat, limit=50, search=None):
        if not self.has("get_messages"):
            raise Unsupported("get_messages")
        if search:
            try:
                return await self.c.get_messages(chat, limit=limit, search=search)
            except TypeError:
                pass
        return await self.c.get_messages(chat, limit=limit)

    async def dialogs(self, limit=60):
        if self.has("get_dialogs"):
            return await self.c.get_dialogs(limit=limit)
        if self.has("iter_dialogs"):
            out = []
            async for d in self.c.iter_dialogs(limit=limit):
                out.append(d)
            return out
        raise Unsupported("get_dialogs")

    async def message(self, chat, mid):
        if not self.has("get_messages"):
            raise Unsupported("get_messages")
        return await self.c.get_messages(chat, ids=mid)

    async def forward(self, to, message):
        if not self.has("forward_messages"):
            raise Unsupported("forward_messages")
        return await self.c.forward_messages(to, messages=message)

    async def react(self, chat, msg_id, emoji):
        if not self.has("send_reaction"):
            raise Unsupported("send_reaction")
        return await self.c.send_reaction(chat, msg_id, emoji)

    async def download(self, message):
        if not self.has("download_media"):
            raise Unsupported("download_media")
        return await self.c.download_media(message, file=bytes)

    async def set_name(self, first_name):
        if UpdateProfileRequest is None:
            raise Unsupported("UpdateProfileRequest")
        return await self.c(UpdateProfileRequest(first_name=first_name))


# ---------------------------------------------------------------- command registry

SECTIONS = [
    "مدیریت حساب", "تنظیمات عمومی", "فونت پیام‌ها", "فونت ساعت", "ری‌اکشن خودکار",
    "پاسخ‌های سریع", "مدیریت دوستان", "پاسخ خودکار", "دور از دسترس", "امنیت و حفاظت",
    "دستیار هوشمند", "ترجمه", "تصحیح املا", "ابزارهای پیام", "فوروارد خودکار",
    "مدیریت گروه‌های فوروارد", "وضعیت سلف", "راهنمای دستورات",
]

COMMANDS: List[Dict[str, Any]] = []
_MATCHERS: List[Any] = []


def cmd(section: int, usage: str, *keys: str):
    def deco(fn):
        entry = {"section": section, "usage": usage, "fn": fn, "name": keys[0]}
        COMMANDS.append(entry)
        for k in keys:
            words = fix_chars(k).split()
            pat = r"^\.\s*" + r"[\s\u200c]+".join(re.escape(w) for w in words) + r"(?=\s|$)"
            _MATCHERS.append((len(words), len(k), re.compile(pat), entry))
        _MATCHERS.sort(key=lambda t: (-t[0], -t[1]))
        return fn
    return deco


def find_command(text: str):
    t = fix_chars(text.strip())
    for _, _, rx, entry in _MATCHERS:
        m = rx.match(t)
        if m:
            return entry, t[m.end():].strip()
    return None, ""


# ---------------------------------------------------------------- account runtime

class Ctx:
    def __init__(self, acct: "Account", event, rest: str):
        self.acct = acct
        self.event = event
        self.rest = rest
        self.args = rest.split()
        self._replied = None
        self._replied_loaded = False

    async def reply(self, text: str):
        await self.acct.reply(self.event, text)

    async def replied(self):
        if not self._replied_loaded:
            self._replied_loaded = True
            try:
                self._replied = await self.event.get_reply_message()
            except Exception:
                self._replied = None
        return self._replied

    async def target_id(self, args: List[str]):
        """User id from the replied message, else from the first numeric argument.
        Returns (id or None, remaining args)."""
        r = await self.replied()
        if r is not None and getattr(r, "sender_id", None):
            return int(r.sender_id), args
        if args and re.fullmatch(r"-?\d+", args[0]):
            return int(args[0]), args[1:]
        return None, args


class Account:
    def __init__(self, mgr: "Manager", idx: int):
        self.mgr = mgr
        self.idx = idx
        self.folder = os.path.join(DATA_DIR, "acc_%d" % idx)
        self.store = Store(self.folder)
        self.meta = self.store.section("meta", {"phone": "", "logged_in": False})
        self.s = self.store.section("settings", DEFAULTS["settings"])
        self.friends = self.store.section("friends", DEFAULTS["friends"])
        self.quick = self.store.section("quick", DEFAULTS["quick"])
        self.react_cfg = self.store.section("react", DEFAULTS["react"])
        self.auto = self.store.section("auto", DEFAULTS["auto"])
        self.groups = self.store.section("groups", DEFAULTS["groups"])
        self.fwd = self.store.section("forward", DEFAULTS["forward"])
        self.spell = self.store.section("spell", DEFAULTS["spell"])
        self.ai = self.store.section("ai", DEFAULTS["ai"])

        self.client = None
        self.api: Optional[Api] = None
        self.me = None
        self.status = "idle"          # idle, connecting, wait_code, online, error
        self.error = ""
        self.interactive = False
        self.code_future: Optional[asyncio.Future] = None
        self.code_requested = False
        self.connect_task: Optional[asyncio.Task] = None
        self._connect_lock = asyncio.Lock()
        self._disconnecting = False
        self.started_at = 0.0
        self.errors = deque(maxlen=20)
        self.denied = deque(maxlen=10)
        self.denied_count = 0
        self.tasks: List[asyncio.Task] = []
        self.bg: set = set()
        self.run_task: Optional[asyncio.Task] = None
        self.reconnect_task: Optional[asyncio.Task] = None
        self.fwd_queue: asyncio.Queue = asyncio.Queue(maxsize=200)
        self.fwd_dropped = 0
        self.last_auto: Dict[int, float] = {}
        self.last_afk: Dict[int, float] = {}
        self.last_clock_name = ""
        self.unsupported_seen: set = set()

    # ---- persistence helpers
    def save(self, *names: str):
        for n in names:
            self.store.save(n)

    def err(self, msg: str):
        self.errors.append("%s %s" % (datetime.now(TZ).strftime("%H:%M:%S"), msg))
        log.warning("[acc %d] %s", self.idx, msg)

    def note_unsupported(self, name: str):
        if name not in self.unsupported_seen:
            self.unsupported_seen.add(name)
            self.err("unsupported by splusthon: %s" % name)

    def spawn(self, coro):
        t = asyncio.create_task(self._guard(coro))
        self.bg.add(t)
        t.add_done_callback(self.bg.discard)
        return t

    async def _guard(self, coro):
        try:
            await coro
        except asyncio.CancelledError:
            raise
        except Unsupported as e:
            self.note_unsupported(str(e))
        except Exception as e:
            self.err("%s: %s" % (type(e).__name__, e))

    # ---- connection
    def set_status(self, st: str, error: str = ""):
        self.status = st
        self.error = error

    async def _code_callback(self):
        if not self.interactive:
            raise RuntimeError("session expired, log in again from the panel")
        self.code_requested = True
        log.info("[acc %d] splusthon asked for the login code", self.idx)
        self.set_status("wait_code")
        self.code_future = asyncio.get_running_loop().create_future()
        try:
            return await asyncio.wait_for(self.code_future, 300)
        finally:
            self.code_future = None
            if self.status == "wait_code":
                self.set_status("connecting")

    def submit_code(self, code: str) -> bool:
        if self.code_future and not self.code_future.done():
            self.code_future.set_result(code.strip())
            return True
        return False

    def begin_connect(self, phone: Optional[str] = None, password: Optional[str] = None,
                      interactive: bool = True) -> bool:
        """Schedule exactly one connection attempt without pre-setting status."""
        if self.connect_task and not self.connect_task.done():
            return False
        if self.status in ("connecting", "wait_code", "online"):
            return False
        self._disconnecting = False
        self.set_status("connecting")
        task = asyncio.create_task(
            self.connect(phone=phone, password=password, interactive=interactive))
        self.connect_task = task
        def _clear(done):
            if self.connect_task is done:
                self.connect_task = None
        task.add_done_callback(_clear)
        return True

    async def connect(self, phone: Optional[str] = None, password: Optional[str] = None,
                      interactive: bool = True):
        async with self._connect_lock:
            current = asyncio.current_task()
            if self.status in ("connecting", "wait_code", "online") and self.connect_task is not current:
                return
            self.interactive = interactive
            phone = phone or self.meta.get("phone") or ""
            if not phone:
                self.set_status("idle", "phone number is required")
                return
            self.set_status("connecting")
            start_task = None
            client = None
            try:
                os.makedirs(self.folder, exist_ok=True)
                client = SoroushClient(os.path.join(self.folder, "session"))
                self.client = client
                self.api = Api(client)
                client.on(events.NewMessage)(self.on_message)
                kwargs = {"phone": phone, "code_callback": self._code_callback}
                if password:
                    kwargs["password"] = password
                self.code_requested = False
                log.info("[acc %d] calling splusthon start() using the same direct-await flow as the working jagi.py", self.idx)
                # Match the previously working jagi.py flow exactly: await start() directly.
                # The web request is already running this coroutine in a background task,
                # so the panel remains responsive while _code_callback waits for the code.
                await asyncio.wait_for(client.start(**kwargs), timeout=360)
                log.info("[acc %d] splusthon start() completed; fetching account profile", self.idx)
                self.me = await asyncio.wait_for(client.get_me(), timeout=45)
                if self.me is None:
                    raise RuntimeError("splusthon returned no account profile after login")
            except asyncio.CancelledError:
                if start_task and not start_task.done():
                    start_task.cancel()
                    await asyncio.gather(start_task, return_exceptions=True)
                if client is not None:
                    try:
                        result = client.disconnect()
                        if asyncio.iscoroutine(result):
                            await result
                    except Exception:
                        pass
                self.client = None
                self.api = None
                self.me = None
                self.set_status("idle")
                raise
            except Exception as e:
                if start_task and not start_task.done():
                    start_task.cancel()
                    await asyncio.gather(start_task, return_exceptions=True)
                if client is not None:
                    try:
                        result = client.disconnect()
                        if asyncio.iscoroutine(result):
                            await result
                    except Exception as close_error:
                        self.err("cleanup after connection failure: %s" % close_error)
                self.client = None
                self.api = None
                self.me = None
                self.set_status("error", "%s: %s" % (type(e).__name__, e))
                self.err("connect failed: %s" % self.error)
                return
            self.meta["phone"] = phone
            self.meta["logged_in"] = True
            self.save("meta")
            self.started_at = time.time()
            self.set_status("online")
            log.info("[acc %d] online as %s", self.idx, getattr(self.me, "first_name", "?"))
            if not self.s["base_name"]:
                self.s["base_name"] = (getattr(self.me, "first_name", "") or "").split("|")[0].strip()
                self.save("settings")
            self.tasks = [
                asyncio.create_task(self._guard(self.clock_loop())),
                asyncio.create_task(self._guard(self.forward_worker())),
            ]
            self.run_task = asyncio.create_task(self._run_client())
        # Do not keep a completed task in the account state.
        if self.connect_task is asyncio.current_task():
            self.connect_task = None

    async def _run_client(self):
        try:
            await self.client.run_until_disconnected()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.err("connection lost: %s" % e)
        if self.status == "online" and not self._disconnecting:
            self.set_status("error", "connection closed; automatic reconnect started")
            self.err(self.error)
            old_client = self.client
            self.client = None
            self.api = None
            if old_client is not None:
                try:
                    close_result = old_client.disconnect()
                    if asyncio.iscoroutine(close_result):
                        await asyncio.wait_for(close_result, timeout=15)
                except Exception as close_error:
                    self.err("cleanup after connection loss: %s" % close_error)
            self._schedule_reconnect()

    def _schedule_reconnect(self):
        if self._disconnecting or not self.meta.get("logged_in"):
            return
        if self.reconnect_task and not self.reconnect_task.done():
            return
        task = asyncio.create_task(self._reconnect_loop())
        self.reconnect_task = task
        def _clear(done):
            if self.reconnect_task is done:
                self.reconnect_task = None
        task.add_done_callback(_clear)

    async def _reconnect_loop(self):
        # Bounded retries avoid a tight loop when the host or Soroush is unavailable.
        for attempt in range(5):
            delay = min(60, 5 * (2 ** attempt))
            await asyncio.sleep(delay)
            if self._disconnecting or self.status == "online":
                return
            if self.begin_connect(interactive=False):
                task = self.connect_task
                if task:
                    await asyncio.gather(task, return_exceptions=True)
            if self.status == "online":
                return
        if not self._disconnecting and self.status != "online":
            self.set_status("error", "automatic reconnect failed after 5 attempts; reconnect from the panel")
            self.err(self.error)

    async def disconnect(self, forget: bool = False):
        self._disconnecting = True
        current = asyncio.current_task()
        ct = self.connect_task
        if ct and not ct.done() and ct is not current:
            ct.cancel()
            await asyncio.gather(ct, return_exceptions=True)
        self.connect_task = None
        if self.code_future and not self.code_future.done():
            self.code_future.cancel()
        all_tasks = list(self.tasks) + list(self.bg)
        if self.run_task:
            all_tasks.append(self.run_task)
        if self.reconnect_task:
            all_tasks.append(self.reconnect_task)
        for task in all_tasks:
            if task and task is not current and not task.done():
                task.cancel()
        wait_tasks = [t for t in all_tasks if t and t is not current]
        if wait_tasks:
            await asyncio.gather(*wait_tasks, return_exceptions=True)
        self.tasks = []
        self.bg.clear()
        self.run_task = None
        self.reconnect_task = None
        client = self.client
        if client is not None:
            try:
                d = getattr(client, "disconnect", None)
                if callable(d):
                    r = d()
                    if asyncio.iscoroutine(r):
                        await asyncio.wait_for(r, timeout=15)
            except Exception as e:
                self.err("disconnect: %s" % e)
        self.client = None
        self.api = None
        self.me = None
        self.set_status("idle")
        if forget:
            self.meta["logged_in"] = False
            self.save("meta")

    async def restart(self):
        await asyncio.sleep(1)
        await self.disconnect()
        await asyncio.sleep(1)
        self.begin_connect(interactive=False)

    # ---- replies
    async def reply(self, event, text: str):
        chunks = chunk_text(decorate(text))
        try:
            await self.api.edit(event, chunks[0])
        except Exception as e:
            if not isinstance(e, Unsupported):
                self.err("edit failed, sending instead: %s" % e)
            else:
                self.note_unsupported("edit_message")
            await self.api.send(event.chat_id, chunks[0], reply_to=event.message.id)
        for extra in chunks[1:]:
            await self.api.send(event.chat_id, extra)

    # ---- event entry
    async def on_message(self, event):
        try:
            await self.dispatch(event)
        except Exception as e:
            self.err("handler %s: %s" % (type(e).__name__, e))

    def is_private(self, event) -> bool:
        v = getattr(event, "is_private", None)
        if isinstance(v, bool):
            return v
        return event.chat_id == event.sender_id

    async def dispatch(self, event):
        if self.me is None:
            return
        text = event.raw_text or ""
        sender = event.sender_id
        out = bool(getattr(event, "out", False)) or sender == self.me.id
        chat = event.chat_id
        is_command_like = text.startswith(".")

        if out:
            if is_command_like:
                entry, rest = find_command(text)
                if entry is None:
                    return
                if not self.s["enabled"] and entry["name"] != "روشن":
                    return
                ctx = Ctx(self, event, rest)
                try:
                    await entry["fn"](ctx)
                except Unsupported as e:
                    self.note_unsupported(str(e))
                    await ctx.reply("این قابلیت در splusthon نصب‌شده پشتیبانی نمی‌شود: %s" % e)
                except Exception as e:
                    self.err("command %s: %s: %s" % (entry["name"], type(e).__name__, e))
                    await ctx.reply("خطا در اجرای دستور: %s" % e)
                return
            if self.s["enabled"]:
                await self.outgoing_text(event, text)
            if self.s["enabled"] and self.s["features"]["forward"] and str(chat) in self.fwd["sources"]:
                self.queue_forward(chat, event.message)
            return

        # incoming message from somebody else
        if is_command_like and find_command(text)[0] is not None:
            self.denied_count += 1
            self.denied.append("%s sender=%s chat=%s" % (datetime.now(TZ).strftime("%H:%M:%S"), sender, chat))
            return
        if not self.s["enabled"]:
            return
        f = self.s["features"]
        if f["forward"] and str(chat) in self.fwd["sources"]:
            self.queue_forward(chat, event.message)
        if f["react"] and str(sender) in self.react_cfg["users"]:
            self.spawn(self.api.react(chat, event.message.id, self.react_cfg["users"][str(sender)]))
        is_friend = str(sender) in self.friends["ids"]
        if f["friends"] and is_friend:
            self.spawn(self.friend_replies(event))
        if self.is_private(event):
            if is_friend and f["friends"] and self.friends["exempt"]:
                return
            if str(sender) in self.auto["exceptions"]:
                return
            if f["afk"]:
                self.spawn(self.auto_answer(event, afk=True))
            elif f["autoreply"]:
                self.spawn(self.auto_answer(event, afk=False))

    # ---- outgoing text rewriting
    async def outgoing_text(self, event, text: str):
        f = self.s["features"]
        new = telegram_fa(text)
        if f["spell"]:
            new = self.fix_spelling(new)
        if f["font"] and self.s["font"] > 0:
            new = apply_font(new, self.s["font"])
        if new != text:
            try:
                await self.api.edit(event, new)
            except Unsupported:
                self.note_unsupported("edit_message")
            except Exception as e:
                self.err("rewrite failed: %s" % e)

    def fix_spelling(self, text: str) -> str:
        text = fix_chars(text)
        for wrong, right in self.spell["fixes"].items():
            text = re.sub(r"(?<![\u0600-\u06ff])%s(?![\u0600-\u06ff])" % re.escape(wrong), right, text)
        text = re.sub(r"[ \t]+([\u060c\u061b\u061f.!?,;:])", r"\1", text)
        text = re.sub(r"[ \t]{2,}", " ", text)
        return text

    # ---- automatic answers
    async def auto_answer(self, event, afk: bool):
        sender = event.sender_id
        now = time.time()
        table = self.last_afk if afk else self.last_auto
        interval = self.auto["afk_interval"] if afk else self.auto["reply_interval"]
        if now - table.get(sender, 0) < interval:
            return
        table[sender] = now
        await asyncio.sleep(max(0, float(self.auto["reply_delay"])))
        text = self.auto["afk_text"] if afk else self.auto["reply_text"]
        await self.api.send(event.chat_id, text, reply_to=event.message.id)

    async def friend_replies(self, event):
        texts = self.friends["texts"]
        if not texts:
            return
        n = 5 if int(self.friends["mode"]) == 5 else 1
        for _ in range(n):
            if not self.s["features"]["friends"]:
                return
            await self.api.send(event.chat_id, random.choice(texts), reply_to=event.message.id)
            await asyncio.sleep(0.6)

    # ---- clock
    def clock_name(self) -> str:
        base = self.s["base_name"] or (getattr(self.me, "first_name", "") or "")
        return format_clock(base, int(self.s["clock_style"]))

    async def clock_loop(self):
        while True:
            try:
                if self.s["enabled"] and self.s["features"]["clock"]:
                    name = self.clock_name()
                    if name != self.last_clock_name:
                        await self.api.set_name(name)
                        self.last_clock_name = name
            except Unsupported as e:
                self.s["features"]["clock"] = False
                self.save("settings")
                self.note_unsupported(str(e))
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.err("clock: %s" % e)
                await asyncio.sleep(120)
            await asyncio.sleep(60 - (time.time() % 60) + 1)

    # ---- forward system
    def queue_forward(self, chat, message):
        try:
            self.fwd_queue.put_nowait((chat, message))
        except asyncio.QueueFull:
            self.fwd_dropped += 1

    def clear_queue(self) -> int:
        n = 0
        while not self.fwd_queue.empty():
            try:
                self.fwd_queue.get_nowait()
                n += 1
            except asyncio.QueueEmpty:
                break
        return n

    async def forward_worker(self):
        while True:
            chat, message = await self.fwd_queue.get()
            try:
                await self.forward_one(chat, message)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.err("forward: %s" % e)

    async def forward_one(self, chat, message):
        dests = [d for d in self.fwd["dests"]]
        size = max(1, min(20, int(self.fwd["batch_size"])))
        batches = [dests[i:i + size] for i in range(0, len(dests), size)]
        src = self.fwd["stats"]["sources"].setdefault(str(chat), {"seen": 0})
        src["seen"] = src.get("seen", 0) + 1
        for bi, batch in enumerate(batches):
            for d in batch:
                if not (self.s["enabled"] and self.s["features"]["forward"]):
                    return
                st = self.fwd["stats"]["dests"].setdefault(str(d), {"sent": 0, "failed": 0})
                try:
                    await self.api.forward(int(d), message)
                    st["sent"] += 1
                except Unsupported:
                    self.note_unsupported("forward_messages")
                    self.s["features"]["forward"] = False
                    self.save("settings")
                    return
                except Exception as e:
                    st["failed"] += 1
                    self.err("forward to %s: %s" % (d, e))
                await asyncio.sleep(float(self.fwd["send_delay"]))
            if bi < len(batches) - 1:
                await asyncio.sleep(float(self.fwd["batch_delay"]))
        self.save("forward")

    # ---- services
    async def translate(self, text: str, target: str) -> str:
        params = {"client": "gtx", "sl": "auto", "tl": target, "dt": "t", "q": text}
        async with self.mgr.http.get("https://translate.googleapis.com/translate_a/single",
                                     params=params, timeout=aiohttp.ClientTimeout(total=15)) as r:
            if r.status != 200:
                raise RuntimeError("translate service answered %d" % r.status)
            data = await r.json(content_type=None)
        return "".join(p[0] for p in data[0] if p and p[0])

    async def ask_ai(self, prompt: str) -> str:
        key = os.environ.get("AI_API_KEY", "")
        if not key:
            raise RuntimeError("AI_API_KEY is not set on the host")
        url = os.environ.get("AI_API_URL", "https://api.anthropic.com/v1/messages")
        body = {"model": os.environ.get("AI_MODEL", "claude-sonnet-5-5"), "max_tokens": 800,
                "system": self.ai["system"], "messages": [{"role": "user", "content": prompt}]}
        headers = {"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"}
        async with self.mgr.http.post(url, json=body, headers=headers,
                                      timeout=aiohttp.ClientTimeout(total=60)) as r:
            data = await r.json(content_type=None)
            if r.status != 200:
                raise RuntimeError("AI service answered %d" % r.status)
        return "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text").strip()

    def status_text(self) -> str:
        on = [FEATURES[k] for k, v in self.s["features"].items() if v]
        ft = self.s["features"]["forward"]
        caps = self.api.caps() if self.api else {}
        missing = [k for k, v in caps.items() if not v]
        name = getattr(self.me, "first_name", "-") if self.me else "-"
        uid = getattr(self.me, "id", "-") if self.me else "-"
        lines = [
            "SELF ZENIS | STATUS",
            "اتصال: %s (%s - %s)" % (self.status_fa(), name, uid),
            "سلف: %s" % ("روشن" if self.s["enabled"] else "خاموش"),
            "زمان فعالیت: %s" % (fmt_duration(time.time() - self.started_at) if self.started_at else "-"),
            "قابلیت‌های فعال: %s" % ("، ".join(on) if on else "هیچ"),
            "گروه‌های ثبت‌شده: %d" % len(self.groups["items"]),
            "منابع فوروارد: %d" % len(self.fwd["sources"]),
            "مقصدهای فوروارد: %d" % len(self.fwd["dests"]),
            "سیستم فوروارد: %s (صف: %d)" % ("روشن" if ft else "خاموش", self.fwd_queue.qsize()),
        ]
        if missing:
            lines.append("پشتیبانی‌نشده در splusthon: %s" % "، ".join(missing))
        if self.errors:
            lines.append("آخرین خطاها:")
            lines.extend(list(self.errors)[-3:])
        else:
            lines.append("آخرین خطاها: ندارد")
        return "\n".join(lines)

    def status_fa(self) -> str:
        return {"idle": "قطع", "connecting": "در حال اتصال", "wait_code": "منتظر کد",
                "online": "متصل", "error": "خطا"}.get(self.status, self.status)


# ---------------------------------------------------------------- commands

def feature_key(name: str) -> Optional[str]:
    n = " ".join(fix_chars(name).replace("\u200c", " ").split())
    return FEATURE_ALIASES.get(n) or FEATURE_ALIASES.get(n.replace(" ", ""))


async def chat_title(ctx: Ctx) -> str:
    try:
        ch = await ctx.event.get_chat()
    except Exception:
        ch = None
    for a in ("title", "first_name", "name", "username"):
        v = getattr(ch, a, None)
        if v:
            return str(v)
    return str(ctx.event.chat_id)


async def edit_raw(acct: Account, event, text: str):
    try:
        await acct.api.edit(event, text)
    except Unsupported:
        acct.note_unsupported("edit_message")
        await acct.api.send(event.chat_id, text, reply_to=event.message.id)


def need(ctx: Ctx, feature: str) -> bool:
    return bool(ctx.acct.s["features"].get(feature))


# ---- 1. account

@cmd(1, ".حساب  |  .اتصال  |  .ریستارت  |  .قطع اتصال  |  .جلسه  |  .خطاها", "حساب")
async def c_account(ctx: Ctx):
    a = ctx.acct
    me = a.me
    await ctx.reply("\n".join([
        "نام: %s" % getattr(me, "first_name", "-"),
        "شناسه: %s" % getattr(me, "id", "-"),
        "نام کاربری: %s" % (getattr(me, "username", None) or "-"),
        "شماره: %s" % (getattr(me, "phone", None) or a.meta.get("phone") or "-"),
        "شماره حساب در سلف: %d" % a.idx,
        "وضعیت اتصال: %s" % a.status_fa(),
    ]))


@cmd(1, ".اتصال", "اتصال")
async def c_conn(ctx: Ctx):
    a = ctx.acct
    msg = "وضعیت اتصال: %s" % a.status_fa()
    if a.error:
        msg += "\nخطا: %s" % a.error
    await ctx.reply(msg)


@cmd(1, ".ریستارت", "ریستارت")
async def c_restart(ctx: Ctx):
    await ctx.reply("سلف در حال راه‌اندازی مجدد است")
    asyncio.create_task(ctx.acct.restart())


@cmd(1, ".قطع اتصال", "قطع اتصال")
async def c_disconnect(ctx: Ctx):
    await ctx.reply("اتصال قطع شد. برای اتصال مجدد از پنل وب استفاده کن")
    asyncio.create_task(ctx.acct.disconnect())


@cmd(1, ".جلسه", "جلسه")
async def c_session(ctx: Ctx):
    a = ctx.acct
    files = [f for f in os.listdir(a.folder) if f.startswith("session")]
    phone = a.meta.get("phone") or ""
    masked = phone[:4] + "***" + phone[-2:] if len(phone) > 6 else "-"
    await ctx.reply("\n".join([
        "شماره ذخیره‌شده: %s" % masked,
        "فایل‌های نشست: %d" % len(files),
        "ورود قبلی موفق: %s" % ("بله" if a.meta.get("logged_in") else "خیر"),
    ]))


@cmd(1, ".خطاها", "خطاها")
async def c_errors(ctx: Ctx):
    e = list(ctx.acct.errors)
    await ctx.reply("\n".join(e[-10:]) if e else "خطایی ثبت نشده")


# ---- 2. general

@cmd(2, ".روشن  |  .خاموش", "روشن")
async def c_on(ctx: Ctx):
    ctx.acct.s["enabled"] = True
    ctx.acct.save("settings")
    await ctx.reply("سلف روشن شد")


@cmd(2, ".روشن  |  .خاموش", "خاموش")
async def c_off(ctx: Ctx):
    ctx.acct.s["enabled"] = False
    ctx.acct.save("settings")
    await ctx.reply("سلف خاموش شد. برای روشن کردن .روشن بفرست")


@cmd(2, ".قابلیت نام روشن|خاموش   (مثال: .قابلیت پاسخ خودکار روشن)", "قابلیت")
async def c_feature(ctx: Ctx):
    if len(ctx.args) < 2 or onoff(ctx.args[-1]) is None:
        await ctx.reply("فرمت: .قابلیت نام روشن|خاموش\nنام‌ها: " + "، ".join(sorted(set(FEATURE_ALIASES))))
        return
    val = onoff(ctx.args[-1])
    key = feature_key(" ".join(ctx.args[:-1]))
    if not key:
        await ctx.reply("قابلیتی با این نام نیست. فهرست: .قابلیت ها")
        return
    ctx.acct.s["features"][key] = val
    ctx.acct.save("settings")
    await ctx.reply("%s %s شد" % (FEATURES[key], "روشن" if val else "خاموش"))


@cmd(2, ".قابلیت ها", "قابلیت ها", "قابلیتها")
async def c_features(ctx: Ctx):
    f = ctx.acct.s["features"]
    on = ["%s" % FEATURES[k] for k, v in f.items() if v]
    off = ["%s" % FEATURES[k] for k, v in f.items() if not v]
    await ctx.reply("فعال:\n%s\n\nغیرفعال:\n%s" % ("\n".join(on) or "-", "\n".join(off) or "-"))


@cmd(2, ".بازنشانی تنظیمات تایید", "بازنشانی تنظیمات")
async def c_reset(ctx: Ctx):
    if not ctx.args or ctx.args[0] != "تایید":
        await ctx.reply("برای بازگردانی تنظیمات پیش‌فرض بفرست: .بازنشانی تنظیمات تایید")
        return
    a = ctx.acct
    for name, attr in (("settings", "s"), ("auto", "auto"), ("friends", "friends"),
                       ("react", "react_cfg"), ("quick", "quick"), ("spell", "spell"), ("ai", "ai")):
        a.store.reset(name, DEFAULTS[name])
    await ctx.reply("تنظیمات به حالت پیش‌فرض برگشت (گروه‌ها و فوروارد دست‌نخورده ماندند)")


@cmd(2, ".آیدی   (روی یک پیام ریپلای کن تا شناسه فرستنده را ببینی)", "آیدی", "ایدی")
async def c_id(ctx: Ctx):
    lines = ["شناسه چت: %s" % ctx.event.chat_id, "شناسه من: %s" % getattr(ctx.acct.me, "id", "-")]
    r = await ctx.replied()
    if r is not None:
        lines.append("شناسه فرستنده پیام ریپلای‌شده: %s" % getattr(r, "sender_id", "-"))
    await ctx.reply("\n".join(lines))


# ---- 3. message fonts

@cmd(3, ".لیست فونت", "لیست فونت")
async def c_font_list(ctx: Ctx):
    sample = "Zenis 123 سلام"
    lines = []
    for i, (title, _) in enumerate(FONT_LIST, 1):
        lines.append("%d. %s : %s" % (i, title, apply_font(sample, i)))
    await ctx.reply("\n".join(lines))


@cmd(3, ".فونت   |   .فونت 3   |   .فونت روشن   |   .فونت خاموش", "فونت")
async def c_font(ctx: Ctx):
    a = ctx.acct
    arg = ctx.args[0] if ctx.args else ""
    if arg.isdigit():
        n = int(arg)
        if not 1 <= n <= len(FONT_LIST):
            await ctx.reply("شماره فونت بین 1 تا %d است" % len(FONT_LIST))
            return
        a.s["font"] = n
        a.s["features"]["font"] = True
        a.save("settings")
        await ctx.reply("فونت %d (%s) فعال شد" % (n, FONT_LIST[n - 1][0]))
    elif onoff(arg) is not None:
        a.s["features"]["font"] = onoff(arg)
        a.save("settings")
        await ctx.reply("فونت پیام‌ها %s شد" % ("روشن" if onoff(arg) else "خاموش"))
    else:
        cur = FONT_LIST[a.s["font"] - 1][0] if 1 <= a.s["font"] <= len(FONT_LIST) else "-"
        await ctx.reply("وضعیت: %s | فونت فعلی: %s\n.لیست فونت برای دیدن فونت‌ها" %
                        ("روشن" if a.s["features"]["font"] else "خاموش", cur))


# ---- 4. clock

@cmd(4, ".ساعت روشن|خاموش|وضعیت   |   .سبک ساعت [شماره]   |   .نام پایه نام", "ساعت")
async def c_clock(ctx: Ctx):
    a = ctx.acct
    arg = ctx.args[0] if ctx.args else "وضعیت"
    if onoff(arg) is True:
        if not a.s["base_name"]:
            a.s["base_name"] = getattr(a.me, "first_name", "") or ""
        a.s["features"]["clock"] = True
        a.save("settings")
        a.last_clock_name = ""
        name = a.clock_name()
        await a.api.set_name(name)
        a.last_clock_name = name
        await ctx.reply("ساعت پروفایل روشن شد، هر دقیقه به‌روز می‌شود")
    elif onoff(arg) is False:
        a.s["features"]["clock"] = False
        a.save("settings")
        base = a.s["base_name"]
        if base:
            try:
                await a.api.set_name(base)
            except Exception as e:
                a.err("restore name: %s" % e)
        await ctx.reply("ساعت پروفایل خاموش شد و نام اصلی برگشت")
    else:
        await ctx.reply("وضعیت: %s | سبک: %d | نام پایه: %s\nنمونه: %s" % (
            "روشن" if a.s["features"]["clock"] else "خاموش", a.s["clock_style"],
            a.s["base_name"] or "-", a.clock_name()))


@cmd(4, ".سبک ساعت [شماره]", "سبک ساعت")
async def c_clock_style(ctx: Ctx):
    a = ctx.acct
    if ctx.args and ctx.args[0].isdigit() and 1 <= int(ctx.args[0]) <= len(CLOCK_STYLES):
        a.s["clock_style"] = int(ctx.args[0])
        a.last_clock_name = ""
        a.save("settings")
        await ctx.reply("سبک %s انتخاب شد. نمونه: %s" % (ctx.args[0], a.clock_name()))
        return
    lines = []
    for i, st in enumerate(CLOCK_STYLES, 1):
        lines.append("%d. %s | نمونه: %s" % (i, st, format_clock(a.s["base_name"] or "Name", i)))
    await ctx.reply("\n".join(lines))


@cmd(4, ".نام پایه نام", "نام پایه")
async def c_base_name(ctx: Ctx):
    if not ctx.rest:
        await ctx.reply("نام پایه فعلی: %s" % (ctx.acct.s["base_name"] or "-"))
        return
    ctx.acct.s["base_name"] = ctx.rest
    ctx.acct.last_clock_name = ""
    ctx.acct.save("settings")
    await ctx.reply("نام پایه ذخیره شد: %s" % ctx.rest)


# ---- 5. auto reaction

@cmd(5, ".ری اکشن 🤣  (ریپلای روی پیام شخص)   |   .ری اکشن حذف (ریپلای)   |   .ری اکشن لیست   |   .ری اکشن روشن|خاموش",
     "ری اکشن", "ریاکشن")
async def c_react(ctx: Ctx):
    a = ctx.acct
    if not ctx.args:
        await ctx.reply("فرمت: روی پیام شخص ریپلای کن و بفرست: .ری اکشن 🤣")
        return
    first = ctx.args[0]
    if onoff(first) is not None:
        a.s["features"]["react"] = onoff(first)
        a.save("settings")
        await ctx.reply("ری‌اکشن خودکار %s شد" % ("روشن" if onoff(first) else "خاموش"))
        return
    if first in ("لیست", "وضعیت"):
        users = a.react_cfg["users"]
        body = "\n".join("%s : %s" % (u, e) for u, e in users.items()) or "کسی ثبت نشده"
        await ctx.reply("ری‌اکشن: %s\n%s" % ("روشن" if a.s["features"]["react"] else "خاموش", body))
        return
    if first == "حذف":
        uid, _ = await ctx.target_id(ctx.args[1:])
        if uid is None or str(uid) not in a.react_cfg["users"]:
            await ctx.reply("کاربر پیدا نشد. ریپلای کن یا شناسه بده")
            return
        del a.react_cfg["users"][str(uid)]
        a.save("react")
        await ctx.reply("ری‌اکشن برای %s حذف شد" % uid)
        return
    uid, rest = await ctx.target_id(ctx.args)
    if uid is None or not rest:
        await ctx.reply("روی پیام شخص ریپلای کن: .ری اکشن 🤣  یا  .ری اکشن شناسه 🤣")
        return
    a.react_cfg["users"][str(uid)] = rest[0]
    a.s["features"]["react"] = True
    a.save("react", "settings")
    await ctx.reply("ری‌اکشن %s برای %s فعال شد" % (rest[0], uid))


# ---- 6. quick replies

@cmd(6, ".پاسخ سریع افزودن کلید | متن   .پاسخ سریع ویرایش کلید | متن   .پاسخ سریع حذف کلید   .پاسخ سریع لیست",
     "پاسخ سریع")
async def c_quick(ctx: Ctx):
    a = ctx.acct
    if not ctx.args:
        await ctx.reply("زیردستورها: افزودن، ویرایش، حذف، لیست")
        return
    sub, rest = ctx.args[0], ctx.rest.split(None, 1)[1] if len(ctx.args) > 1 else ""
    items = a.quick["items"]
    if sub == "لیست":
        await ctx.reply("\n".join("%s : %s" % (k, v[:60]) for k, v in items.items()) or "پاسخی ثبت نشده")
        return
    if sub == "حذف":
        if rest in items:
            del items[rest]
            a.save("quick")
            await ctx.reply("پاسخ %s حذف شد" % rest)
        else:
            await ctx.reply("چنین کلیدی نیست")
        return
    if sub in ("افزودن", "ویرایش"):
        if "|" in rest:
            key, text = [x.strip() for x in rest.split("|", 1)]
        else:
            parts = rest.split(None, 1)
            key, text = (parts[0], parts[1]) if len(parts) == 2 else ("", "")
        if not key or not text:
            await ctx.reply("فرمت: .پاسخ سریع %s کلید | متن" % sub)
            return
        if sub == "ویرایش" and key not in items:
            await ctx.reply("چنین کلیدی نیست")
            return
        if sub == "افزودن" and key in items:
            await ctx.reply("این کلید وجود دارد، از ویرایش استفاده کن")
            return
        items[key] = text
        a.save("quick")
        await ctx.reply("پاسخ %s ذخیره شد" % key)
        return
    await ctx.reply("زیردستورها: افزودن، ویرایش، حذف، لیست")


@cmd(6, ".ج کلید   (ارسال پاسخ سریع)", "ج")
async def c_quick_send(ctx: Ctx):
    text = ctx.acct.quick["items"].get(ctx.rest.strip())
    if text is None:
        await ctx.reply("چنین پاسخی نیست. .پاسخ سریع لیست")
        return
    await edit_raw(ctx.acct, ctx.event, text)


# ---- 7. friends

@cmd(7, ".دوست افزودن|حذف [شناسه یا ریپلای]   .دوست لیست   .دوست حالت 1|5   .دوست متن افزودن|حذف|لیست   "
        ".دوست استثنا روشن|خاموش   .دوست روشن|خاموش", "دوست")
async def c_friend(ctx: Ctx):
    a = ctx.acct
    fr = a.friends
    if not ctx.args:
        await ctx.reply("وضعیت: %s | حالت: 1 پیام تارگت = %s پیام ریپلای | دوستان: %d | متن‌ها: %d | استثنای خودکارها: %s" % (
            "روشن" if a.s["features"]["friends"] else "خاموش", fr["mode"], len(fr["ids"]), len(fr["texts"]),
            "روشن" if fr["exempt"] else "خاموش"))
        return
    sub, args = ctx.args[0], ctx.args[1:]
    if onoff(sub) is not None:
        a.s["features"]["friends"] = onoff(sub)
        a.save("settings")
        await ctx.reply("قابلیت دوستان %s شد" % ("روشن" if onoff(sub) else "خاموش"))
    elif sub in ("افزودن", "حذف"):
        uid, _ = await ctx.target_id(args)
        if uid is None:
            await ctx.reply("ریپلای کن یا شناسه عددی بده")
            return
        if sub == "افزودن":
            fr["ids"][str(uid)] = {"added": datetime.now(TZ).isoformat(timespec="seconds")}
        else:
            fr["ids"].pop(str(uid), None)
        a.save("friends")
        await ctx.reply("%s %s شد" % (uid, "به دوستان اضافه" if sub == "افزودن" else "از دوستان حذف"))
    elif sub == "لیست":
        await ctx.reply("\n".join(fr["ids"].keys()) or "فهرست دوستان خالی است")
    elif sub == "حالت":
        if args and args[0] in ("1", "5"):
            fr["mode"] = int(args[0])
            a.save("friends")
            await ctx.reply("حالت: 1 پیام تارگت = %s پیام ریپلای" % args[0])
        else:
            await ctx.reply("حالت فعلی: %s | مقدار مجاز: 1 یا 5" % fr["mode"])
    elif sub == "استثنا":
        if args and onoff(args[0]) is not None:
            fr["exempt"] = onoff(args[0])
            a.save("friends")
        await ctx.reply("دوستان از پاسخ خودکار و دور از دسترس معاف هستند: %s" % ("بله" if fr["exempt"] else "خیر"))
    elif sub == "متن":
        if not args:
            await ctx.reply("زیردستورها: افزودن متن، حذف شماره، لیست")
            return
        op = args[0]
        if op == "افزودن":
            text = ctx.rest.split(None, 2)[2] if len(ctx.args) > 2 else ""
            if not text:
                await ctx.reply("فرمت: .دوست متن افزودن متن")
                return
            fr["texts"].append(text)
            a.save("friends")
            await ctx.reply("متن %d ذخیره شد" % len(fr["texts"]))
        elif op == "حذف" and len(args) > 1 and args[1].isdigit() and 1 <= int(args[1]) <= len(fr["texts"]):
            fr["texts"].pop(int(args[1]) - 1)
            a.save("friends")
            await ctx.reply("متن حذف شد")
        elif op == "لیست":
            await ctx.reply("\n".join("%d. %s" % (i, t[:60]) for i, t in enumerate(fr["texts"], 1)) or "متنی ثبت نشده")
        else:
            await ctx.reply("زیردستورها: افزودن متن، حذف شماره، لیست")
    else:
        await ctx.reply("زیردستور نامعتبر. .راهنما دوست")


# ---- 8. auto reply

@cmd(8, ".پاسخ خودکار روشن|خاموش   .پاسخ خودکار متن ...   .پاسخ خودکار فاصله ثانیه   "
        ".پاسخ خودکار تاخیر ثانیه   .پاسخ خودکار وضعیت", "پاسخ خودکار")
async def c_auto(ctx: Ctx):
    a = ctx.acct
    au = a.auto
    sub = ctx.args[0] if ctx.args else "وضعیت"
    if onoff(sub) is not None:
        a.s["features"]["autoreply"] = onoff(sub)
        a.save("settings")
        await ctx.reply("پاسخ خودکار %s شد" % ("روشن" if onoff(sub) else "خاموش"))
    elif sub == "متن" and len(ctx.args) > 1:
        au["reply_text"] = ctx.rest.split(None, 1)[1]
        a.save("auto")
        await ctx.reply("متن پاسخ خودکار ذخیره شد")
    elif sub in ("فاصله", "تاخیر") and len(ctx.args) > 1 and ctx.args[1].isdigit():
        au["reply_interval" if sub == "فاصله" else "reply_delay"] = int(ctx.args[1])
        a.save("auto")
        await ctx.reply("%s روی %s ثانیه تنظیم شد" % (sub, ctx.args[1]))
    else:
        await ctx.reply("وضعیت: %s\nمتن: %s\nفاصله بین پاسخ‌ها به یک نفر: %s ثانیه\nتاخیر پاسخ: %s ثانیه\nاستثناها: %d" % (
            "روشن" if a.s["features"]["autoreply"] else "خاموش", au["reply_text"],
            au["reply_interval"], au["reply_delay"], len(au["exceptions"])))


@cmd(8, ".استثنا افزودن|حذف [شناسه یا ریپلای]   .استثنا لیست", "استثنا")
async def c_exception(ctx: Ctx):
    a = ctx.acct
    sub = ctx.args[0] if ctx.args else "لیست"
    ex = a.auto["exceptions"]
    if sub == "لیست":
        await ctx.reply("\n".join(ex) or "فهرست استثنا خالی است")
        return
    if sub in ("افزودن", "حذف"):
        uid, _ = await ctx.target_id(ctx.args[1:])
        if uid is None:
            await ctx.reply("ریپلای کن یا شناسه عددی بده")
            return
        if sub == "افزودن" and str(uid) not in ex:
            ex.append(str(uid))
        if sub == "حذف" and str(uid) in ex:
            ex.remove(str(uid))
        a.save("auto")
        await ctx.reply("%s %s شد" % (uid, "به استثناها اضافه" if sub == "افزودن" else "از استثناها حذف"))
        return
    await ctx.reply("زیردستورها: افزودن، حذف، لیست")


# ---- 9. away

@cmd(9, ".دور روشن [متن]   .دور خاموش   .دور فاصله ثانیه   .دور وضعیت", "دور")
async def c_away(ctx: Ctx):
    a = ctx.acct
    sub = ctx.args[0] if ctx.args else "وضعیت"
    if sub == "روشن":
        if len(ctx.args) > 1:
            a.auto["afk_text"] = ctx.rest.split(None, 1)[1]
        a.auto["afk_since"] = time.time()
        a.last_afk.clear()
        a.s["features"]["afk"] = True
        a.save("auto", "settings")
        await ctx.reply("حالت دور از دسترس روشن شد")
    elif sub == "خاموش":
        a.s["features"]["afk"] = False
        a.save("settings")
        await ctx.reply("حالت دور از دسترس خاموش شد")
    elif sub == "فاصله" and len(ctx.args) > 1 and ctx.args[1].isdigit():
        a.auto["afk_interval"] = int(ctx.args[1])
        a.save("auto")
        await ctx.reply("فاصله پاسخ روی %s ثانیه تنظیم شد" % ctx.args[1])
    else:
        on = a.s["features"]["afk"]
        since = fmt_duration(time.time() - a.auto["afk_since"]) if on and a.auto["afk_since"] else "-"
        await ctx.reply("وضعیت: %s | مدت: %s\nمتن: %s\nفاصله: %s ثانیه" % (
            "روشن" if on else "خاموش", since, a.auto["afk_text"], a.auto["afk_interval"]))


# ---- 10. security

@cmd(10, ".امنیت", "امنیت")
async def c_security(ctx: Ctx):
    a = ctx.acct
    lines = ["فقط صاحب حساب (شناسه %s) می‌تواند دستور اجرا کند" % getattr(a.me, "id", "-"),
             "تلاش دستور توسط دیگران: %d" % a.denied_count]
    lines.extend(list(a.denied)[-5:])
    await ctx.reply("\n".join(lines))


# ---- 11. assistant

@cmd(11, ".هوش سوال   .هوش دستور متن   .هوش روشن|خاموش", "هوش")
async def c_ai(ctx: Ctx):
    a = ctx.acct
    sub = ctx.args[0] if ctx.args else ""
    if onoff(sub) is not None:
        a.s["features"]["ai"] = onoff(sub)
        a.save("settings")
        await ctx.reply("دستیار هوشمند %s شد" % ("روشن" if onoff(sub) else "خاموش"))
        return
    if sub == "دستور" and len(ctx.args) > 1:
        a.ai["system"] = ctx.rest.split(None, 1)[1]
        a.save("ai")
        await ctx.reply("دستور سیستمی دستیار ذخیره شد")
        return
    if not need(ctx, "ai"):
        await ctx.reply("دستیار هوشمند خاموش است")
        return
    q = ctx.rest
    r = await ctx.replied()
    if not q and r is not None:
        q = getattr(r, "raw_text", None) or getattr(r, "text", "") or ""
    if not q:
        await ctx.reply("سوالت را بعد از .هوش بنویس")
        return
    try:
        ans = await a.ask_ai(q)
    except Exception as e:
        await ctx.reply("خطای دستیار: %s" % e)
        return
    await ctx.reply(ans or "پاسخی دریافت نشد")


# ---- 12. translate

_LANGS = {"fa", "en", "ar", "tr", "de", "fr", "es", "ru", "it", "zh-CN", "ja", "ko"}


def persian_ratio(s: str) -> float:
    letters = [c for c in s if c.isalpha()]
    if not letters:
        return 0.0
    return sum(1 for c in letters if "\u0600" <= c <= "\u06ff") / len(letters)


@cmd(12, ".ترجمه متن   |   .ترجمه en متن   |   ریپلای + .ترجمه   |   .ترجمه زبان fa   |   .ترجمه روشن|خاموش", "ترجمه")
async def c_translate(ctx: Ctx):
    a = ctx.acct
    args = ctx.args
    if args and onoff(args[0]) is not None:
        a.s["features"]["translate"] = onoff(args[0])
        a.save("settings")
        await ctx.reply("ترجمه %s شد" % ("روشن" if onoff(args[0]) else "خاموش"))
        return
    if args and args[0] == "زبان":
        if len(args) > 1 and args[1] in _LANGS:
            a.s["translate_target"] = args[1]
            a.save("settings")
            await ctx.reply("زبان مقصد: %s" % args[1])
        else:
            await ctx.reply("زبان مقصد فعلی: %s | مجاز: %s" % (a.s["translate_target"], " ".join(sorted(_LANGS))))
        return
    if not need(ctx, "translate"):
        await ctx.reply("ترجمه خاموش است")
        return
    target = None
    text = ctx.rest
    if args and args[0] in _LANGS:
        target = args[0]
        text = ctx.rest.split(None, 1)[1] if len(args) > 1 else ""
    if not text:
        r = await ctx.replied()
        if r is not None:
            text = getattr(r, "raw_text", None) or getattr(r, "text", "") or ""
    if not text:
        await ctx.reply("متنی برای ترجمه نیست. متن بنویس یا روی پیام ریپلای کن")
        return
    if target is None:
        target = "en" if persian_ratio(text) > 0.5 else a.s["translate_target"]
    try:
        res = await a.translate(text, target)
    except Exception as e:
        await ctx.reply("خطای سرویس ترجمه: %s" % e)
        return
    await ctx.reply("ترجمه (%s):\n%s" % (target, res))


# ---- 13. spelling

@cmd(13, ".املا روشن|خاموش   .املا افزودن غلط | درست   .املا حذف غلط   .املا لیست   .املا اصلاح متن", "املا")
async def c_spell(ctx: Ctx):
    a = ctx.acct
    sub = ctx.args[0] if ctx.args else "لیست"
    fixes = a.spell["fixes"]
    if onoff(sub) is not None:
        a.s["features"]["spell"] = onoff(sub)
        a.save("settings")
        await ctx.reply("تصحیح املا %s شد" % ("روشن" if onoff(sub) else "خاموش"))
    elif sub == "افزودن" and "|" in ctx.rest:
        wrong, right = [x.strip() for x in ctx.rest.split(None, 1)[1].split("|", 1)]
        if not wrong or not right:
            await ctx.reply("فرمت: .املا افزودن غلط | درست")
            return
        fixes[wrong] = right
        a.save("spell")
        await ctx.reply("%s ← %s ذخیره شد" % (wrong, right))
    elif sub == "حذف" and len(ctx.args) > 1:
        key = ctx.rest.split(None, 1)[1].strip()
        if fixes.pop(key, None) is not None:
            a.save("spell")
            await ctx.reply("حذف شد")
        else:
            await ctx.reply("چنین موردی نیست")
    elif sub == "اصلاح":
        text = ctx.rest.split(None, 1)[1] if len(ctx.args) > 1 else ""
        r = await ctx.replied()
        if not text and r is not None:
            text = getattr(r, "raw_text", None) or getattr(r, "text", "") or ""
        await ctx.reply(a.fix_spelling(text) if text else "متنی نیست")
    else:
        await ctx.reply("وضعیت: %s\n%s" % ("روشن" if a.s["features"]["spell"] else "خاموش",
                                            "\n".join("%s ← %s" % kv for kv in fixes.items()) or "-"))


# ---- 14. message tools

async def own_messages(ctx: Ctx, limit: int = 200):
    msgs = await ctx.acct.api.messages(ctx.event.chat_id, limit=limit)
    me = ctx.acct.me.id
    return [m for m in msgs if getattr(m, "sender_id", None) == me
            and getattr(m, "id", None) != ctx.event.message.id]


@cmd(14, ".پیام ها   (اطلاعات پیام‌های خودت در همین چت)", "پیام ها", "پیامها")
async def c_msgs(ctx: Ctx):
    if not need(ctx, "tools"):
        await ctx.reply("ابزارهای پیام خاموش است")
        return
    mine = await own_messages(ctx)
    if not mine:
        await ctx.reply("پیامی از خودت در 200 پیام آخر این چت نیست")
        return
    total_chars = sum(len(getattr(m, "raw_text", None) or getattr(m, "text", "") or "") for m in mine)
    await ctx.reply("پیام‌های خودت در 200 پیام آخر: %d\nمجموع حروف: %d\nقدیمی‌ترین شناسه: %s\nجدیدترین شناسه: %s" % (
        len(mine), total_chars, min(m.id for m in mine), max(m.id for m in mine)))


@cmd(14, ".پاکسازی N   (حذف N پیام آخر خودت در همین چت، حداکثر 100)", "پاکسازی")
async def c_purge(ctx: Ctx):
    if not need(ctx, "tools"):
        await ctx.reply("ابزارهای پیام خاموش است")
        return
    if not ctx.args or not ctx.args[0].isdigit() or int(ctx.args[0]) < 1:
        await ctx.reply("فرمت: .پاکسازی 10")
        return
    n = min(int(ctx.args[0]), 100)
    mine = sorted(await own_messages(ctx), key=lambda m: m.id, reverse=True)[:n]
    if not mine:
        await ctx.reply("پیامی برای حذف پیدا نشد")
        return
    await ctx.acct.api.delete(ctx.event.chat_id, [m.id for m in mine])
    await ctx.reply("%d پیام حذف شد" % len(mine))


# ---- 15 / 16. forward system

def resolve_group(a: Account, token: str, ctx: Ctx) -> Optional[str]:
    if not token:
        return str(ctx.event.chat_id)
    if token in a.groups["items"]:
        return token
    if re.fullmatch(r"-?\d+", token):
        i = int(token)
        keys = list(a.groups["items"].keys())
        if 1 <= i <= len(keys) and token not in a.groups["items"]:
            return keys[i - 1]
        return token
    return None


def group_label(a: Account, gid: str) -> str:
    g = a.groups["items"].get(gid)
    return "%s (%s)" % (g["title"], gid) if g else gid


@cmd(16, ".گروه   (ثبت گروه فعلی)", "گروه")
async def c_group(ctx: Ctx):
    a = ctx.acct
    gid = str(ctx.event.chat_id)
    if gid in a.groups["items"]:
        await ctx.reply("این گروه قبلاً ثبت شده: %s" % group_label(a, gid))
        return
    title = await chat_title(ctx)
    a.groups["items"][gid] = {"id": gid, "title": title, "added": datetime.now(TZ).isoformat(timespec="seconds")}
    a.save("groups")
    await ctx.reply("گروه ثبت شد: %s" % group_label(a, gid))


@cmd(16, ".گروه ها", "گروه ها", "گروهها")
async def c_groups(ctx: Ctx):
    a = ctx.acct
    items = list(a.groups["items"].values())
    if not items:
        await ctx.reply("گروهی ثبت نشده. داخل گروه بفرست: .گروه")
        return
    lines = []
    for i, g in enumerate(items, 1):
        tags = []
        if g["id"] in a.fwd["sources"]:
            tags.append("منبع")
        if g["id"] in a.fwd["dests"]:
            tags.append("مقصد")
        lines.append("%d. %s | %s%s" % (i, g["title"], g["id"], (" | " + "، ".join(tags)) if tags else ""))
    await ctx.reply("\n".join(lines))


@cmd(16, ".حذف گروه شناسه", "حذف گروه")
async def c_group_del(ctx: Ctx):
    a = ctx.acct
    gid = resolve_group(a, ctx.args[0] if ctx.args else "", ctx)
    if gid is None or gid not in a.groups["items"]:
        await ctx.reply("گروه پیدا نشد. .گروه ها")
        return
    label = group_label(a, gid)
    del a.groups["items"][gid]
    for lst in ("sources", "dests"):
        if gid in a.fwd[lst]:
            a.fwd[lst].remove(gid)
    a.fwd["stats"]["sources"].pop(gid, None)
    a.fwd["stats"]["dests"].pop(gid, None)
    a.save("groups", "forward")
    await ctx.reply("حذف شد: %s" % label)


async def _pick(ctx: Ctx, kind: str, label: str):
    a = ctx.acct
    args = ctx.args
    if args and args[0] == "حذف":
        gid = resolve_group(a, args[1] if len(args) > 1 else "", ctx)
        if gid and gid in a.fwd[kind]:
            a.fwd[kind].remove(gid)
            a.save("forward")
            await ctx.reply("از %s برداشته شد: %s" % (label, group_label(a, gid)))
        else:
            await ctx.reply("در فهرست %s نیست" % label)
        return
    gid = resolve_group(a, args[0] if args else "", ctx)
    if gid is None:
        await ctx.reply("شناسه یا شماره نامعتبر است")
        return
    if gid in a.fwd[kind]:
        await ctx.reply("از قبل در %s هست: %s" % (label, group_label(a, gid)))
        return
    if gid not in a.groups["items"] and gid == str(ctx.event.chat_id):
        a.groups["items"][gid] = {"id": gid, "title": await chat_title(ctx),
                                  "added": datetime.now(TZ).isoformat(timespec="seconds")}
        a.save("groups")
    a.fwd[kind].append(gid)
    a.save("forward")
    await ctx.reply("به %s اضافه شد: %s" % (label, group_label(a, gid)))


@cmd(16, ".منبع [شناسه|شماره]   .منبع حذف شناسه", "منبع")
async def c_source(ctx: Ctx):
    await _pick(ctx, "sources", "منبع‌ها")


@cmd(16, ".مقصد [شناسه|شماره]   .مقصد حذف شناسه", "مقصد")
async def c_dest(ctx: Ctx):
    await _pick(ctx, "dests", "مقصدها")


@cmd(16, ".منبع ها", "منبع ها", "منبعها")
async def c_sources(ctx: Ctx):
    a = ctx.acct
    lines = []
    for gid in a.fwd["sources"]:
        st = a.fwd["stats"]["sources"].get(gid, {})
        lines.append("%s | پیام دیده‌شده: %d" % (group_label(a, gid), st.get("seen", 0)))
    await ctx.reply("\n".join(lines) or "منبعی انتخاب نشده")


@cmd(16, ".مقصد ها", "مقصد ها", "مقصدها")
async def c_dests(ctx: Ctx):
    a = ctx.acct
    lines = []
    for gid in a.fwd["dests"]:
        st = a.fwd["stats"]["dests"].get(gid, {})
        lines.append("%s | ارسال: %d | خطا: %d" % (group_label(a, gid), st.get("sent", 0), st.get("failed", 0)))
    await ctx.reply("\n".join(lines) or "مقصدی انتخاب نشده")


@cmd(15, ".فوروارد روشن|خاموش|وضعیت|پاکسازی|توقف   .فوروارد دسته N   .فوروارد تاخیر ثانیه   .فوروارد فاصله ثانیه",
     "فوروارد")
async def c_forward(ctx: Ctx):
    a = ctx.acct
    f = a.fwd
    sub = ctx.args[0] if ctx.args else "وضعیت"
    if sub == "روشن":
        if not f["sources"] or not f["dests"]:
            await ctx.reply("اول منبع و مقصد انتخاب کن (.منبع و .مقصد)")
            return
        a.s["features"]["forward"] = True
        a.save("settings")
        await ctx.reply("فوروارد روشن شد")
    elif sub == "خاموش":
        a.s["features"]["forward"] = False
        a.save("settings")
        await ctx.reply("فوروارد خاموش شد")
    elif sub == "توقف":
        a.s["features"]["forward"] = False
        a.save("settings")
        dropped = a.clear_queue()
        await ctx.reply("فوروارد فوراً متوقف شد، %d پیام در صف حذف شد" % dropped)
    elif sub == "پاکسازی":
        f["sources"].clear()
        f["dests"].clear()
        f["stats"] = {"sources": {}, "dests": {}}
        a.clear_queue()
        a.save("forward")
        await ctx.reply("منبع‌ها، مقصدها و آمار پاک شد (گروه‌های ثبت‌شده می‌مانند)")
    elif sub == "دسته" and len(ctx.args) > 1 and ctx.args[1].isdigit() and 1 <= int(ctx.args[1]) <= 20:
        f["batch_size"] = int(ctx.args[1])
        a.save("forward")
        await ctx.reply("اندازه هر دسته: %s گروه" % ctx.args[1])
    elif sub in ("تاخیر", "فاصله") and len(ctx.args) > 1 and re.fullmatch(r"\d+(\.\d+)?", ctx.args[1]):
        f["batch_delay" if sub == "تاخیر" else "send_delay"] = float(ctx.args[1])
        a.save("forward")
        await ctx.reply("%s روی %s ثانیه تنظیم شد" % ("تاخیر بین دسته‌ها" if sub == "تاخیر" else "فاصله بین ارسال‌ها", ctx.args[1]))
    else:
        size = max(1, min(20, int(f["batch_size"])))
        batches = (len(f["dests"]) + size - 1) // size
        await ctx.reply("\n".join([
            "وضعیت: %s | صف: %d | ازدست‌رفته: %d" % ("روشن" if a.s["features"]["forward"] else "خاموش",
                                                     a.fwd_queue.qsize(), a.fwd_dropped),
            "منبع‌ها: %d | مقصدها: %d | دسته‌ها: %d (هر دسته %d گروه)" % (len(f["sources"]), len(f["dests"]), batches, size),
            "تاخیر بین دسته‌ها: %s ثانیه | فاصله بین ارسال‌ها: %s ثانیه" % (f["batch_delay"], f["send_delay"]),
        ]))


# ---- 17 / 18. status, help, panel

@cmd(17, ".وضعیت", "وضعیت")
async def c_status(ctx: Ctx):
    await ctx.reply(ctx.acct.status_text())


def help_for_section(n: int) -> str:
    lines = []
    for e in COMMANDS:
        if e["section"] == n:
            lines.extend("  " + u.strip() for u in e["usage"].split("   ") if u.strip())
    return "\n".join(dict.fromkeys(lines))


@cmd(18, ".راهنما   |   .راهنما N   |   .راهنما نام‌دستور", "راهنما")
async def c_help(ctx: Ctx):
    if ctx.args and ctx.args[0].isdigit() and 1 <= int(ctx.args[0]) <= len(SECTIONS):
        n = int(ctx.args[0])
        await ctx.reply("%d. %s\n%s" % (n, SECTIONS[n - 1], help_for_section(n)))
        return
    if ctx.rest:
        entry, _ = find_command("." + ctx.rest)
        if entry:
            await ctx.reply(entry["usage"].replace("   ", "\n"))
            return
        await ctx.reply("دستوری با این نام نیست")
        return
    blocks = []
    for i, name in enumerate(SECTIONS, 1):
        h = help_for_section(i)
        if h:
            blocks.append("%d. %s\n%s" % (i, name, h))
    await ctx.reply("SELF ZENIS | HELP\n\n" + "\n\n".join(blocks))


@cmd(18, ".پنل   |   .پنل N", "پنل")
async def c_panel(ctx: Ctx):
    if ctx.args and ctx.args[0].isdigit() and 1 <= int(ctx.args[0]) <= len(SECTIONS):
        n = int(ctx.args[0])
        await ctx.reply("%d. %s\n%s" % (n, SECTIONS[n - 1], help_for_section(n)))
        return
    lines = ["SELF ZENIS | CONTROL PANEL", ""]
    lines.extend("%d. %s" % (i, name) for i, name in enumerate(SECTIONS, 1))
    lines.append("")
    lines.append("برای جزئیات هر بخش: .پنل شماره   (مثال: .پنل 15)")
    lines.append("فهرست کامل دستورات: .راهنما")
    await ctx.reply("\n".join(lines))


# ---------------------------------------------------------------- manager

class Manager:
    def __init__(self):
        os.makedirs(DATA_DIR, exist_ok=True)
        self.http: Optional[aiohttp.ClientSession] = None
        self.accounts: Dict[int, Account] = {}
        self.index_path = os.path.join(DATA_DIR, "accounts.json")
        key_path = os.path.join(DATA_DIR, "secret.key")
        try:
            with open(key_path, "rb") as f:
                self.secret = f.read()
        except FileNotFoundError:
            self.secret = b""
        if len(self.secret) != 32:
            self.secret = secrets.token_bytes(32)
            tmp_key = key_path + ".tmp"
            with open(tmp_key, "wb") as f:
                f.write(self.secret)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_key, key_path)
        self.password = PANEL_PASSWORD
        if not self.password:
            raise RuntimeError("PANEL_PASSWORD is not configured. Set it in Railway Variables.")
        ids = [1]
        if os.path.exists(self.index_path):
            try:
                with open(self.index_path, "r", encoding="utf-8") as f:
                    raw_ids = json.load(f).get("ids", [1])
                ids = sorted({int(i) for i in raw_ids if str(i).isdigit() and 1 <= int(i) <= MAX_ACCOUNTS})
                ids = ids or [1]
            except Exception:
                ids = [1]
        for i in ids[:MAX_ACCOUNTS]:
            self.accounts[i] = Account(self, i)
        self.save_index()

    def save_index(self):
        tmp = self.index_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"ids": sorted(self.accounts)}, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.index_path)

    def add_account(self) -> Optional[Account]:
        for i in range(1, MAX_ACCOUNTS + 1):
            if i not in self.accounts:
                self.accounts[i] = Account(self, i)
                self.save_index()
                return self.accounts[i]
        return None

    async def remove_account(self, idx: int):
        a = self.accounts.pop(idx, None)
        if a is None:
            return
        await a.disconnect(forget=True)
        self.save_index()
        shutil.rmtree(a.folder, ignore_errors=True)
        if not self.accounts:
            self.accounts[1] = Account(self, 1)
            self.save_index()

    def token(self) -> str:
        return hmac.new(self.secret, b"selfzenis-panel", hashlib.sha256).hexdigest()

    async def autostart(self):
        for a in list(self.accounts.values()):
            if a.meta.get("logged_in") and a.meta.get("phone"):
                a.begin_connect(interactive=False)

    async def shutdown(self):
        for a in list(self.accounts.values()):
            await a.disconnect()


# ---------------------------------------------------------------- web panel

def iso(d) -> str:
    try:
        if d.tzinfo is None:
            d = d.replace(tzinfo=TZ)
        return d.astimezone(TZ).isoformat(timespec="seconds")
    except Exception:
        return ""


def d_dialog(d) -> Dict[str, Any]:
    ent = getattr(d, "entity", None)
    kind = "private"
    if getattr(d, "is_channel", False) and not getattr(d, "is_group", False):
        kind = "channel"
    elif getattr(d, "is_group", False):
        kind = "group"
    if getattr(ent, "bot", False):
        kind = "bot"
    msg = getattr(d, "message", None)
    last = (getattr(msg, "message", None) or getattr(msg, "text", "") or "") if msg else ""
    return {
        "id": getattr(d, "id", None),
        "title": str(getattr(d, "name", None) or getattr(d, "title", None) or getattr(d, "id", "")),
        "kind": kind,
        "unread": int(getattr(d, "unread_count", 0) or 0),
        "last": str(last)[:80],
        "date": iso(getattr(msg, "date", None)) if msg else "",
    }


def d_msg(m) -> Dict[str, Any]:
    media = ""
    if getattr(m, "photo", None):
        media = "photo"
    elif getattr(m, "media", None):
        media = "file"
    return {
        "id": getattr(m, "id", None),
        "text": str(getattr(m, "message", None) or getattr(m, "text", "") or ""),
        "out": bool(getattr(m, "out", False)),
        "date": iso(getattr(m, "date", None)),
        "sender": getattr(m, "sender_id", None),
        "media": media,
    }


def sniff_mime(b: bytes) -> str:
    if b[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if b[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if b[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "image/webp"
    return "application/octet-stream"


def jerr(msg: str, status: int = 400):
    return web.json_response({"error": msg}, status=status)


class Web:
    def __init__(self, mgr: Manager):
        self.mgr = mgr
        self.attempts: Dict[str, deque] = {}

    # ---- auth
    def authed(self, request) -> bool:
        tok = request.cookies.get("zenis_auth", "")
        return bool(tok) and hmac.compare_digest(tok, self.mgr.token())

    def guard(self, fn):
        async def wrapper(request):
            if not self.authed(request):
                return jerr("unauthorized", 401)
            try:
                return await fn(request)
            except Unsupported as e:
                return jerr("splusthon does not support: %s" % e, 501)
            except web.HTTPException:
                raise
            except Exception as e:
                log.warning("web error: %s: %s", type(e).__name__, e)
                return jerr("%s: %s" % (type(e).__name__, e), 500)
        return wrapper

    def account(self, request) -> Account:
        try:
            a = self.mgr.accounts.get(int(request.match_info["idx"]))
        except ValueError:
            a = None
        if a is None:
            raise web.HTTPNotFound(text=json.dumps({"error": "account not found"}), content_type="application/json")
        return a

    def online(self, request) -> Account:
        a = self.account(request)
        if a.status != "online" or a.api is None:
            raise web.HTTPConflict(text=json.dumps({"error": "account is not connected"}), content_type="application/json")
        return a

    # ---- handlers
    async def index(self, request):
        return web.Response(text=PAGE, content_type="text/html", headers={
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "same-origin", "X-Frame-Options": "DENY"})

    async def login(self, request):
        ip = request.remote or "-"
        dq = self.attempts.setdefault(ip, deque(maxlen=10))
        now = time.time()
        while dq and now - dq[0] > 60:
            dq.popleft()
        if len(dq) >= 5:
            return jerr("too many attempts, wait a minute", 429)
        dq.append(now)
        try:
            body = await request.json()
        except (json.JSONDecodeError, web.HTTPBadRequest, TypeError):
            return jerr("invalid JSON body")
        if not isinstance(body, dict):
            return jerr("JSON body must be an object")
        if not hmac.compare_digest(str(body.get("password", "")).encode(), self.mgr.password.encode()):
            return jerr("wrong password", 403)
        resp = web.json_response({"ok": True})
        resp.set_cookie("zenis_auth", self.mgr.token(), httponly=True, samesite="Strict",
                        secure=request.secure, max_age=86400 * 30, path="/")
        return resp

    async def logout(self, request):
        resp = web.json_response({"ok": True})
        resp.del_cookie("zenis_auth")
        return resp

    def acct_json(self, a: Account) -> Dict[str, Any]:
        me = a.me
        return {
            "idx": a.idx, "status": a.status, "error": a.error,
            "name": getattr(me, "first_name", "") if me else "",
            "phone": a.meta.get("phone", ""),
            "enabled": a.s["enabled"],
            "caps": a.api.caps() if a.api else {},
        }

    async def accounts(self, request):
        return web.json_response({"accounts": [self.acct_json(a) for _, a in sorted(self.mgr.accounts.items())],
                                  "max": MAX_ACCOUNTS})

    async def add_account(self, request):
        a = self.mgr.add_account()
        if a is None:
            return jerr("maximum %d accounts" % MAX_ACCOUNTS, 409)
        return web.json_response(self.acct_json(a))

    async def remove_account(self, request):
        a = self.account(request)
        await self.mgr.remove_account(a.idx)
        return web.json_response({"ok": True})

    async def acct_login(self, request):
        a = self.account(request)
        try:
            body = await request.json()
        except (json.JSONDecodeError, web.HTTPBadRequest, TypeError):
            return jerr("invalid JSON body")
        if not isinstance(body, dict):
            return jerr("JSON body must be an object")
        phone = re.sub(r"[^\d+]", "", str(body.get("phone", "")))
        if not re.fullmatch(r"\+?\d{8,15}", phone):
            return jerr("invalid phone number")
        if not a.begin_connect(phone=phone, password=(body.get("password") or None), interactive=True):
            return jerr("account is already connecting or online", 409)
        return web.json_response(self.acct_json(a))

    async def acct_code(self, request):
        a = self.account(request)
        try:
            body = await request.json()
        except (json.JSONDecodeError, web.HTTPBadRequest, TypeError):
            return jerr("invalid JSON body")
        if not isinstance(body, dict):
            return jerr("JSON body must be an object")
        code = re.sub(r"\s", "", str(body.get("code", "")))
        if not code:
            return jerr("code is empty")
        if not a.submit_code(code):
            return jerr("the account is not waiting for a code", 409)
        return web.json_response({"ok": True})

    async def acct_logout(self, request):
        a = self.account(request)
        await a.disconnect(forget=True)
        return web.json_response(self.acct_json(a))

    async def dialogs(self, request):
        a = self.online(request)
        items = await a.api.dialogs(limit=80)
        return web.json_response({"dialogs": [d_dialog(d) for d in items]})

    async def messages(self, request):
        a = self.online(request)
        try:
            chat = int(request.query["chat"])
        except (KeyError, ValueError):
            return jerr("invalid chat id")
        q = request.query.get("q", "").strip()[:200]
        msgs = await a.api.messages(chat, limit=60, search=q or None)
        out = [d_msg(m) for m in msgs]
        if q:
            out = [m for m in out if q.lower() in m["text"].lower()]
        out.sort(key=lambda m: m["id"] or 0)
        return web.json_response({"messages": out})

    async def send(self, request):
        a = self.online(request)
        try:
            body = await request.json()
        except (json.JSONDecodeError, web.HTTPBadRequest, TypeError):
            return jerr("invalid JSON body")
        if not isinstance(body, dict):
            return jerr("JSON body must be an object")
        text = str(body.get("text", "")).strip()
        if not text:
            return jerr("empty message")
        if len(text) > MSG_LIMIT:
            return jerr("message is too long (maximum %d characters)" % MSG_LIMIT)
        try:
            chat = int(body["chat"])
        except (KeyError, TypeError, ValueError):
            return jerr("invalid chat id")
        await a.api.send(chat, text)
        return web.json_response({"ok": True})

    async def media(self, request):
        a = self.online(request)
        try:
            chat = int(request.query["chat"])
            mid = int(request.query["id"])
        except (KeyError, ValueError):
            return jerr("invalid chat or message id")
        msg = await a.api.message(chat, mid)
        if isinstance(msg, list):
            msg = msg[0] if msg else None
        if msg is None:
            return jerr("message not found", 404)
        data = await a.api.download(msg)
        if not data:
            return jerr("no media", 404)
        return web.Response(body=data, content_type=sniff_mime(data[:16]),
                            headers={"Cache-Control": "private, max-age=3600"})

    def build(self) -> web.Application:
        app = web.Application(client_max_size=1024 * 1024)
        g = self.guard
        app.router.add_get("/", self.index)
        app.router.add_get("/health", lambda request: web.json_response({"status": "ok", "service": BRAND}))
        app.router.add_post("/api/login", self.login)
        app.router.add_post("/api/logout", self.logout)
        app.router.add_get("/api/accounts", g(self.accounts))
        app.router.add_post("/api/accounts", g(self.add_account))
        app.router.add_delete("/api/accounts/{idx}", g(self.remove_account))
        app.router.add_post("/api/accounts/{idx}/login", g(self.acct_login))
        app.router.add_post("/api/accounts/{idx}/code", g(self.acct_code))
        app.router.add_post("/api/accounts/{idx}/logout", g(self.acct_logout))
        app.router.add_get("/api/accounts/{idx}/dialogs", g(self.dialogs))
        app.router.add_get("/api/accounts/{idx}/messages", g(self.messages))
        app.router.add_post("/api/accounts/{idx}/send", g(self.send))
        app.router.add_get("/api/accounts/{idx}/media", g(self.media))
        return app


PAGE = r"""<!DOCTYPE html>
<html lang="fa" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>SELF ZENIS</title>
<style>
:root{--ink:#17212b;--mut:#66727d;--paper:#f4f6f7;--card:#fff;--line:#d7dee3;--acc:#0f7c8a;--accd:#0a5964;--out:#cfeaee;--bad:#b3261e;--ok:#2e8b57}
*{box-sizing:border-box}
html,body{height:100%;margin:0}
body{font-family:"Vazirmatn",Tahoma,"Segoe UI",system-ui,sans-serif;background:var(--paper);color:var(--ink);font-size:15px}
button,input,textarea{font:inherit;color:inherit}
button{cursor:pointer;border:1px solid var(--line);background:var(--card);border-radius:8px;padding:8px 14px}
button.pri{background:var(--acc);border-color:var(--acc);color:#fff}
button.pri:hover{background:var(--accd)}
button.dng{color:var(--bad)}
button:focus-visible,input:focus-visible,textarea:focus-visible{outline:2px solid var(--acc);outline-offset:1px}
input,textarea{border:1px solid var(--line);border-radius:8px;padding:9px 12px;background:#fff;width:100%}
.hide{display:none!important}
#app{display:flex;flex-direction:column;height:100%}
header{display:flex;align-items:center;gap:10px;padding:8px 12px;background:var(--ink);color:#fff}
header .brand{font-weight:700;letter-spacing:.5px;white-space:nowrap}
#tabs{display:flex;gap:6px;overflow-x:auto;flex:1;scrollbar-width:thin}
.tab{display:flex;align-items:center;gap:6px;white-space:nowrap;background:#25323f;border:1px solid #33424f;color:#fff;padding:6px 12px;border-radius:999px}
.tab.on{background:#fff;color:var(--ink)}
.dot{width:8px;height:8px;border-radius:50%;background:#8a949c}
.dot.online{background:var(--ok)}.dot.error{background:var(--bad)}.dot.connecting,.dot.wait_code{background:#d9a21b}
header .sp{background:none;border:1px solid #3b4a58;color:#fff;padding:6px 10px}
main{flex:1;min-height:0;display:flex}
.center{margin:auto;width:min(380px,92vw);background:var(--card);border:1px solid var(--line);border-radius:14px;padding:22px;display:flex;flex-direction:column;gap:12px}
.center h2{margin:0 0 4px;font-size:18px}
.center p{margin:0;color:var(--mut);line-height:1.7}
.err{color:var(--bad);min-height:1.2em;font-size:13px}
.row{display:flex;gap:8px}
#list{width:320px;border-inline-start:1px solid var(--line);display:flex;flex-direction:column;background:var(--card);min-height:0}
#chips{display:flex;gap:6px;padding:8px;overflow-x:auto;border-bottom:1px solid var(--line)}
.chip{padding:4px 12px;border-radius:999px;font-size:13px;white-space:nowrap}
.chip.on{background:var(--acc);border-color:var(--acc);color:#fff}
#dlist{overflow-y:auto;flex:1}
.dlg{display:block;width:100%;text-align:start;border:0;border-bottom:1px solid #eef1f3;border-radius:0;padding:10px 12px;background:none}
.dlg:hover,.dlg.on{background:#eaf4f5}
.dlg b{display:flex;justify-content:space-between;gap:8px}
.dlg small{color:var(--mut);display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;margin-top:2px}
.badge{background:var(--acc);color:#fff;border-radius:999px;font-size:12px;padding:0 7px}
#conv{flex:1;min-width:0;display:flex;flex-direction:column}
#ctop{display:flex;align-items:center;gap:8px;padding:8px 12px;background:var(--card);border-bottom:1px solid var(--line)}
#ctop strong{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#msgs{flex:1;overflow-y:auto;padding:14px;display:flex;flex-direction:column;gap:6px}
.m{max-width:min(520px,82%);padding:7px 11px;border-radius:12px;background:#fff;border:1px solid var(--line);white-space:pre-wrap;overflow-wrap:anywhere;align-self:flex-start}
.m.out{background:var(--out);border-color:#b7dce1;align-self:flex-end}
.m time{display:block;font-size:11px;color:var(--mut);margin-top:3px}
.m img{max-width:100%;border-radius:8px;display:block;margin-bottom:4px}
#compose{display:flex;gap:8px;padding:10px;background:var(--card);border-top:1px solid var(--line)}
#compose textarea{resize:none;height:42px}
.empty{margin:auto;color:var(--mut)}
.note{font-size:12px;color:var(--mut)}
@media(max-width:760px){
 #list{width:100%;border:0}
 main.chatopen #list{display:none}
 main:not(.chatopen) #conv{display:none}
 #backbtn{display:inline-block!important}
}
@media(prefers-color-scheme:dark){
 :root{--ink:#e8edf0;--mut:#98a5ae;--paper:#11171c;--card:#1a2229;--line:#2b3741;--out:#17454d}
 input,textarea{background:#11171c}
 header{background:#0b1014}
 .dlg{border-bottom-color:#222d36}.dlg:hover,.dlg.on{background:#203038}
 .m{background:#1a2229}.m.out{border-color:#1f5a64}
 .tab.on{background:#e8edf0;color:#11171c}
}
</style>
</head>
<body>
<div id="app">
<header id="hdr" class="hide">
 <span class="brand">SELF ZENIS</span>
 <div id="tabs"></div>
 <button class="sp" id="addacc">حساب جدید</button>
 <button class="sp" id="logout">خروج</button>
</header>
<main id="main">
 <section class="center" id="loginbox">
  <h2>ورود به پنل</h2>
  <p>رمز پنل را وارد کن.</p>
  <input id="pw" type="password" placeholder="رمز" autocomplete="current-password">
  <div class="err" id="pwerr"></div>
  <button class="pri" id="pwgo">ورود</button>
 </section>
</main>
</div>
<script>
const $=s=>document.querySelector(s);
const S={accounts:[],cur:null,dialogs:[],filter:'all',chat:null,q:'',adding:false,t1:null,t2:null,t3:null};
const KINDS=[['all','همه'],['private','خصوصی'],['group','گروه'],['channel','کانال'],['bot','ربات']];
const STATUS={idle:'قطع',connecting:'در حال اتصال',wait_code:'منتظر کد',online:'متصل',error:'خطا'};

async function api(path,opts){
  opts=opts||{};
  const r=await fetch(path,Object.assign({credentials:'same-origin',headers:{'Content-Type':'application/json'}},opts));
  let j={};try{j=await r.json()}catch(e){}
  if(r.status===401){showLogin();throw new Error('auth')}
  if(!r.ok)throw new Error(j.error||('HTTP '+r.status));
  return j;
}
function el(tag,attrs,kids){
  const e=document.createElement(tag);
  for(const k in (attrs||{})){
    if(k==='class')e.className=attrs[k];
    else if(k==='text')e.textContent=attrs[k];
    else if(k.startsWith('on'))e.addEventListener(k.slice(2),attrs[k]);
    else e.setAttribute(k,attrs[k]);
  }
  (kids||[]).forEach(c=>e.append(c));
  return e;
}
function stopTimers(){clearInterval(S.t2);clearInterval(S.t3)}
function showLogin(){
  stopTimers();clearInterval(S.t1);
  $('#hdr').classList.add('hide');
  const m=$('#main');m.className='';m.replaceChildren($('#loginbox')||buildLogin());
  $('#loginbox').classList.remove('hide');
}
function buildLogin(){
  const b=el('section',{class:'center',id:'loginbox'},[
    el('h2',{text:'ورود به پنل'}),el('p',{text:'رمز پنل را وارد کن.'}),
    el('input',{id:'pw',type:'password',placeholder:'رمز'}),el('div',{class:'err',id:'pwerr'}),
    el('button',{class:'pri',id:'pwgo',text:'ورود'})]);
  return b;
}
async function doLogin(){
  $('#pwerr').textContent='';
  try{
    await api('/api/login',{method:'POST',body:JSON.stringify({password:$('#pw').value})});
    $('#pw').value='';await boot();
  }catch(e){$('#pwerr').textContent=e.message==='wrong password'?'رمز اشتباه است':e.message}
}
document.addEventListener('click',e=>{
  if(e.target.id==='pwgo')doLogin();
});
document.addEventListener('keydown',e=>{if(e.key==='Enter'&&e.target.id==='pw')doLogin()});

async function loadAccounts(){
  const j=await api('/api/accounts');
  S.accounts=j.accounts;S.max=j.max;
  if(!S.accounts.find(a=>a.idx===S.cur))S.cur=S.accounts.length?S.accounts[0].idx:null;
  renderTabs();
}
function curAcc(){return S.accounts.find(a=>a.idx===S.cur)}
function renderTabs(){
  const t=$('#tabs');t.replaceChildren();
  S.accounts.forEach(a=>{
    t.append(el('button',{class:'tab'+(a.idx===S.cur&&!S.adding?' on':''),onclick:()=>selectAcc(a.idx)},[
      el('span',{class:'dot '+a.status}),el('span',{text:a.name||('حساب '+a.idx)})]));
  });
  $('#addacc').disabled=S.accounts.length>=S.max;
}
function selectAcc(idx){S.cur=idx;S.adding=false;S.chat=null;S.dialogs=[];renderTabs();render()}

async function boot(){
  try{await loadAccounts()}catch(e){return}
  $('#hdr').classList.remove('hide');
  render();
  clearInterval(S.t1);
  S.t1=setInterval(async()=>{try{await loadAccounts();const a=curAcc();if(a&&S.watch!==a.status){S.watch=a.status;if(!S.adding)render()}}catch(e){}},3000);
}
function render(){
  stopTimers();
  const a=curAcc();S.watch=a&&a.status;
  if(!a){return}
  if(a.status==='online'&&!S.adding)return renderMessenger(a);
  renderAccountForm(a);
}
function renderAccountForm(a){
  const m=$('#main');m.className='';
  const err=el('div',{class:'err',text:a.error||''});
  const box=el('section',{class:'center'},[]);
  const title=el('h2',{text:'اتصال حساب سروش پلاس'});
  box.append(title);
  if(a.status==='wait_code'){
    const code=el('input',{placeholder:'کد تایید',inputmode:'numeric',autocomplete:'one-time-code'});
    box.append(el('p',{text:'کد تایید برای '+(a.phone||'شماره شما')+' ارسال شد.'}),code,err,
      el('button',{class:'pri',text:'تایید کد',onclick:async()=>{
        try{await api('/api/accounts/'+a.idx+'/code',{method:'POST',body:JSON.stringify({code:code.value})});err.textContent=''}
        catch(e){err.textContent=e.message}}}));
  }else if(a.status==='connecting'){
    box.append(el('p',{text:'در حال اتصال... اگر بیشتر از یک دقیقه طول کشید لغو کن و خطا را ببین.'}),err,
      el('button',{class:'dng',text:'لغو',onclick:async()=>{await api('/api/accounts/'+a.idx+'/logout',{method:'POST'});await loadAccounts();render()}}));
  }else{
    const phone=el('input',{placeholder:'09123456789',inputmode:'tel',value:a.phone||''});
    const pass=el('input',{placeholder:'رمز دومرحله‌ای (اگر دارد)',type:'password'});
    box.append(el('p',{text:'شماره حساب را وارد کن؛ کد تایید به همان شماره می‌آید.'}),phone,pass,err,
      el('button',{class:'pri',text:'ارسال کد',onclick:async()=>{
        try{await api('/api/accounts/'+a.idx+'/login',{method:'POST',body:JSON.stringify({phone:phone.value,password:pass.value})});err.textContent='';S.adding=false;await loadAccounts();render()}
        catch(e){err.textContent=e.message}}}));
  }
  const row=el('div',{class:'row'},[]);
  if(S.accounts.length>1||S.adding){
    row.append(el('button',{text:'بازگشت',onclick:()=>{
      S.adding=false;const other=S.accounts.find(x=>x.status==='online')||S.accounts[0];S.cur=other.idx;renderTabs();render()}}));
  }
  if(a.status==='online'){row.append(el('button',{class:'dng',text:'قطع این حساب',onclick:async()=>{await api('/api/accounts/'+a.idx+'/logout',{method:'POST'});await loadAccounts();render()}}));}
  if(S.accounts.length>1){row.append(el('button',{class:'dng',text:'حذف حساب',onclick:async()=>{
    if(!confirm('این حساب و اطلاعاتش حذف شود؟'))return;
    await api('/api/accounts/'+a.idx,{method:'DELETE'});S.cur=null;await loadAccounts();render()}}));}
  if(row.children.length)box.append(row);
  m.replaceChildren(box);
}
document.addEventListener('click',async e=>{
  if(e.target.id==='addacc'){
    try{const a=await api('/api/accounts',{method:'POST'});S.adding=true;S.cur=a.idx;await loadAccounts();S.cur=a.idx;renderTabs();render()}catch(x){alert(x.message)}
  }
  if(e.target.id==='logout'){await api('/api/logout',{method:'POST'});showLogin()}
});

function renderMessenger(a){
  const m=$('#main');m.className=S.chat?'chatopen':'';
  const chips=el('div',{id:'chips'},KINDS.map(k=>el('button',{class:'chip'+(S.filter===k[0]?' on':''),text:k[1],onclick:()=>{S.filter=k[0];paintDialogs();document.querySelectorAll('.chip').forEach(c=>c.classList.toggle('on',c.textContent===k[1]))}})));
  const list=el('aside',{id:'list'},[chips,el('div',{id:'dlist'})]);
  const conv=el('section',{id:'conv'},[]);
  m.replaceChildren(list,conv);
  paintConv();loadDialogs();
  S.t2=setInterval(loadDialogs,10000);
}
async function loadDialogs(){
  const a=curAcc();if(!a)return;
  try{const j=await api('/api/accounts/'+a.idx+'/dialogs');S.dialogs=j.dialogs;paintDialogs()}
  catch(e){const d=$('#dlist');if(d)d.replaceChildren(el('div',{class:'empty',text:e.message}))}
}
function paintDialogs(){
  const d=$('#dlist');if(!d)return;
  const items=S.dialogs.filter(x=>S.filter==='all'||x.kind===S.filter);
  if(!items.length){d.replaceChildren(el('div',{class:'empty',text:'چتی نیست'}));return}
  d.replaceChildren(...items.map(x=>el('button',{class:'dlg'+(S.chat&&S.chat.id===x.id?' on':''),onclick:()=>openChat(x)},[
    el('b',{},[el('span',{text:x.title}),x.unread?el('span',{class:'badge',text:x.unread}):el('span')]),
    el('small',{text:x.last||' '})])));
}
function openChat(x){S.chat=x;S.q='';$('#main').className='chatopen';paintDialogs();paintConv();loadMsgs(true);clearInterval(S.t3);S.t3=setInterval(()=>loadMsgs(false),3000)}
function paintConv(){
  const c=$('#conv');if(!c)return;
  if(!S.chat){c.replaceChildren(el('div',{class:'empty',text:'یک چت را انتخاب کن'}));return}
  const q=el('input',{placeholder:'جستجو در پیام‌ها',style:'max-width:200px',value:S.q,onkeydown:e=>{if(e.key==='Enter'){S.q=e.target.value.trim();loadMsgs(true)}}});
  const top=el('div',{id:'ctop'},[el('button',{id:'backbtn',class:'hide',text:'بازگشت',onclick:()=>{S.chat=null;clearInterval(S.t3);$('#main').className='';paintConv()}}),el('strong',{text:S.chat.title}),q]);
  const box=el('div',{id:'msgs'});
  const ta=el('textarea',{placeholder:'پیام...',onkeydown:e=>{if(e.key==='Enter'&&!e.shiftKey){e.preventDefault();send()}}});
  const comp=el('div',{id:'compose'},[ta,el('button',{class:'pri',text:'ارسال',onclick:send})]);
  c.replaceChildren(top,box,comp);
  async function send(){
    const t=ta.value.trim();if(!t)return;ta.value='';
    try{await api('/api/accounts/'+S.cur+'/send',{method:'POST',body:JSON.stringify({chat:S.chat.id,text:t})});loadMsgs(true)}
    catch(e){alert(e.message)}
  }
}
async function loadMsgs(scroll){
  const a=curAcc();if(!a||!S.chat)return;
  const chat=S.chat.id;
  try{
    const j=await api('/api/accounts/'+a.idx+'/messages?chat='+encodeURIComponent(chat)+'&q='+encodeURIComponent(S.q));
    if(!S.chat||S.chat.id!==chat)return;
    const box=$('#msgs');if(!box)return;
    const atEnd=box.scrollHeight-box.scrollTop-box.clientHeight<80;
    box.replaceChildren(...j.messages.map(m=>{
      const kids=[];
      if(m.media==='photo'){
        const img=el('img',{src:'/api/accounts/'+a.idx+'/media?chat='+chat+'&id='+m.id,loading:'lazy',alt:''});
        img.onerror=()=>{img.replaceWith(el('a',{href:'/api/accounts/'+a.idx+'/media?chat='+chat+'&id='+m.id,target:'_blank',text:'مشاهده فایل'}))};
        kids.push(img);
      }else if(m.media==='file'){
        kids.push(el('a',{href:'/api/accounts/'+a.idx+'/media?chat='+chat+'&id='+m.id,target:'_blank',text:'دانلود فایل'}));
      }
      if(m.text)kids.push(el('div',{text:m.text}));
      kids.push(el('time',{text:m.date?m.date.slice(11,16):''}));
      return el('div',{class:'m'+(m.out?' out':'')},kids);
    }));
    if(!j.messages.length)box.replaceChildren(el('div',{class:'empty',text:S.q?'نتیجه‌ای نیست':'پیامی نیست'}));
    if(scroll||atEnd)box.scrollTop=box.scrollHeight;
  }catch(e){const box=$('#msgs');if(box&&scroll)box.replaceChildren(el('div',{class:'empty',text:e.message}))}
}
boot();
</script>
</body>
</html>
"""


# ---------------------------------------------------------------- entry

async def main():
    mgr = Manager()
    runner = None
    try:
        mgr.http = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=30),
            headers={"User-Agent": "SELF-ZENIS/1.0"})
        web_app = Web(mgr).build()
        runner = web.AppRunner(web_app, access_log=log)
        await runner.setup()
        try:
            port = int(os.environ.get("PORT", "3000"))
        except ValueError as e:
            raise RuntimeError("PORT must be an integer") from e
        if not 1 <= port <= 65535:
            raise RuntimeError("PORT must be between 1 and 65535")
        site = web.TCPSite(runner, "0.0.0.0", port)
        await site.start()
        log.info("%s panel is running on port %d", BRAND, port)

        # Start saved sessions independently of HTTP requests. The web server and
        # account workers share this one process and this one asyncio event loop.
        await mgr.autostart()

        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop.set)
            except (NotImplementedError, RuntimeError, ValueError):
                pass
        await stop.wait()
    finally:
        await mgr.shutdown()
        if mgr.http is not None and not mgr.http.closed:
            await mgr.http.close()
        if runner is not None:
            await runner.cleanup()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass