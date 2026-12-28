#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
☠️ BUCKSHOT ROULETTE — Telegram Mini App (сервер)

Всё в одном файле и без установки библиотек (только стандартный Python 3.8+):
  • раздаёт саму игру (index.html) и API для неё;
  • хранит столы (комнаты) и ходы ботов-соперников;
  • проверяет подпись Telegram (initData);
  • слушает Telegram-бота (приглашения, команды);
  • сам поднимает бесплатную https-ссылку через Cloudflare Tunnel.
"""
from __future__ import annotations

import hashlib
import hmac
import html
import json
import os
import platform
import random
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import engine as E

HERE = Path(__file__).resolve().parent
LOCK = threading.RLock()
COND = threading.Condition(LOCK)
ROOMS: dict[str, "Room"] = {}

TOKEN = ""
DEV_MODE = False
BOT_USERNAME = ""
PUBLIC_URL = ""
PORT = 8080
BOT_PACE = 2.6          # пауза перед ходом бота-соперника, сек
ROOM_TTL = 3 * 3600     # стол без действий закрывается через 3 часа
MAX_ROOMS = 100


# ════════════════════════════════════════════════════════════════════
#  КОМНАТЫ
# ════════════════════════════════════════════════════════════════════
class Room:
    def __init__(self, code: str, game: E.Game):
        self.code = code
        self.game = game
        self.ver = 1
        self.chat: list[dict] = []
        self.chat_seq = 0
        self.chat_last: dict[int, float] = {}


def touch(room: Room):
    room.ver += 1
    room.game.last_activity = time.time()
    COND.notify_all()


def new_code() -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    while True:
        code = "".join(random.choice(alphabet) for _ in range(4))
        if code not in ROOMS:
            return code


class QuietServer(ThreadingHTTPServer):
    """Не печатает в окно безобидные обрывы соединения."""

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionError, OSError)):
            return
        super().handle_error(request, client_address)


def create_room(uid: int, name: str, with_bot: bool = False, photo: str = "") -> Room:
    with LOCK:
        if len(ROOMS) >= MAX_ROOMS:
            raise ValueError("Сервер переполнен, попробуйте позже")
        g = E.Game(0, uid)
        g.add_human(uid, name)
        g.players[0].photo = photo
        if with_bot:
            g.add_bot()
        room = Room(new_code(), g)
        ROOMS[room.code] = room
        return room


def delete_room(code: str):
    ROOMS.pop(code, None)
    COND.notify_all()


# ════════════════════════════════════════════════════════════════════
#  ПРОВЕРКА ПОДПИСИ TELEGRAM
# ════════════════════════════════════════════════════════════════════
def clean_name(n: str) -> str:
    n = re.sub(r"\s+", " ", (n or "").strip())[:24]
    return n or "Игрок"


def check_init_data(init: str):
    """Возвращает {'id':..., 'name':...} или None."""
    if not init:
        return None
    if DEV_MODE and init.startswith("dev:"):
        try:
            _, uid, name = init.split(":", 2)
            return {"id": int(uid), "name": clean_name(name)}
        except ValueError:
            return None
    if not TOKEN:
        return None
    try:
        data = dict(urllib.parse.parse_qsl(init, keep_blank_values=True))
        got = data.pop("hash", "")
        check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
        secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc, got):
            return None
        if time.time() - int(data.get("auth_date", "0")) > 3 * 86400:
            return None
        u = json.loads(data["user"])
        name = ((u.get("first_name") or "") + " " + (u.get("last_name") or "")).strip() \
            or u.get("username") or "Игрок"
        photo = u.get("photo_url") or ""
        if not photo.startswith("https://t.me/"):
            photo = ""
        return {"id": int(u["id"]), "name": clean_name(name), "photo": photo}
    except Exception:
        return None


# ════════════════════════════════════════════════════════════════════
#  СОСТОЯНИЕ ДЛЯ КЛИЕНТА
# ════════════════════════════════════════════════════════════════════
def view(room: Room, uid: int) -> dict:
    g = room.game
    me = next((i for i, p in enumerate(g.players) if p.uid == uid), -1)
    playing = g.state == "play"
    d = {
        "code": room.code, "ver": room.ver, "state": g.state, "round": g.round,
        "hardcore": g.hardcore, "host": g.host, "me": me, "turn": g.turn if playing else -1,
        "players": [{"id": p.uid, "name": p.name, "bot": p.bot, "hp": p.hp, "max": p.max_hp,
                     "items": p.items, "cuffed": p.cuffed, "alive": p.alive, "wins": p.wins,
                     "photo": getattr(p, "photo", "")}
                    for p in g.players],
        "myid": uid, "chat": room.chat[-40:], "chatmax": room.chat_seq, "afkMax": E.AFK_SECONDS,
        "tape": g.tape, "total": len(g.shells), "left": len(g.shells) - g.idx if playing else 0,
        "live0": g.load_live, "blank0": g.load_blank,
        "bel": None if g.hardcore else [g.bel_live, g.bel_blank],
        "sawed": g.sawed, "log": g.log[-30:], "ev": g.events[-30:], "evmax": g.ev_seq,
        "winsNeeded": E.WINS_NEEDED, "maxPlayers": E.MAX_PLAYERS,
        "bot": BOT_USERNAME, "now": time.time(),
        "winner": -1,
        "items": {k: [E.ITEMS[k][0], E.ITEMS[k][1], E.DESC[k]] for k in E.ITEM_ORDER},
    }
    if g.state == "over":
        w = g.winner()
        d["winner"] = g.players.index(w) if w else -1
    if me >= 0 and playing:
        p = g.players[me]
        d["known"] = [{"n": pos - g.idx + 1, "pos": pos, "live": v}
                      for pos, v in sorted(p.known.items()) if pos >= g.idx]
        if g.turn == me:
            d["usable"] = {it: dict(zip(("ok", "why"), g.can_use(p, it))) for it in set(p.items)}
            d["cuff"] = [g.pidx(q) for q in g.cuff_targets(p)]
            d["steal"] = {str(g.pidx(q)): lst for q, lst in g.steal_options(p).items()}
    if playing and not g.cur.bot:
        d["afk"] = max(0, int(E.AFK_SECONDS - (time.time() - g.turn_since)))
    return d


# ════════════════════════════════════════════════════════════════════
#  ДЕЙСТВИЯ ИГРОКОВ
# ════════════════════════════════════════════════════════════════════
def do_act(room: Room, user: dict, d: dict) -> dict:
    g = room.game
    uid = user["id"]
    t = d.get("type")
    me = g.find(uid)
    alert = None

    def idx(key="to"):
        i = d.get(key)
        if not isinstance(i, int) or isinstance(i, bool) or not 0 <= i < len(g.players):
            raise ValueError("Неверная цель")
        return i

    def host_only(msg="Это может только хозяин стола 👑"):
        if uid != g.host:
            raise ValueError(msg)

    if DEV_MODE and t == "dev_items" and me:   # только для тестов (DEV_MODE=1)
        me.items = [k for k in d.get("items", []) if k in E.ITEMS][:E.MAX_ITEMS]
        touch(room)
        return {"ok": True}

    if t == "chat":
        if not me:
            raise ValueError("Писать в чат могут только игроки за столом")
        txt = re.sub(r"[\x00-\x1f\x7f]+", " ", str(d.get("text") or "")).strip()[:120]
        if not txt:
            raise ValueError("Пустое сообщение")
        now = time.time()
        if now - room.chat_last.get(uid, 0) < 0.7:
            raise ValueError("Не так быстро")
        room.chat_last[uid] = now
        room.chat_seq += 1
        room.chat.append({"i": room.chat_seq, "u": uid, "n": me.name, "t": txt})
        del room.chat[:-60]
        touch(room)
        return {"ok": True}

    if g.state == "lobby":
        if t in ("addbot", "rmbot") and not me:
            raise ValueError("Сначала сядьте за стол")
        if t == "addbot":
            g.add_bot()
        elif t == "rmbot":
            g.remove_bot()
        elif t == "mode":
            host_only("Режим выбирает хозяин стола 👑")
            g.hardcore = bool(d.get("on"))
        elif t == "begin":
            host_only("Начать может только хозяин стола 👑")
            if len(g.players) < 2:
                raise ValueError("Нужно минимум 2 участника. Позовите друга или добавьте бота 🎭")
            g.log = []
            g.start_round()
        elif t == "leave":
            if not me:
                raise ValueError("Вас нет за столом")
            g.players.remove(me)
            humans = [p for p in g.players if not p.bot]
            if not humans:
                delete_room(room.code)
                return {"ok": True, "gone": True}
            if g.host == uid:
                g.host = humans[0].uid
        elif t == "host":
            host_only()
            p = g.players[idx()]
            if p.bot:
                raise ValueError("Бот не может быть хозяином")
            g.host = p.uid
        elif t == "kick":
            host_only()
            p = g.players[idx()]
            if p.uid == uid:
                raise ValueError("Себя выгнать нельзя")
            g.players.remove(p)
        elif t == "disband":
            host_only()
            delete_room(room.code)
            return {"ok": True, "gone": True}
        else:
            raise ValueError("Сейчас идёт набор игроков")

    elif g.state == "play":
        if t == "afk":
            if not me:
                raise ValueError("Вы наблюдаете за игрой")
            cur = g.cur
            if cur.bot:
                raise ValueError("Бот не зависает 🙂")
            if cur is me:
                raise ValueError("Сейчас ваш ход!")
            wait = E.AFK_SECONDS - (time.time() - g.turn_since)
            if wait > 0:
                raise ValueError(f"{cur.name} ещё может ходить. Подождите {int(wait) + 1} с")
            g.kick(cur)
        else:
            if not me:
                raise ValueError("Вы наблюдаете за игрой")
            if g.cur is not me:
                raise ValueError(f"Сейчас ходит {g.cur.name}")
            g.turn_since = time.time()
            if t == "shoot":
                g.act_shoot(me, g.players[idx()])
            elif t == "item":
                tgt = g.players[idx()] if d.get("to") is not None else None
                alert = g.act_item(me, d.get("item"), tgt)
            elif t == "adr":
                tgt = g.players[idx()] if d.get("to") is not None else None
                alert = g.act_adr(me, g.players[idx("victim")], d.get("item"), tgt)
            else:
                raise ValueError("Неизвестное действие")

    elif g.state == "between":
        if not me:
            raise ValueError("Вы наблюдаете за игрой")
        if t != "next":
            raise ValueError("Раунд окончен")
        g.start_round()

    elif g.state == "over":
        if not me:
            raise ValueError("Вы наблюдаете за игрой")
        if t != "rematch":
            raise ValueError("Игра окончена")
        ng = E.Game(0, g.host)
        for p in g.players:
            np_ = E.Player(p.uid, p.name, p.bot)
            np_.photo = getattr(p, "photo", "")
            ng.players.append(np_)
        ng.bot_seq = g.bot_seq
        ng.hardcore = g.hardcore
        room.game = ng

    room.game.last_action = time.time()
    touch(room)
    return {"ok": True, "alert": alert}


def join_room(room: Room, user: dict):
    g = room.game
    if g.find(user["id"]):
        return
    if g.state == "lobby":
        g.add_human(user["id"], user["name"])
        g.players[-1].photo = user.get("photo", "")
        g.last_action = time.time()
        touch(room)
    # если игра уже идёт — человек просто наблюдает


# ════════════════════════════════════════════════════════════════════
#  ХОДЫ БОТОВ И УБОРКА
# ════════════════════════════════════════════════════════════════════
def ticker():
    while True:
        time.sleep(0.4)
        try:
            with LOCK:
                now = time.time()
                for code, room in list(ROOMS.items()):
                    g = room.game
                    if now - g.last_activity > ROOM_TTL:
                        delete_room(code)
                        continue
                    if g.state == "play" and g.cur.bot and now - g.last_action >= BOT_PACE:
                        p = g.cur
                        try:
                            E.ai_apply(g, p, E.ai_decide(g, p))
                        except ValueError:
                            opps = [q for q in g.players if q.alive and q is not p]
                            g.act_shoot(p, random.choice(opps))
                        g.last_action = time.time()
                        touch(room)
        except Exception:
            traceback.print_exc()


# ════════════════════════════════════════════════════════════════════
#  HTTP
# ════════════════════════════════════════════════════════════════════
class Handler(BaseHTTPRequestHandler):
    server_version = "Buckshot/1.0"

    def log_message(self, *a):
        pass

    def _send(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _safe_json(self, obj, code=200):
        """Ответ, который не падает, если клиент уже закрыл соединение."""
        try:
            self._json(obj, code)
        except (ConnectionError, OSError):
            pass

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path in ("/", "/index.html"):
            f = HERE / "index.html"
            if f.exists():
                self._send(200, f.read_bytes(), "text/html; charset=utf-8")
            else:
                self._send(404, b"index.html not found", "text/plain")
        elif path == "/health":
            self._send(200, b"ok", "text/plain")
        else:
            self._send(404, b"not found", "text/plain")

    def do_POST(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n > 20000:
                return self._safe_json({"error": "too big"}, 413)
            body = json.loads(self.rfile.read(n) or b"{}")
            name = urllib.parse.urlparse(self.path).path.rsplit("/", 1)[-1]
            user = check_init_data(body.get("initData", ""))
            if not user:
                return self._safe_json({"error": "auth", "msg": "Откройте игру через Telegram"}, 401)
            self._safe_json(self.route(name, user, body))
        except (ConnectionError, OSError):
            pass  # клиент ушёл (закрыл игру / сменил вкладку) — это нормально
        except ValueError as e:
            self._safe_json({"error": "msg", "msg": str(e)})
        except Exception:
            traceback.print_exc()
            self._safe_json({"error": "msg", "msg": "Ошибка сервера"}, 500)

    def route(self, name: str, user: dict, b: dict) -> dict:
        code = str(b.get("room") or "").upper().strip()
        if name == "ping":
            return {"ok": True}
        if name == "create":
            room = create_room(user["id"], user["name"], bool(b.get("bot")), user.get("photo", ""))
            return {"room": room.code}
        if name == "join":
            with LOCK:
                room = ROOMS.get(code)
                if not room:
                    raise ValueError("Стол не найден или уже закрыт")
                join_room(room, user)
                return {"room": room.code}
        if name == "poll":
            since = int(b.get("since", -1))
            with COND:
                room = ROOMS.get(code)
                if not room:
                    return {"gone": True}
                if room.ver <= since:
                    COND.wait_for(lambda: code not in ROOMS or ROOMS[code].ver > since, timeout=20)
                room = ROOMS.get(code)
                if not room:
                    return {"gone": True}
                return {"ver": room.ver, "state": view(room, user["id"])}
        if name == "act":
            with LOCK:
                room = ROOMS.get(code)
                if not room:
                    return {"gone": True}
                return do_act(room, user, b)
        raise ValueError("Неизвестный запрос")


# ════════════════════════════════════════════════════════════════════
#  TELEGRAM-БОТ (приглашения и команды)
# ════════════════════════════════════════════════════════════════════
def tg(method: str, _t: int = 40, **params):
    params = {k: v for k, v in params.items() if v is not None}
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{TOKEN}/{method}",
        data=json.dumps(params).encode("utf-8"),
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=_t) as r:
            data = json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            data = json.loads(e.read())
        except Exception:
            raise RuntimeError(f"HTTP {e.code}")
    if not data.get("ok"):
        raise RuntimeError(data.get("description", "telegram error"))
    return data["result"]


def app_button(text: str, room: str = ""):
    url = PUBLIC_URL + ("/?room=" + room if room else "/")
    return {"inline_keyboard": [[{"text": text, "web_app": {"url": url}}]]}


def send(chat_id, text, markup=None):
    try:
        tg("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML",
           disable_web_page_preview=True, reply_markup=markup)
    except Exception as e:
        print("⚠️ Не удалось отправить сообщение:", e)


WELCOME = (
    "☠️ <b>BUCKSHOT ROULETTE</b> ☠️\n"
    "<i>Сырой подвал. Тусклая лампа. Один дробовик на всех.</i>\n\n"
    "Нажмите кнопку ниже — откроется игра.\n"
    "Чтобы играть с друзьями: создайте стол и нажмите «Пригласить друзей»."
)


def handle_message(m: dict):
    text = (m.get("text") or "").strip()
    chat = m["chat"]
    frm = m.get("from")
    if not text.startswith("/") or not frm:
        return
    head, _, payload = text.partition(" ")
    cmd, _, target = head[1:].partition("@")
    if target and target.lower() != BOT_USERNAME.lower():
        return
    cmd = cmd.lower()
    private = chat.get("type") == "private"
    if not PUBLIC_URL:
        send(chat["id"], "⏳ Игра ещё запускается. Повторите через минуту.")
        return
    if cmd in ("start", "play", "help"):
        payload = payload.strip()
        if payload.startswith("room_"):
            code = payload[5:].upper()
            with LOCK:
                exists = code in ROOMS
            if exists:
                send(chat["id"], f"🕯 Вас зовут за стол <b>{html.escape(code)}</b>.\n"
                                 "<i>Нажмите кнопку, чтобы сесть.</i>",
                     app_button("🕯 Сесть за стол", code))
            else:
                send(chat["id"], "🥀 Этот стол уже закрыт. Попросите друга создать новый.",
                     app_button("☠️ Создать свой стол"))
            return
        send(chat["id"], WELCOME, app_button("🔫 Играть") if private else None)
        if not private:
            send(chat["id"], "Чтобы начать игру здесь, напишите /newgame")
    elif cmd == "newgame":
        name = clean_name(((frm.get("first_name") or "") + " " + (frm.get("last_name") or "")))
        try:
            room = create_room(frm["id"], name)
        except ValueError as e:
            send(chat["id"], str(e))
            return
        if private:
            send(chat["id"], f"🕯 Стол <b>{room.code}</b> накрыт. Открывайте игру 👇",
                 app_button("🔫 Открыть стол", room.code))
        else:
            link = f"https://t.me/{BOT_USERNAME}?start=room_{room.code}"
            send(chat["id"],
                 f"☠️ <b>{html.escape(name)}</b> накрыл стол <b>{room.code}</b>.\n"
                 "<i>Кто не боится — садитесь.</i>",
                 {"inline_keyboard": [[{"text": "🕯 Сесть за стол", "url": link}]]})


def bot_thread():
    global BOT_USERNAME
    try:
        me = tg("getMe")
    except Exception as e:
        print(f"❌ Не удалось подключиться к Telegram: {e}\n"
              "   Проверьте токен (из @BotFather) и интернет.")
        os._exit(1)
    BOT_USERNAME = me["username"]
    try:
        tg("deleteWebhook")
        tg("setMyCommands", commands=[
            {"command": "newgame", "description": "Накрыть стол (создать игру)"},
            {"command": "play", "description": "Открыть игру"},
        ])
    except Exception as e:
        print("⚠️", e)
    offset = None
    while True:
        try:
            ups = tg_updates(offset)
        except Exception as e:
            if "onflict" in str(e):
                print("⚠️ Этот бот уже запущен где-то ещё (другое окно/устройство). Закройте его.")
            time.sleep(4)
            continue
        for u in ups:
            offset = u["update_id"] + 1
            if "message" in u:
                try:
                    handle_message(u["message"])
                except Exception:
                    traceback.print_exc()


def tg_updates(offset):
    return tg("getUpdates", _t=75, timeout=50, offset=offset, allowed_updates=["message"])


def set_menu_button():
    if not (TOKEN and PUBLIC_URL):
        return
    try:
        tg("setChatMenuButton", menu_button={
            "type": "web_app", "text": "☠️ Играть", "web_app": {"url": PUBLIC_URL + "/"}})
    except Exception as e:
        print("⚠️ Не удалось поставить кнопку меню:", e)


# ════════════════════════════════════════════════════════════════════
#  БЕСПЛАТНАЯ HTTPS-ССЫЛКА (Cloudflare Tunnel)
# ════════════════════════════════════════════════════════════════════
def find_cloudflared():
    p = shutil.which("cloudflared")
    if p:
        return p
    local = HERE / ("cloudflared.exe" if os.name == "nt" else "cloudflared")
    if local.exists():
        return str(local)
    if "com.termux" in os.environ.get("PREFIX", ""):
        print("❌ В Termux выполните:  pkg install -y cloudflared   и запустите снова.")
        return None
    system, mach = platform.system(), platform.machine().lower()
    asset = None
    if system == "Windows":
        asset = "cloudflared-windows-" + ("386.exe" if mach in ("x86", "i386", "i686") else "amd64.exe")
    elif system == "Linux":
        arch = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64",
                "armv7l": "arm", "armv6l": "arm", "i386": "386", "i686": "386"}.get(mach)
        asset = f"cloudflared-linux-{arch}" if arch else None
    if not asset:
        print("❌ Установите cloudflared вручную (Mac: brew install cloudflared) и запустите снова.")
        return None
    url = f"https://github.com/cloudflare/cloudflared/releases/latest/download/{asset}"
    print(f"⬇️  Скачиваю Cloudflare Tunnel (один раз, ~30 МБ)…")
    try:
        tmp = local.with_suffix(".part")
        with urllib.request.urlopen(url, timeout=120) as r, open(tmp, "wb") as f:
            shutil.copyfileobj(r, f)
        tmp.replace(local)
        local.chmod(0o755)
        return str(local)
    except Exception as e:
        print(f"❌ Не удалось скачать cloudflared: {e}\n   Скачайте вручную: {url}\n"
              f"   и положите файл в папку с игрой под именем {local.name}")
        return None


def announce(url: str):
    set_menu_button()
    bar = "═" * 60
    print(f"\n{bar}\n✅ ИГРА ЗАПУЩЕНА!\n"
          f"   Откройте своего бота в Telegram и нажмите кнопку «☠️ Играть» (слева от поля ввода).\n"
          f"   Адрес игры (меняется при каждом запуске): {url}\n"
          f"   Окно не закрывайте — пока оно открыто, друзья могут играть.\n{bar}\n")


def tunnel_thread():
    global PUBLIC_URL
    while True:
        cf = find_cloudflared()
        if not cf:
            time.sleep(15)
            continue
        try:
            proc = subprocess.Popen(
                [cf, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{PORT}"],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                encoding="utf-8", errors="replace")
        except OSError as e:
            print("❌ Не удалось запустить cloudflared:", e)
            time.sleep(15)
            continue
        for line in proc.stdout:
            m = re.search(r"https://(?!api\.)[a-z0-9-]+\.trycloudflare\.com", line)
            if m and m.group(0) != PUBLIC_URL:
                PUBLIC_URL = m.group(0)
                time.sleep(3)  # даём адресу «прогреться»
                announce(PUBLIC_URL)
        proc.wait()
        PUBLIC_URL = ""
        print("⚠️ Туннель оборвался, перезапускаю через 5 секунд…")
        time.sleep(5)


# ════════════════════════════════════════════════════════════════════
#  ЗАПУСК
# ════════════════════════════════════════════════════════════════════
def load_env():
    f = HERE / ".env"
    if f.exists():
        for line in f.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def main():
    global TOKEN, DEV_MODE, PORT, PUBLIC_URL
    load_env()
    TOKEN = os.getenv("BOT_TOKEN", "").strip()
    DEV_MODE = os.getenv("DEV_MODE", "") == "1"
    PORT = int(os.getenv("PORT", "8080"))
    PUBLIC_URL = os.getenv("PUBLIC_URL", "").strip().rstrip("/")
    if not TOKEN and not DEV_MODE:
        print("❌ Токен не найден (файл .env пустой или его нет).\n"
              "   Удалите файл .env из папки и запустите заново — вас снова спросят токен.\n"
              "   Токен выдаёт @BotFather.")
        sys.exit(1)

    httpd = None
    for p in range(PORT, PORT + 10):
        try:
            httpd = QuietServer(("127.0.0.1", p), Handler)
            PORT = p
            break
        except OSError:
            continue
    if not httpd:
        print("❌ Не удалось занять порт. Закройте другое окно с игрой и запустите снова.")
        sys.exit(1)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    threading.Thread(target=ticker, daemon=True).start()
    print(f"🖥  Локальный сервер: http://127.0.0.1:{PORT}")

    if TOKEN:
        threading.Thread(target=bot_thread, daemon=True).start()
    if PUBLIC_URL:
        announce(PUBLIC_URL)
    elif os.getenv("NO_TUNNEL") != "1":
        threading.Thread(target=tunnel_thread, daemon=True).start()
    else:
        print("ℹ️  Туннель отключён (NO_TUNNEL=1).")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n👋 Остановлено.")


if __name__ == "__main__":
    main()
