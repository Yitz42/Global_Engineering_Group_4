"""Teacher sign-in. The teacher pages show every student's answers and can change what phones get, so another device on
the hub's Wi-Fi must sign in with a teacher's name and PIN. Until a teacher is added, they open only on the hub laptop
itself. The pages phones use (their pack, recordings, the setup link and the shared scripts) stay open.

PINs are kept as salted PBKDF2 hashes; a signed-in browser holds a random token whose hash is kept here. Wrong PINs
from one device lock it out for a while, longer each time.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from typing import Dict, Optional, Tuple
from urllib.parse import urlencode

from .web import CSS, Request, Response, esc, json_response, redirect

PUBLIC_PATHS = {"/api/pack", "/phone-setup", "/signin", "/signout"}
PUBLIC_PREFIXES = ("/voice/", "/site/")
COOKIE = "teacher"
SESSION_S = 30 * 86400
ROUNDS = 120000
MIN_PIN, MAX_PIN, MAX_NAME = 4, 40, 40
MAX_TRIES = 5            # wrong PINs before a device waits
LOCK_S = 60              # the first wait; it doubles each time after, up to an hour


def pin_hash(pin: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), bytes.fromhex(salt), ROUNDS).hex()


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def is_local(req: Request) -> bool:
    return req.client in ("127.0.0.1", "::1")


def safe_next(target: str) -> str:
    """Only a page on this hub, never another site."""
    return target if target.startswith("/") and not target.startswith("//") and "\\" not in target else "/"


class HubTeachers:
    """Mixed into Hub."""

    _who = threading.local()

    def _teacher_routes(self) -> None:
        self._tries: Dict[str, Tuple[int, float]] = {}   # device -> (wrong PINs, locked until)
        self._tries_lock = threading.Lock()
        app = self.app
        app.guard = self.teacher_guard
        app.add_route("GET", "/signin", self.signin_page)
        app.add_route("POST", "/signin", self.signin)
        app.add_route("POST", "/signout", self.signout)
        app.add_route("GET", "/teachers", self.teachers_page)
        app.add_route("POST", "/teachers/add", self.teacher_add)
        app.add_route("POST", "/teachers/remove", self.teacher_remove)
        app.add_route("POST", "/teachers/laptop", self.teacher_laptop)

    # -- who is asking --------------------------------------------------------------

    def teacher_names(self):
        return [r["name"] for r in self.db.all("SELECT name FROM teachers ORDER BY name COLLATE NOCASE")]

    def has_teachers(self) -> bool:
        return bool(self.db.one("SELECT 1 AS x FROM teachers LIMIT 1"))

    def signed_in(self) -> str:
        """The teacher signed in on the browser this request came from ('' = none)."""
        return getattr(self._who, "name", "")

    def pin_on_laptop(self) -> bool:
        return self.setting("pin_on_laptop") == "1" and self.has_teachers()

    def teacher_guard(self, req: Request) -> Optional[Response]:
        self._who.name = ""
        token = req.cookies.get(COOKIE, "")
        if token:
            row = self.db.one("SELECT name FROM teacher_sessions WHERE token = ? AND expires > ?", (token_hash(token), time.time()))
            self._who.name = row["name"] if row else ""
        path = req.path
        if path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES) or self._who.name:
            return None
        if is_local(req) and not self.pin_on_laptop():
            return None
        if req.method == "GET" and not path.startswith("/api/") and not path.endswith((".csv", ".json", ".zip")):
            here = path + ("?" + urlencode(req.query) if req.query else "")
            return redirect("/signin" + ("?" + urlencode({"next": here}) if here != "/" else ""))
        return json_response({"error": "Sign in as a teacher first."}, status=403)

    # -- signing in -------------------------------------------------------------------

    def _locked_for(self, client: str) -> int:
        with self._tries_lock:
            _, until = self._tries.get(client, (0, 0.0))
        return max(0, int(until - time.time() + 0.999))

    def _wrong_pin(self, client: str) -> None:
        with self._tries_lock:
            n, _ = self._tries.get(client, (0, 0.0))
            n += 1
            until = time.time() + min(3600, LOCK_S * 2 ** (n - MAX_TRIES)) if n >= MAX_TRIES else 0.0
            self._tries[client] = (n, until)

    def check_pin(self, name: str, pin: str) -> str:
        """The teacher's name as stored, if the PIN is theirs ('' if not)."""
        row = self.db.one("SELECT name, salt, hash FROM teachers WHERE name = ? COLLATE NOCASE", (name.strip(),))
        if not row:
            pin_hash(pin, "00" * 16)   # take as long as a real check
            return ""
        return row["name"] if hmac.compare_digest(pin_hash(pin, row["salt"]), row["hash"]) else ""

    def _signin_html(self, nxt: str, msg: str = "", warn: bool = True, name: str = "") -> str:
        from .hubui import HUB_CSS
        notice = f"<div class='notice{' warn' if warn else ''}' role='alert'>{esc(msg)}</div>" if msg else ""
        if not self.has_teachers():
            body = ("<p>The teacher pages open only on the hub laptop itself until a teacher is added there.</p>"
                    "<p class='small'>On the hub laptop, open <strong>Teachers</strong> in the menu and add yourself with a PIN. "
                    "Then sign in here.</p>")
        else:
            body = (f"<form method='post' action='/signin'><input type='hidden' name='next' value='{esc(nxt)}'>"
                    f"<label for='tname'>Your name</label><input type='text' id='tname' name='name' value='{esc(name)}' "
                    f"maxlength='{MAX_NAME}' autocomplete='username' required autofocus>"
                    f"<label for='tpin'>PIN</label><input type='password' id='tpin' name='pin' maxlength='{MAX_PIN}' "
                    "autocomplete='current-password' required>"
                    "<button class='wide'>Sign in</button></form>"
                    "<p class='small'>Forgot your PIN? Another teacher can give you a new one on the Teachers page, "
                    "or do it on the hub laptop.</p>")
        return ("<!doctype html><html lang='en'><head><meta charset='utf-8'>"
                "<meta name='viewport' content='width=device-width,initial-scale=1'>"
                f"<title>Sign in · MeshLearn Teacher Hub</title><style>{CSS}{HUB_CSS}</style></head><body>"
                "<main id='main' class='content' style='max-width:420px;margin:0 auto'>"
                f"<div class='top'><div><h1>MeshLearn teacher hub</h1><span class='sub'>Sign in to see the teacher pages</span></div></div>"
                f"{notice}<section class='panel'>{body}</section></main></body></html>")

    def signin_page(self, req: Request) -> Response:
        if self.signed_in() or (is_local(req) and not self.has_teachers()):
            return redirect(safe_next(req.query.get("next", "/")))
        return Response(self._signin_html(safe_next(req.query.get("next", "/"))))

    def signin(self, req: Request) -> Response:
        nxt = safe_next(req.form.get("next", "/"))
        name_in = req.form.get("name", "")[:MAX_NAME]
        wait = self._locked_for(req.client)
        if wait:
            return Response(self._signin_html(nxt, f"Too many wrong PINs. Try again in {wait} seconds.", name=name_in), status=429)
        name = self.check_pin(name_in, req.form.get("pin", "")[:MAX_PIN])
        if not name:
            self._wrong_pin(req.client)
            return Response(self._signin_html(nxt, "That name and PIN do not match.", name=name_in), status=403)
        with self._tries_lock:
            self._tries.pop(req.client, None)
        token = secrets.token_urlsafe(24)
        now = time.time()
        self.db.execute("DELETE FROM teacher_sessions WHERE expires < ?", (now,))
        self.db.execute("INSERT INTO teacher_sessions (token, name, expires) VALUES (?, ?, ?)", (token_hash(token), name, now + SESSION_S))
        return redirect(nxt).set_cookie(COOKIE, token, max_age=SESSION_S)

    def signout(self, req: Request) -> Response:
        token = req.cookies.get(COOKIE, "")
        if token:
            self.db.execute("DELETE FROM teacher_sessions WHERE token = ?", (token_hash(token),))
        return redirect("/signin" if not is_local(req) or self.pin_on_laptop() else "/").set_cookie(COOKIE, "", max_age=0)

    # -- the Teachers page --------------------------------------------------------------

    def set_teacher_pin(self, name: str, pin: str) -> str:
        """Add a teacher, or give one a new PIN. Returns what went wrong ('' = done)."""
        name = " ".join(name.split())[:MAX_NAME]
        if not name:
            return "Type the teacher's name."
        if not (MIN_PIN <= len(pin) <= MAX_PIN):
            return f"A PIN needs {MIN_PIN} to {MAX_PIN} characters."
        row = self.db.one("SELECT name FROM teachers WHERE name = ? COLLATE NOCASE", (name,))
        stored = row["name"] if row else name
        salt = secrets.token_hex(16)
        self.db.execute("INSERT OR REPLACE INTO teachers (name, salt, hash, added) VALUES (?, ?, ?, ?)",
                        (stored, salt, pin_hash(pin, salt), time.time()))
        if row:   # a new PIN signs the old one's browsers out
            self.db.execute("DELETE FROM teacher_sessions WHERE name = ?", (stored,))
        return ""

    def teachers_page(self, req: Request) -> Response:
        msg = req.query.get("msg", "")
        notice = f"<div class='notice{' warn' if req.query.get('warn') else ''}'>{esc(msg)}</div>" if msg else ""
        me = self.signed_in()
        names = self.teacher_names()
        if names:
            rows = "".join(
                f"<div><span class='grow'><strong>{esc(n)}</strong>"
                + ("<span class='small'>You, on this browser</span>" if n == me else "") + "</span>"
                f"<form method='post' action='/teachers/remove' data-q='Remove {esc(n)}? They will be signed out.' onsubmit='return confirm(this.dataset.q)'>"
                f"<input type='hidden' name='name' value='{esc(n)}'><button class='secondary tiny'>Remove</button></form></div>"
                for n in names)
            listing = f"<div class='list'>{rows}</div>"
        else:
            listing = ("<div class='notice warn'>No teachers yet, so these pages open only on this hub laptop. "
                       "Add yourself to use them from a phone or another laptop on the hub's Wi-Fi.</div>")
        add = ("<section class='panel'><h2>Add a teacher, or give one a new PIN</h2>"
               "<form method='post' action='/teachers/add'>"
               f"<label for='nn'>Name</label><input type='text' id='nn' name='name' maxlength='{MAX_NAME}' required>"
               f"<label for='np'>PIN ({MIN_PIN} or more numbers or letters)</label>"
               f"<input type='password' id='np' name='pin' minlength='{MIN_PIN}' maxlength='{MAX_PIN}' autocomplete='new-password' required>"
               f"<label for='np2'>The same PIN again</label>"
               f"<input type='password' id='np2' name='pin2' minlength='{MIN_PIN}' maxlength='{MAX_PIN}' autocomplete='new-password' required>"
               "<button>Save</button></form></section>")
        laptop = ""
        if names:
            checked = " checked" if self.setting("pin_on_laptop") == "1" else ""
            laptop = ("<section class='panel'><h2>On this hub laptop</h2><form method='post' action='/teachers/laptop'>"
                      f"<label class='cardpick'><input type='checkbox' name='on' value='1'{checked}>"
                      "<span>Ask for a PIN on the hub laptop too. Leave this off if only teachers use the laptop.</span></label>"
                      "<button class='secondary'>Save</button></form>"
                      "<p class='small'>Locked out of the laptop? Start the hub with <code>--no-laptop-pin</code>.</p></section>")
        signout = ""
        if me:
            signout = "<form method='post' action='/signout'><button class='secondary'>Sign out</button></form>"
        elif names:
            signout = "<a class='button secondary' href='/signin?next=/teachers'>Sign in</a>"
        body = (notice + "<div class='cols'><div class='col'><h2>Teachers who can sign in</h2>" + listing
                + "<p class='small'>Every teacher can see all classes, mark work and change assignments. Phones never need a PIN "
                  "to fetch their lessons.</p>" + signout + "</div><div class='col'>" + add + laptop + "</div></div>")
        return Response(self._page("Teachers", body, sub="Who can open these pages from another device"))

    def teacher_add(self, req: Request) -> Response:
        pin = req.form.get("pin", "")
        if pin != req.form.get("pin2", ""):
            return redirect("/teachers?" + urlencode({"msg": "The two PINs are not the same. Nothing was saved.", "warn": 1}))
        problem = self.set_teacher_pin(req.form.get("name", ""), pin)
        if problem:
            return redirect("/teachers?" + urlencode({"msg": problem, "warn": 1}))
        return redirect("/teachers?" + urlencode({"msg": "Saved. They can sign in from any device on the hub's Wi-Fi."}))

    def teacher_remove(self, req: Request) -> Response:
        name = req.form.get("name", "")
        self.db.execute("DELETE FROM teachers WHERE name = ?", (name,))
        self.db.execute("DELETE FROM teacher_sessions WHERE name = ?", (name,))
        if not self.has_teachers():
            return redirect("/teachers?" + urlencode({"msg": "Removed. With no teachers, these pages open only on the hub laptop.", "warn": 1}))
        if name == self.signed_in():
            return redirect("/signin" if not is_local(req) or self.pin_on_laptop() else "/")
        return redirect("/teachers?" + urlencode({"msg": f"Removed {name}."}))

    def teacher_laptop(self, req: Request) -> Response:
        on = req.form.get("on") == "1"
        if on and is_local(req) and not self.signed_in():
            return redirect("/teachers?" + urlencode({"msg": "Sign in first (the Sign in button below), so you know your PIN works. Then turn this on.",
                                                      "warn": 1}))
        self.set_setting("pin_on_laptop", "1" if on else "0")
        return redirect("/teachers?" + urlencode({"msg": "Saved."}))
