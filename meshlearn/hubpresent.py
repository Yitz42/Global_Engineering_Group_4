"""Live questions, for a talk about MeshLearn or a visit to a school: the audience tries the idea for themselves.

The presenter writes a few questions here and sends them by radio to a village phone. People in the room join that
phone's Wi-Fi hotspot by scanning a QR code on the big screen and answer on the phone's /live page (phonelive.py,
android Live.kt). The phone gathers everyone's answers for a few seconds and sends them back by radio as one
message, and the presenter screen here shows them arriving: so the answers take exactly the path students' work
would, with no internet anywhere.

Answers are kept apart from the school: they never reach the class lists, marking or progress.

People who are not in the room (a talk that is also streamed) can answer on a public web page instead (docs/live in
the repository, served by GitHub Pages). That page cannot reach this laptop, so a small Firebase Realtime Database
sits between them: the hub writes the questions there, the page adds answers there, and the hub collects them into
the same pool as the radio answers. It is optional, needs the laptop to have internet, and uses no library: plain
HTTPS requests to Firebase's REST interface. The database's rules (online_rules) let only this hub change the
questions, through a key in the rules, and let anyone add or change their own answer while the questions are open.

Radio messages: POLL (hub -> phone) {"i": id, "T": title, "q": [{"p": prompt, "o": [options]} | {"p": prompt}], "on": 1}
or {"i": id, "on": 0} to close; VOTES (phone -> hub) {"i": id, "r": [{"k": person, "n": name, "a": [answers]}]},
where a choice answer is the option's number and a written one its text.
"""

from __future__ import annotations

import json
import re
import secrets
import threading
import time
import urllib.parse
import urllib.request
from typing import Callable, List, Optional

from . import protocol
from .web import Request, Response, esc, json_response, redirect

MAX_QUESTIONS = 6
MAX_OPTIONS = 6
TITLE_CHARS = 80
PROMPT_CHARS = 160
OPTION_CHARS = 40
ANSWER_CHARS = 140
NAME_CHARS = 30
MAX_PEOPLE = 40          # per radio message
_TOKEN = re.compile(r"^[A-Za-z0-9]{4,16}$")

DEFAULT_TITLE = "Your thoughts on MeshLearn"
DEFAULT_QUESTIONS = """Could MeshLearn help schools you know? | Yes | Maybe | No
How do students far from a school get their lessons now? | They don't | Paper sent home | Radio or TV | Phones with internet
What should students learn first with it?"""


def parse_questions(text: str) -> List[dict]:
    """One question a line. "Question | option | option" is a choice; a line with no options is answered in words."""
    out: List[dict] = []
    for line in (text or "").splitlines():
        parts = [p.strip() for p in line.split("|")]
        prompt = parts[0][:PROMPT_CHARS]
        if not prompt:
            continue
        options = [o[:OPTION_CHARS] for o in parts[1:] if o][:MAX_OPTIONS]
        out.append({"p": prompt, "o": options} if len(options) >= 2 else {"p": prompt})
        if len(out) == MAX_QUESTIONS:
            break
    return out


def questions_text(questions: List[dict]) -> str:
    return "\n".join(" | ".join([q["p"]] + q.get("o", [])) for q in questions)


def clean_questions(raw) -> List[dict]:
    """Questions as they arrive in a POLL message (the phones use this too, through their own copies)."""
    out: List[dict] = []
    for q in raw[:MAX_QUESTIONS] if isinstance(raw, list) else []:
        if not isinstance(q, dict) or not str(q.get("p") or "").strip():
            continue
        prompt = str(q["p"]).strip()[:PROMPT_CHARS]
        options = [str(o).strip()[:OPTION_CHARS] for o in q.get("o") or [] if str(o).strip()][:MAX_OPTIONS] \
            if isinstance(q.get("o"), list) else []
        out.append({"p": prompt, "o": options} if len(options) >= 2 else {"p": prompt})
    return out


def clean_answers(questions: List[dict], raw) -> list:
    """One answer per question: the option's number for a choice, the words for the rest, None where unanswered."""
    raw = raw if isinstance(raw, list) else []
    out: list = []
    for n, q in enumerate(questions):
        value = raw[n] if n < len(raw) else None
        if q.get("o"):
            out.append(value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < len(q["o"]) else None)
        else:
            text = re.sub(r"\s+", " ", str(value)).strip()[:ANSWER_CHARS] if isinstance(value, str) else ""
            out.append(text or None)
    return out


ONLINE = "online"        # poll_answers.phone for answers that came over the internet
ONLINE_EVERY_S = 3.0
DEFAULT_ONLINE_PAGE = "https://yitz42.github.io/Global_Engineering_Group_4/live/"
_DB_HOST = re.compile(r"^[a-z0-9-]+(\.[a-z0-9-]+)*\.(firebaseio\.com|firebasedatabase\.app)$")


def online_db(text: str) -> str:
    """The database address as Firebase shows it, made plain: "https://name-default-rtdb.firebaseio.com"; "" if it isn't one."""
    text = (text or "").strip()
    parts = urllib.parse.urlsplit(text if "//" in text else "https://" + text)
    host = parts.hostname or ""
    if host == "127.0.0.1" and parts.port:   # a stand-in database, for trying it out
        return f"http://127.0.0.1:{parts.port}"
    return f"https://{host}" if _DB_HOST.match(host) else ""


def online_url(page: str, db: str) -> str:
    """The public page, told which database to use."""
    page = (page or DEFAULT_ONLINE_PAGE).strip()
    return page + ("&" if "?" in page else "?") + "db=" + urllib.parse.urlsplit(db).netloc if db else ""


def online_rules(key: str) -> str:
    """Rules to paste into the database: only the hub (it knows the key) sets the questions; visitors add answers."""
    return """{
  "rules": {
    "current": {
      ".write": "newData.child('k').val() === '%s'",
      "pub": { ".read": true }
    },
    "answers": {
      ".read": true,
      "$poll": {
        "$person": {
          ".write": "$person.matches(/^[A-Za-z0-9]{8,16}$/) && newData.exists() && $poll === root.child('current/pub/i').val() && root.child('current/pub/on').val() === 1",
          ".validate": "newData.hasChildren(['a', 't'])",
          "a": { ".validate": "newData.isString() && newData.val().length <= 2000" },
          "n": { ".validate": "newData.isString() && newData.val().length <= 30" },
          "t": { ".validate": "newData.val() === now" },
          "$other": { ".validate": false }
        }
      }
    }
  }
}""" % key


def https_json(method: str, url: str, body=None, timeout: float = 8.0):
    """One request to the database's REST interface."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:   # nosec: the teacher's own Firebase address
        return json.loads(resp.read().decode() or "null")


def wifi_qr(name: str, password: str) -> str:
    """What a phone camera reads as "join this Wi-Fi"."""
    def q(s: str) -> str:
        return re.sub(r'([\\;,:"])', r"\\\1", s)
    return f"WIFI:T:WPA;S:{q(name)};P:{q(password)};;" if password else f"WIFI:T:nopass;S:{q(name)};;"


class HubPresent:
    """Mixed into Hub."""

    def _present_routes(self) -> None:
        app = self.app
        app.add_route("GET", "/present", self.present_page)
        app.add_route("POST", "/present", self.present_send)
        app.add_route("POST", "/present/close", self.present_close)
        app.add_route("POST", "/present/clear", self.present_clear)
        app.add_route("GET", "/present/show", self.present_show)
        app.add_route("GET", "/api/present", lambda req: json_response(self.present_data()))
        self._online_http: Callable = https_json
        self._online_state = {"ok": False, "error": "", "at": 0.0}
        self._online_thread: Optional[threading.Thread] = None
        if self.setting("present_online_db"):
            self.online_start()

    # -- the questions ------------------------------------------------------------------

    def current_poll(self) -> Optional[dict]:
        row = self.db.one("SELECT * FROM polls ORDER BY created DESC LIMIT 1")
        if not row:
            return None
        poll = dict(row)
        poll["questions"] = json.loads(poll["questions"])
        return poll

    def send_poll(self, phone: str, title: str, questions: List[dict]) -> str:
        """Send these questions to a phone by radio. The same questions again keep their answers."""
        current = self.current_poll()
        if current and current["phone"] == phone and current["title"] == title and current["questions"] == questions:
            poll_id = current["id"]
        else:
            poll_id = secrets.token_hex(3)
            self.db.execute("INSERT INTO polls (id, title, questions, created, phone, msg_id, open) VALUES (?, ?, ?, ?, ?, NULL, 1)",
                            (poll_id, title, json.dumps(questions, ensure_ascii=False), time.time(), phone))
        self.messenger.drop_pending(phone, protocol.POLL)   # only the newest questions matter
        msg_id = self.messenger.send(phone, protocol.POLL, {"i": poll_id, "T": title, "q": questions, "on": 1})
        self.db.execute("UPDATE polls SET msg_id = ?, open = 1 WHERE id = ?", (msg_id, poll_id))
        return poll_id

    def on_votes(self, src: str, p: dict) -> int:
        """Answers from a phone, gathered from everyone who answered there in the last few seconds."""
        poll_id = str(p.get("i") or "")[:12]
        row = self.db.one("SELECT questions FROM polls WHERE id = ?", (poll_id,))
        if not row:
            return 0
        questions = json.loads(row["questions"])
        now, people = time.time(), 0
        for r in (p.get("r") or [])[:MAX_PEOPLE] if isinstance(p.get("r"), list) else []:
            if not isinstance(r, dict) or not _TOKEN.match(str(r.get("k") or "")):
                continue
            answers = clean_answers(questions, r.get("a"))
            if all(a is None for a in answers):
                continue
            self._store_answer(poll_id, src, str(r["k"]), r.get("n"), answers, now)
            people += 1
        signal = self.radio_signal(src)
        self.db.execute("INSERT INTO poll_batches (poll_id, phone, received, people, packets, rssi, snr) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (poll_id, src, now, people, protocol.frame_count(protocol.VOTES, p), signal.get("rssi"), signal.get("snr")))
        return people

    def _store_answer(self, poll_id: str, src: str, token: str, name, answers: list, now: float) -> None:
        name = re.sub(r"\s+", " ", str(name or "")).strip()[:NAME_CHARS]
        self.db.execute("INSERT OR REPLACE INTO poll_answers (poll_id, phone, token, name, answers, received) "
                        "VALUES (?, ?, ?, ?, ?, ?)", (poll_id, src, token, name, json.dumps(answers, ensure_ascii=False), now))

    # -- answers from the internet ------------------------------------------------------------

    def online_key(self) -> str:
        key = self.setting("present_online_key")
        if not key:
            key = secrets.token_hex(12)
            self.set_setting("present_online_key", key)
        return key

    def online_start(self) -> None:
        if self._online_thread is None or not self._online_thread.is_alive():
            self._online_thread = threading.Thread(target=self._online_loop, name="online-answers", daemon=True)
            self._online_thread.start()

    def _online_loop(self) -> None:
        pushed = None
        while True:
            try:
                pushed = self.online_sync(pushed)
            except Exception as exc:  # no internet, a wrong address, rules not pasted yet: say so, keep trying
                self._online_state = {"ok": False, "error": str(exc)[:200], "at": time.time()}
            time.sleep(ONLINE_EVERY_S)

    def online_sync(self, pushed=None):
        """Put the current questions in the database if they changed, then collect new answers. Returns what is there now."""
        db = self.setting("present_online_db")
        if not db:
            return pushed
        poll = self.current_poll()
        want = {"k": self.online_key(), "pub": {"i": poll["id"], "T": poll["title"], "q": poll["questions"], "on": 1 if poll["open"] else 0}
                if poll else {"i": "", "on": 0}}
        if want != pushed:
            self._online_http("PUT", f"{db}/current.json", want)
            pushed = want
        if poll:
            after = float(self.setting("present_online_after") or 0)   # answers cleared on the hub stay cleared
            got = self._online_http("GET", f"{db}/answers/{urllib.parse.quote(poll['id'])}.json") or {}
            have = {r["token"]: r["received"] for r in self.db.all(
                "SELECT token, received FROM poll_answers WHERE poll_id = ? AND phone = ?", (poll["id"], ONLINE))}
            for token, r in (got.items() if isinstance(got, dict) else []):
                if not _TOKEN.match(str(token)) or not isinstance(r, dict) or not isinstance(r.get("t"), (int, float)):
                    continue
                when = r["t"] / 1000.0
                if when <= after or have.get(token, 0) >= when:
                    continue
                try:
                    raw = json.loads(r.get("a") or "[]")
                except ValueError:
                    continue
                answers = clean_answers(poll["questions"], raw)
                if not all(a is None for a in answers):
                    self._store_answer(poll["id"], ONLINE, token, r.get("n"), answers, when)
        self._online_state = {"ok": True, "error": "", "at": time.time()}
        return pushed

    # -- the setup page -------------------------------------------------------------------

    def present_page(self, req: Request) -> Response:
        poll = self.current_poll()
        phones = self.db.all("SELECT node_id, name, info FROM phones ORDER BY last_seen DESC")
        chosen = poll["phone"] if poll else (phones[0]["node_id"] if phones else "")
        address = self.reported_address(chosen) or self.setting("present_address")
        title = poll["title"] if poll else DEFAULT_TITLE
        text = questions_text(poll["questions"]) if poll else DEFAULT_QUESTIONS
        options = "".join(f"<option value='{esc(ph['node_id'])}'{' selected' if ph['node_id'] == chosen else ''}>"
                          f"{esc(ph['name'])} ({esc(ph['node_id'])})</option>" for ph in phones)
        status = ""
        if poll:
            delivered = self.messenger.message_status(poll["msg_id"])
            state = ("Closed: the phone no longer takes answers." if not poll["open"] else
                     "On the phone: people can answer." if delivered == "acked" else
                     "The radio gave up sending them. Send them again." if delivered == "failed" else
                     "Going out by radio. A few packets, so this takes a little while.")
            people = self.db.one("SELECT COUNT(*) AS n FROM poll_answers WHERE poll_id = ?", (poll["id"],))["n"]
            online = self.db.one("SELECT COUNT(*) AS n FROM poll_answers WHERE poll_id = ? AND phone = ?", (poll["id"], ONLINE))["n"]
            status = (
                "<section class='panel' style='margin-bottom:16px'><h2 style='margin-top:0'>Now</h2>"
                f"<div class='kv'><span><span class='k'>Questions</span><strong>{esc(state)}</strong></span>"
                f"<span><span class='k'>People who answered</span><strong>{people}"
                f"{f' ({online} online)' if online else ''}</strong></span>"
                + (f"<span><span class='k'>Online page</span><strong>{esc(self.online_status())}</strong></span>"
                   if self.setting("present_online_db") else "")
                + "</div>"
                "<div class='row' style='margin-top:12px;gap:8px;flex-wrap:wrap'>"
                "<a class='button' href='/present/show' target='_blank'>Open the presenter screen</a>"
                + ("<form method='post' action='/present/close'><button class='secondary'>Stop taking answers</button></form>" if poll["open"] else "")
                + ("<form method='post' action='/present/clear' onsubmit=\"return confirm('Clear the answers so far?')\">"
                   "<button class='secondary'>Clear the answers</button></form>" if people else "")
                + "</div></section>")
        no_phone = ("" if phones else "<p class='bad'>No phone has been added yet. Set one up under Phones and radio first.</p>")
        form = (
            "<form method='post' action='/present' class='panel'>"
            "<h2 style='margin-top:0'>The questions</h2>"
            f"<label for='pt'>Title</label><input id='pt' name='title' maxlength='{TITLE_CHARS}' value='{esc(title)}'>"
            "<label for='pq'>Questions, one a line</label>"
            f"<textarea id='pq' name='questions' rows='7' style='width:100%;font-family:inherit'>{esc(text)}</textarea>"
            f"<p class='small' style='margin:4px 0 12px'>Add choices after the question, each after a <strong>|</strong>: "
            f"<code>Would you use it? | Yes | No</code>. A question with no choices is answered in words. "
            f"Up to {MAX_QUESTIONS} questions; keep them short, they travel by radio.</p>"
            f"<label for='pp'>The village phone that takes the answers</label><select id='pp' name='phone'>{options}</select>"
            "<h2>How people join</h2>"
            "<p class='small' style='margin-top:0'>Shown as QR codes on the presenter screen. The MeshLearn app on the phone "
            "shows its address under <strong>How students join</strong>; the hotspot's name and password are in Android's "
            "hotspot settings.</p>"
            "<div class='cols' style='gap:12px'>"
            f"<div style='flex:1 1 180px'><label for='pw'>Hotspot name</label><input id='pw' name='wifi' value='{esc(self.setting('present_wifi'))}'></div>"
            f"<div style='flex:1 1 180px'><label for='pk'>Hotspot password</label><input id='pk' name='password' value='{esc(self.setting('present_password'))}'></div>"
            f"<div style='flex:1 1 180px'><label for='pa'>Phone address</label><input id='pa' name='address' placeholder='192.168.43.1:8080' value='{esc(address)}'></div>"
            "</div>"
            + self._online_fields() +
            f"<button class='big' style='margin-top:12px'{'' if phones else ' disabled'}>Send to the phone by radio</button>"
            "</form>")
        body = self.phone_tabs("present") + no_phone + status + form
        return Response(self._page("Phones and radio", body, current="phones",
                                   sub="Live questions: let an audience try MeshLearn for themselves"))

    def online_status(self) -> str:
        s = self._online_state
        if not self.setting("present_online_db"):
            return "Not set up"
        if not s["at"]:
            return "Connecting…"
        if s["ok"]:
            return "Connected: the questions are on the page"
        return f"Can't reach the database yet ({s['error']}). Check the laptop's internet and that the rules are pasted in."

    def _online_fields(self) -> str:
        db = self.setting("present_online_db")
        page = self.setting("present_online_page") or DEFAULT_ONLINE_PAGE
        rules = online_rules(self.online_key())
        link = online_url(page, db)
        return (
            "<h2>Answer from anywhere (optional)</h2>"
            "<p class='small' style='margin-top:0'>For people who aren't in the room. They answer on a public web page; "
            "a free Firebase database passes their answers to this laptop over the internet, and they join the same results. "
            "Leave the database empty to use the radio only.</p>"
            "<div class='cols' style='gap:12px'>"
            f"<div style='flex:2 1 260px'><label for='od'>Firebase database address</label><input id='od' name='online_db' "
            f"placeholder='https://meshlearn-live-default-rtdb.firebaseio.com' value='{esc(db)}'></div>"
            f"<div style='flex:2 1 260px'><label for='op'>Public page</label><input id='op' name='online_page' value='{esc(page)}'></div>"
            "</div>"
            + (f"<p class='small'>Link for people online: <a href='{esc(link)}' target='_blank'>{esc(link)}</a></p>" if link else "")
            + "<details style='margin:8px 0'><summary>Set up the database (once, about 5 minutes)</summary><ol class='small'>"
            "<li>At <strong>console.firebase.google.com</strong>, create a project (Google Analytics isn't needed).</li>"
            "<li>Build, then <strong>Realtime Database</strong>, then <strong>Create database</strong>; start in <strong>locked mode</strong>.</li>"
            "<li>Open its <strong>Rules</strong> tab, replace everything with the rules below, and press <strong>Publish</strong>. "
            "They let only this laptop change the questions and let visitors add their answers. Anyone can read the answers, "
            "as anyone in the room can see them on the big screen.</li>"
            "<li>Copy the database address from the top of the <strong>Data</strong> tab into the box above.</li></ol>"
            f"<textarea readonly rows='12' style='width:100%;font-family:monospace;font-size:12px' aria-label='Database rules'>{esc(rules)}</textarea>"
            "</details>")

    def reported_address(self, phone: str) -> str:
        """The address the phone gave in its last hello: Android picks a new hotspot address now and then."""
        row = self.db.one("SELECT info FROM phones WHERE node_id = ?", (phone,)) if phone else None
        try:
            return str(json.loads(row["info"]).get("w") or "") if row and row["info"] else ""
        except ValueError:
            return ""

    def present_send(self, req: Request) -> Response:
        phone = req.form.get("phone", "")
        questions = parse_questions(req.form.get("questions", ""))
        title = req.form.get("title", "").strip()[:TITLE_CHARS] or DEFAULT_TITLE
        for key, field in (("present_wifi", "wifi"), ("present_password", "password"), ("present_address", "address")):
            self.set_setting(key, req.form.get(field, "").strip()[:80])
        if "online_db" in req.form:
            self.set_setting("present_online_db", online_db(req.form.get("online_db", "")))
            self.set_setting("present_online_page", req.form.get("online_page", "").strip()[:300])
            if self.setting("present_online_db"):
                self.online_start()
        if questions and self.db.one("SELECT 1 FROM phones WHERE node_id = ?", (phone,)):
            self.send_poll(phone, title, questions)
        return redirect("/present")

    def present_close(self, req: Request) -> Response:
        poll = self.current_poll()
        if poll and poll["open"]:
            self.messenger.drop_pending(poll["phone"], protocol.POLL)
            self.messenger.send(poll["phone"], protocol.POLL, {"i": poll["id"], "on": 0})
            self.db.execute("UPDATE polls SET open = 0 WHERE id = ?", (poll["id"],))
        return redirect("/present")

    def present_clear(self, req: Request) -> Response:
        poll = self.current_poll()
        if poll:
            self.db.execute("DELETE FROM poll_answers WHERE poll_id = ?", (poll["id"],))
            self.db.execute("DELETE FROM poll_batches WHERE poll_id = ?", (poll["id"],))
            self.set_setting("present_online_after", str(time.time()))
        return redirect("/present")

    # -- the presenter screen ---------------------------------------------------------------

    def present_data(self) -> dict:
        poll = self.current_poll()
        address = (self.reported_address(poll["phone"]) if poll else "") or self.setting("present_address").strip()
        url = (address if address.startswith("http") else f"http://{address}") + "/live" if address else ""
        wifi = self.setting("present_wifi").strip()
        out: dict = {"poll": None, "wifi": wifi, "wifi_qr": wifi_qr(wifi, self.setting("present_password").strip()) if wifi else "",
                     "url": url, "now": time.time(),
                     "online_url": online_url(self.setting("present_online_page"), self.setting("present_online_db"))}
        if not poll:
            return out
        answers = [(a["name"], json.loads(a["answers"])) for a in
                   self.db.all("SELECT name, answers FROM poll_answers WHERE poll_id = ? ORDER BY received DESC", (poll["id"],))]
        questions = []
        for n, q in enumerate(poll["questions"]):
            given = [(name, a[n]) for name, a in answers if n < len(a) and a[n] is not None]
            item: dict = {"p": q["p"], "o": q.get("o", [])}
            if item["o"]:
                counts = [0] * len(item["o"])
                for _name, value in given:
                    if isinstance(value, int) and 0 <= value < len(counts):
                        counts[value] += 1
                item["counts"] = counts
            else:
                item["words"] = [{"n": name, "t": value} for name, value in given if isinstance(value, str)][:40]
            questions.append(item)
        batches = [dict(b) for b in self.db.all("SELECT received, people, packets, rssi, snr FROM poll_batches WHERE poll_id = ? "
                                                  "ORDER BY received DESC LIMIT 50", (poll["id"],))]
        totals = self.db.one("SELECT COUNT(*) AS n, COALESCE(SUM(packets), 0) AS p FROM poll_batches WHERE poll_id = ?", (poll["id"],))
        out["poll"] = {"id": poll["id"], "title": poll["title"], "open": bool(poll["open"]),
                       "delivered": self.messenger.message_status(poll["msg_id"]) == "acked",
                       "phone": self._phone_names().get(poll["phone"], poll["phone"]), "questions": questions}
        out["people"] = len(answers)
        online = self.db.one("SELECT COUNT(*) AS n, MAX(received) AS last FROM poll_answers WHERE poll_id = ? AND phone = ?",
                             (poll["id"], ONLINE))
        out["online"], out["online_last"] = online["n"], online["last"] or 0
        out["messages"], out["packets"] = totals["n"], totals["p"]
        out["batches"] = batches[:6]
        return out

    def present_show(self, req: Request) -> Response:
        return Response(PRESENT_HTML)


PRESENT_HTML = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>MeshLearn · live questions</title>
<style>
:root{--ink:#1d2433;--muted:#5d6779;--line:#e3e7ee;--soft:#f4f6fa;--brand:#1f6f5c;--brand2:#2f9b7f;--warm:#e8a33d;--card:#fff}
*{box-sizing:border-box}html,body{margin:0;height:100%}
body{font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;color:var(--ink);background:var(--soft);display:flex;flex-direction:column}
header{display:flex;align-items:center;justify-content:space-between;padding:18px 32px;background:var(--brand);color:#fff}
header h1{margin:0;font-size:clamp(20px,2.4vw,34px);font-weight:700}
header .live{font-size:clamp(14px,1.3vw,19px);opacity:.9}
.dot{display:inline-block;width:12px;height:12px;border-radius:50%;background:#7fe0b8;margin-right:8px;animation:blink 2s infinite}
@keyframes blink{50%{opacity:.35}}
main{flex:1;display:grid;grid-template-columns:minmax(260px,30%) 1fr;gap:28px;padding:28px 32px;min-height:0}
.join{background:var(--card);border-radius:18px;padding:22px;display:flex;flex-direction:column;gap:18px;box-shadow:0 1px 3px rgba(0,0,0,.06)}
.join h2{margin:0;font-size:clamp(18px,1.7vw,26px)}
.step{display:flex;gap:14px;align-items:center}
.step .n{flex:none;width:34px;height:34px;border-radius:50%;background:var(--brand);color:#fff;display:grid;place-items:center;font-weight:700}
.qr{width:min(100%,15vw,30vh);aspect-ratio:1;margin:0 auto}.qr svg{width:100%;height:100%}
.local{display:flex;flex-direction:column;gap:18px}
.join.three{gap:12px;overflow:hidden}
.join.three .local{display:grid;grid-template-columns:1fr 1fr;gap:12px}
.join.three .step{flex-direction:column;align-items:flex-start;gap:6px;min-height:4.2em;font-size:clamp(13px,1vw,16px)}
.join.three .step .n{width:28px;height:28px}
.join.three .qr{width:min(100%,21vh)}
.join.three h2{font-size:clamp(16px,1.4vw,22px)}
.join.three #noweb{margin:0}
.join.three .cap{font-size:clamp(11px,.9vw,15px)}
.away{border-top:1px solid var(--line);padding-top:12px;display:grid;grid-template-columns:auto 1fr;gap:6px 14px;align-items:center}
.away .step{grid-column:1/-1;min-height:0!important;flex-direction:row!important;align-items:center!important}
.away .qr{width:min(18vh,8vw)!important;margin:0}
.away .cap{text-align:left;font-weight:500}
.cap{text-align:center;font-size:clamp(14px,1.3vw,20px);font-weight:600;word-break:break-all}
.small{color:var(--muted);font-size:clamp(12px,1vw,15px)}
.stage{background:var(--card);border-radius:18px;padding:26px 30px;display:flex;flex-direction:column;min-height:0;box-shadow:0 1px 3px rgba(0,0,0,.06)}
.qnum{color:var(--muted);font-size:clamp(14px,1.2vw,18px);display:flex;justify-content:space-between;align-items:center}
.qnum button{font:inherit;border:1px solid var(--line);background:#fff;border-radius:10px;padding:6px 14px;cursor:pointer}
.prompt{font-size:clamp(24px,2.8vw,46px);font-weight:700;margin:10px 0 22px;line-height:1.15}
.bars{display:flex;flex-direction:column;gap:16px}
.bar .lab{display:flex;justify-content:space-between;font-size:clamp(16px,1.6vw,26px);margin-bottom:6px}
.bar .lab b{font-variant-numeric:tabular-nums}
.track{height:clamp(22px,3.2vh,40px);background:var(--soft);border-radius:10px;overflow:hidden}
.fill{height:100%;width:0;background:linear-gradient(90deg,var(--brand),var(--brand2));border-radius:10px;transition:width .8s cubic-bezier(.2,.8,.2,1)}
.words{display:flex;flex-wrap:wrap;gap:12px;align-content:flex-start;overflow:hidden}
.word{background:var(--soft);border-radius:14px;padding:12px 16px;font-size:clamp(16px,1.5vw,24px);max-width:100%;animation:pop .5s}
.word small{display:block;color:var(--muted);font-size:.65em;margin-top:2px}
@keyframes pop{from{transform:scale(.85);opacity:0}}
.empty{color:var(--muted);font-size:clamp(16px,1.5vw,24px)}
footer{display:grid;grid-template-columns:auto 1fr;gap:24px;align-items:center;padding:14px 32px 20px}
.path{display:flex;align-items:center;gap:10px;font-size:clamp(12px,1vw,15px);color:var(--muted)}
.node{background:#fff;border:1px solid var(--line);border-radius:12px;padding:8px 12px;text-align:center;white-space:nowrap}
.node b{display:block;color:var(--ink);font-size:clamp(13px,1.1vw,16px)}
.wire{position:relative;width:clamp(50px,7vw,120px);height:3px;background:repeating-linear-gradient(90deg,var(--brand2) 0 8px,transparent 8px 14px)}
.pkt{position:absolute;top:-6px;left:0;width:15px;height:15px;border-radius:50%;background:var(--warm);opacity:0}
.pkt.go{animation:fly 1.4s ease-in-out}
@keyframes fly{0%{left:0;opacity:1}90%{opacity:1}100%{left:calc(100% - 15px);opacity:0}}
.stats{display:flex;flex-wrap:wrap;gap:10px 26px;justify-content:flex-end;font-size:clamp(13px,1.15vw,18px)}
.stats b{font-size:1.25em;font-variant-numeric:tabular-nums}
.toast{position:fixed;left:50%;top:90px;transform:translateX(-50%);background:var(--warm);color:#1d2433;font-weight:700;
 padding:12px 22px;border-radius:999px;font-size:clamp(15px,1.4vw,22px);opacity:0;transition:opacity .4s;pointer-events:none}
.toast.on{opacity:1}
.warn{background:#fff4dc;border-radius:12px;padding:10px 14px}
@media (max-width:800px){main{grid-template-columns:1fr}.qr{width:min(60vw,260px)}footer{grid-template-columns:1fr}.stats{justify-content:flex-start}}
</style></head><body>
<header><h1 id="title">Live questions</h1><div class="live"><span class="dot"></span><span id="state">Waiting for answers</span></div></header>
<main>
 <section class="join" aria-label="How to join">
  <h2>Answer on your phone</h2>
  <div class="local">
  <div><div class="step"><span class="n">1</span><span>Join the village phone's Wi-Fi</span></div>
   <div class="qr" id="qr-wifi"></div><div class="cap" id="cap-wifi"></div></div>
  <div><div class="step"><span class="n">2</span><span>Open the questions</span></div>
   <div class="qr" id="qr-url"></div><div class="cap" id="cap-url"></div></div>
  </div>
  <p class="small" id="noweb">No internet needed: your answers go from the phone to this laptop by long-range radio.</p>
  <div class="away" id="away" hidden><div class="step"><span class="n" aria-hidden="true">🌍</span><span>Not in the room? Answer online</span></div>
   <div class="qr" id="qr-online"></div><div class="cap" id="cap-online"></div></div>
 </section>
 <section class="stage" aria-live="polite">
  <div class="qnum"><button type="button" id="prev" aria-label="Previous question">&larr;</button>
   <span id="qn"></span><button type="button" id="next" aria-label="Next question">&rarr;</button></div>
  <div class="prompt" id="prompt"></div>
  <div id="body"></div>
 </section>
</main>
<footer>
 <div class="path" aria-label="The path answers take">
  <div class="node"><b>Your phones</b>Wi-Fi</div><div class="wire"></div>
  <div class="node"><b id="vphone">Village phone</b>gathers answers</div><div class="wire" id="radio"><span class="pkt" id="pkt"></span></div>
  <div class="node"><b>This laptop</b>LoRa radio</div>
 </div>
 <div class="stats" id="stats"></div>
</footer>
<div class="toast" id="toast"></div>
<script src="/site/vendor/qrcode_generator/qrcode.js"></script>
<script>
(function(){
var idx=0,data=null,lastMessages=-1,lastOnline=-1,lastKey='';
function el(t,c,txt){var e=document.createElement(t);if(c)e.className=c;if(txt!=null)e.textContent=txt;return e;}
function qr(id,text){var box=document.getElementById(id);if(!text){box.innerHTML='';return;}
 if(box.getAttribute('data-for')===text)return;var q=qrcode(0,'M');q.addData(text);q.make();
 box.innerHTML=q.createSvgTag({cellSize:6,margin:8,scalable:true});box.setAttribute('data-for',text);}
function ago(s){s=Math.max(0,Math.round(s));return s<60?s+' s ago':Math.round(s/60)+' min ago';}
function toast(text){var t=document.getElementById('toast');t.textContent=text;t.className='toast on';
 setTimeout(function(){t.className='toast';},2600);}
function fly(){var p=document.getElementById('pkt');p.className='pkt';void p.offsetWidth;p.className='pkt go';}
function draw(){
 if(!data)return;var poll=data.poll;
 document.getElementById('cap-wifi').textContent=data.wifi||'Set the hotspot name on the hub';
 document.getElementById('cap-url').textContent=data.url?data.url.replace(/^http:\\/\\//,''):'Set the phone address on the hub';
 qr('qr-wifi',data.wifi_qr);qr('qr-url',data.url);
 var away=!!data.online_url;document.getElementById('away').hidden=!away;
 document.querySelector('.join').className='join'+(away?' three':'');
 document.getElementById('noweb').textContent=away?'In the room there is no internet: answers reach this laptop by long-range radio.':
  'No internet needed: your answers go from the phone to this laptop by long-range radio.';
 if(away){qr('qr-online',data.online_url);document.getElementById('cap-online').textContent=data.online_url.replace(/^https:\\/\\//,'').replace(/\\?.*$/,'');}
 var stats=document.getElementById('stats');stats.innerHTML='';
 if(!poll){document.getElementById('prompt').textContent='No questions yet';document.getElementById('qn').textContent='';
  document.getElementById('body').innerHTML='';var p=el('p','empty','Send questions from the hub: Phones and radio, Live questions.');
  document.getElementById('body').appendChild(p);return;}
 document.getElementById('title').textContent=poll.title;document.title=poll.title+' · MeshLearn';
 document.getElementById('vphone').textContent=poll.phone;
 document.getElementById('state').textContent=!poll.open?'Answers closed':poll.delivered?'Taking answers':'Sending the questions by radio…';
 var qs=poll.questions;if(idx>=qs.length)idx=qs.length-1;if(idx<0)idx=0;var q=qs[idx];
 document.getElementById('qn').textContent='Question '+(idx+1)+' of '+qs.length;
 var key=poll.id+':'+idx;var fresh=key!==lastKey;lastKey=key;
 document.getElementById('prompt').textContent=q.p;
 var body=document.getElementById('body');
 if(q.o.length){
  var total=q.counts.reduce(function(a,b){return a+b;},0);
  if(fresh||!body.querySelector('.bars')){body.innerHTML='';var bars=el('div','bars');
   q.o.forEach(function(o){var b=el('div','bar'),lab=el('div','lab');lab.appendChild(el('span',null,o));lab.appendChild(el('b'));
    b.appendChild(lab);var tr=el('div','track');tr.appendChild(el('div','fill'));b.appendChild(tr);bars.appendChild(b);});body.appendChild(bars);}
  var rows=body.querySelectorAll('.bar');
  q.counts.forEach(function(c,i){var pct=total?Math.round(100*c/total):0;rows[i].querySelector('b').textContent=c+(total?'  ·  '+pct+'%':'');
   setTimeout(function(){rows[i].querySelector('.fill').style.width=(total?Math.max(2,100*c/total):0)+'%';},30);});
 }else{
  body.innerHTML='';var words=el('div','words');
  if(!q.words.length)body.appendChild(el('p','empty','Answers appear here as they arrive.'));
  q.words.forEach(function(w){var d=el('div','word',w.t);if(w.n)d.appendChild(el('small',null,w.n));words.appendChild(d);});
  body.appendChild(words);
 }
 function stat(n,label){var s=el('span');s.appendChild(el('b',null,String(n)));s.appendChild(document.createTextNode(' '+label));stats.appendChild(s);}
 stat(data.people,data.people===1?'person answered':'people answered');
 if(data.online_url||data.online)stat(data.online,'online');
 stat(data.messages,data.messages===1?'radio message':'radio messages');
 stat(data.packets,data.packets===1?'radio packet':'radio packets');
 var b=data.batches[0];
 if(b){var s=el('span',null,'last one '+ago(data.now-b.received)+(b.rssi!=null?' · signal '+b.rssi+' dBm':'')+(b.snr!=null?' · SNR '+b.snr.toFixed(1)+' dB':''));stats.appendChild(s);}
}
function load(){
 fetch('/api/present',{cache:'no-store'}).then(function(r){return r.json();}).then(function(d){
  var before=lastMessages;data=d;
  if(d.poll&&before>=0&&d.messages>before){var b=d.batches[0];fly();
   toast((b&&b.people?b.people+(b.people===1?' answer':' answers'):'Answers')+' just arrived by radio');}
  if(d.poll&&lastOnline>=0&&d.online_last>lastOnline)toast('An answer just arrived online');
  lastOnline=d.poll?d.online_last:-1;
  lastMessages=d.poll?d.messages:-1;draw();
 }).catch(function(){}).then(function(){setTimeout(load,2000);});
}
document.getElementById('prev').onclick=function(){idx--;draw();};
document.getElementById('next').onclick=function(){idx++;draw();};
document.addEventListener('keydown',function(e){if(e.key==='ArrowRight'||e.key===' '||e.key==='PageDown'){idx++;draw();}
 if(e.key==='ArrowLeft'||e.key==='PageUp'){idx--;draw();}});
load();
})();
</script></body></html>"""
