"""Live questions on the phone (hubpresent.py has the whole story; android Live.kt is the same for the app).

People who join this phone's hotspot answer on /live, with no sign-in. Their answers wait here a few seconds so
everyone's go to the hub together, in one radio message, and each person sees theirs travel: saved here, on its way
by radio, on the presenter's screen.
"""

from __future__ import annotations

import json
import re
import secrets
import time
from typing import Optional

from . import protocol
from .hubpresent import ANSWER_CHARS, MAX_PEOPLE, NAME_CHARS, TITLE_CHARS, clean_answers, clean_questions
from .web import Request, Response, esc, json_response, redirect

LIVE_BATCH_S = 8.0   # how long answers wait for others before going by radio together
COOKIE = "live"
_ID = re.compile(r"^[A-Za-z0-9]{1,12}$")
_TOKEN = re.compile(r"^[A-Za-z0-9]{4,16}$")

LIVE_JS = """(function(){var box=document.getElementById('track');var poll=document.body.getAttribute('data-poll')||'';
var on=document.body.getAttribute('data-on')||'';
document.querySelectorAll('.option input').forEach(function(i){i.addEventListener('change',function(){
 document.querySelectorAll('input[name="'+i.name+'"]').forEach(function(o){o.parentNode.classList.toggle('on',o.checked);});});});
function tick(){fetch('/api/live',{cache:'no-store'}).then(function(r){return r.json();}).then(function(d){
 if(d.poll!==poll||String(d.on)!==on){location.href='/live';return;}
 if(box){var steps=box.querySelectorAll('li');var n={saved:1,sent:2,arrived:3}[d.state]||0;
  steps.forEach(function(s,i){s.className=i<n?'done':i===n?'now':'';});
  var w=document.getElementById('wait');if(w){w.hidden=!(d.state==='saved'&&d['in']!=null);
   w.textContent=(w.getAttribute('data-t')||'').replace('{n}',Math.ceil(d['in']||0));}}
}).catch(function(){}).then(function(){setTimeout(tick,2000);});}
setTimeout(tick,1500);})();"""

LIVE_CSS = """.track{list-style:none;padding:0;margin:16px 0}.track li{display:flex;gap:12px;align-items:center;padding:10px 0;color:var(--muted)}
.track li::before{content:'';flex:none;width:22px;height:22px;border-radius:50%;border:2px solid var(--line);box-sizing:border-box}
.track li.done{color:var(--ink)}.track li.done::before{background:var(--accent);border-color:var(--accent)}
.track li.now{color:var(--ink);font-weight:600}.track li.now::before{border-color:var(--accent);animation:livepulse 1.2s infinite}
@keyframes livepulse{50%{box-shadow:0 0 0 6px rgba(0,0,0,.08)}}.livehow{color:var(--muted);font-size:15px}"""


class PhoneLive:
    """Mixed into Phone."""

    def _live_routes(self) -> None:
        self.app.add_route("GET", "/live", self.live_page)
        self.app.add_route("POST", "/live", self.live_submit)
        self.app.add_route("GET", "/api/live", lambda req: json_response(self.live_status(self._live_token(req))))

    # -- the questions and the answers ----------------------------------------------------

    def live_poll(self) -> Optional[dict]:
        row = self.db.one("SELECT value FROM settings WHERE key = 'live_poll'")
        return json.loads(row["value"]) if row else None

    def on_poll(self, p: dict) -> None:
        poll_id = str(p.get("i") or "")
        if not _ID.match(poll_id):
            return
        if p.get("on"):
            questions = clean_questions(p.get("q"))
            if not questions:
                return
            poll = {"i": poll_id, "T": str(p.get("T") or "")[:TITLE_CHARS], "q": questions, "on": True}
        else:
            poll = self.live_poll()
            if not poll or poll["i"] != poll_id:
                return
            poll["on"] = False
        self.db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('live_poll', ?)", (json.dumps(poll, ensure_ascii=False),))

    def live_answer(self, token: str, name: str, answers: list) -> None:
        poll = self.live_poll()
        if not poll:
            return
        self.db.execute("INSERT OR REPLACE INTO live_out (token, poll, name, answers, at, msg_id) VALUES (?, ?, ?, ?, ?, NULL)",
                        (token, poll["i"], name, json.dumps(answers, ensure_ascii=False), time.time()))
        if self.db.one("SELECT COUNT(*) AS n FROM live_out WHERE msg_id IS NULL")["n"] >= MAX_PEOPLE:
            self._flush.set()

    def flush_live(self, force: bool = False) -> Optional[int]:
        """Everyone's answers from the last few seconds, as one radio message for each set of questions."""
        rows = self.db.all("SELECT * FROM live_out WHERE msg_id IS NULL ORDER BY at LIMIT ?", (MAX_PEOPLE,))
        if not rows or (not force and len(rows) < MAX_PEOPLE and time.time() - rows[0]["at"] < LIVE_BATCH_S):
            return None
        msg_id = None
        for poll_id in dict.fromkeys(r["poll"] for r in rows):
            mine = [r for r in rows if r["poll"] == poll_id]
            msg_id = self.messenger.send(self.hub_id, protocol.VOTES, {"i": poll_id, "r": [
                {"k": r["token"], **({"n": r["name"]} if r["name"] else {}), "a": json.loads(r["answers"])} for r in mine]})
            for r in mine:
                self.db.execute("UPDATE live_out SET msg_id = ? WHERE token = ? AND at = ?", (msg_id, r["token"], r["at"]))
        return msg_id

    def live_status(self, token: str) -> dict:
        poll = self.live_poll()
        out: dict = {"poll": poll["i"] if poll else "", "on": bool(poll and poll["on"]), "state": "none"}
        row = self.db.one("SELECT * FROM live_out WHERE token = ?", (token,)) if token else None
        if not row or not poll or row["poll"] != poll["i"]:
            return out
        if row["msg_id"] is None:
            out.update(state="saved", **{"in": max(0.0, row["at"] + LIVE_BATCH_S - time.time())})
        else:
            out["state"] = "arrived" if self.messenger.message_status(row["msg_id"]) == "acked" else "sent"
        return out

    # -- the page -----------------------------------------------------------------------

    @staticmethod
    def _live_token(req: Request) -> str:
        token = req.cookies.get(COOKIE, "")
        return token if _TOKEN.match(token) else ""

    def live_page(self, req: Request) -> Response:
        w = self.words(req)
        token = self._live_token(req) or secrets.token_hex(5)
        poll = self.live_poll()
        status = self.live_status(token)
        how = f"<p class='livehow'>{esc(w('live.how'))}</p>"
        if not poll or not poll["on"]:
            body = (f"<h1>{esc(poll['T'] if poll else w('live.title'))}</h1><div class='card'><p>"
                    f"{esc(w('live.closed') if poll else w('live.waiting'))}</p></div>{how}")
        elif status["state"] != "none" and not req.query.get("change"):
            steps = "".join(f"<li>{esc(w(k))}</li>" for k in ("live.saved", "live.radio", "live.arrived"))
            body = (f"<h1>{esc(poll['T'])}</h1><div class='card'><p><strong>{esc(w('live.thanks'))}</strong></p>"
                    f"<ol class='track' id='track'>{steps}</ol>"
                    f"<p class='meta' id='wait' hidden data-t='{esc(w('live.radio_in', n='{n}'))}'></p>"
                    f"<p><a href='/live?change=1'>{esc(w('live.change'))}</a></p></div>{how}")
        else:
            mine = self.db.one("SELECT name, answers FROM live_out WHERE token = ? AND poll = ?", (token, poll["i"]))
            before = json.loads(mine["answers"]) if mine else []
            parts = []
            for n, q in enumerate(poll["q"]):
                value = before[n] if n < len(before) else None
                legend = f"<legend>{esc(q['p'])}</legend>"
                if q.get("o"):
                    opts = "".join(
                        f"<label class='option{' on' if value == j else ''}'><input type='radio' name='q{n}' value='{j}'"
                        f"{' checked' if value == j else ''}><span class='ltr' aria-hidden='true'>{chr(65 + j)}</span>"
                        f"<span class='otx'>{esc(o)}</span></label>" for j, o in enumerate(q["o"]))
                    parts.append(f"<fieldset class='q'>{legend}<div class='opts'>{opts}</div></fieldset>")
                else:
                    parts.append(f"<fieldset class='q'>{legend}<label for='q{n}'>{esc(w('live.words'))}</label>"
                                 f"<textarea id='q{n}' name='q{n}' maxlength='{ANSWER_CHARS}' rows='3'>{esc(value or '')}</textarea></fieldset>")
            bad = f"<p class='bad' role='alert'>{esc(w('live.none'))}</p>" if req.query.get("empty") else ""
            body = (f"<h1>{esc(poll['T'])}</h1>{bad}<form method='post' action='/live'>"
                    f"<label for='nm'>{esc(w('live.name'))}</label>"
                    f"<input id='nm' name='name' maxlength='{NAME_CHARS}' autocomplete='given-name' value='{esc(mine['name'] if mine else '')}'>"
                    + "".join(parts) + f"<button class='big'>{esc(w('live.send'))}</button></form>{how}")
        html = self._page(req, w("live.title"), f"<style>{LIVE_CSS}</style>{body}<script>{LIVE_JS}</script>")
        html = html.replace("<body", f"<body data-poll='{esc(status['poll'])}' data-on='{'true' if status['on'] else 'false'}'", 1)
        response = Response(html)
        if token != self._live_token(req):
            response.set_cookie(COOKIE, token)
        return response

    def live_submit(self, req: Request) -> Response:
        poll = self.live_poll()
        token = self._live_token(req)
        if not poll or not poll["on"] or not token:
            return redirect("/live")
        raw = []
        for n, q in enumerate(poll["q"]):
            value = req.form.get(f"q{n}", "")
            raw.append(int(value) if q.get("o") and value.isdigit() else value if not q.get("o") else None)
        answers = clean_answers(poll["q"], raw)
        if all(a is None for a in answers):
            return redirect("/live?change=1&empty=1")
        name = re.sub(r"\s+", " ", req.form.get("name", "")).strip()[:NAME_CHARS]
        self.live_answer(token, name, answers)
        return redirect("/live")
