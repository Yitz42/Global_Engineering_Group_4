"""The teacher's readings: short texts written on the hub that reach every phone's library by radio. A story, a notice,
the words of a song, notes for a lesson. A page of text is a handful of radio packets, so this is how the library
changes between memory card visits. Books and videos still go by memory card or Wi-Fi.

Phones say which readings they hold whenever they check in, and the hub sends what is new or changed, and takes away
what the teacher deleted. Course packs (Wi-Fi and memory card) carry them too.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from typing import Dict, List, Optional
from urllib.parse import urlencode

from . import assignments as asg
from . import protocol
from .web import Request, Response, esc, json_response, redirect

MAX_TITLE = 80
MAX_TEXT = 3000    # about a page; usually 6 to 12 radio packets


def clean_reading(title: str, text: str) -> dict:
    title = " ".join(str(title or "").split())[:MAX_TITLE]
    lines = [line.rstrip() for line in str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()[:MAX_TEXT]
    if not title:
        raise ValueError("Give the reading a title.")
    if not text:
        raise ValueError("Write the reading first.")
    return {"T": title, "x": text}


class HubShelf:
    """Mixed into Hub."""

    def _shelf_routes(self) -> None:
        app = self.app
        app.add_route("GET", "/library/readings/new", self.reading_page)
        app.add_route("GET", "/library/readings/<sid>", self.reading_page)
        app.add_route("POST", "/library/readings/save", self.reading_save)
        app.add_route("POST", "/library/readings/delete", self.reading_delete)
        app.add_route("POST", "/api/readings/size", self.reading_size)

    # -- data -----------------------------------------------------------------------------

    def readings(self, with_gone: bool = False) -> List[dict]:
        rows = self.db.all("SELECT * FROM shelf" + ("" if with_gone else " WHERE gone = 0") + " ORDER BY updated DESC")
        return [dict(r) for r in rows]

    def packed_reading(self, row) -> dict:
        return {"i": row["id"], "T": row["title"], "x": row["text"], "v": row["version"]}

    def shelf_pack(self) -> List[dict]:
        return [self.packed_reading(r) for r in self.readings()]

    def save_reading(self, title: str, text: str, sid: str = "") -> dict:
        item = clean_reading(title, text)
        old = self.db.one("SELECT * FROM shelf WHERE id = ?", (sid,)) if sid else None
        sid = old["id"] if old else asg.new_id("l")
        version = hashlib.sha256(json.dumps(item, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:8]
        if old and old["version"] == version and not old["gone"]:
            return dict(old)
        self.db.execute("INSERT OR REPLACE INTO shelf (id, title, text, version, updated, gone) VALUES (?, ?, ?, ?, ?, 0)",
                        (sid, item["T"], item["x"], version, time.time()))
        row = self.db.one("SELECT * FROM shelf WHERE id = ?", (sid,))
        for phone in self._shelf_phones():
            self._send_reading(phone, row)
        return dict(row)

    def delete_reading(self, sid: str) -> None:
        row = self.db.one("SELECT * FROM shelf WHERE id = ? AND gone = 0", (sid,))
        if not row:
            return
        self.db.execute("UPDATE shelf SET gone = 1, updated = ? WHERE id = ?", (time.time(), sid))
        for r in self.db.all("SELECT node_id FROM shelf_held WHERE sid = ? AND version != ''", (sid,)):
            self._take_reading(r["node_id"], sid)

    def _shelf_phones(self) -> List[str]:
        return [r["node_id"] for r in self.db.all("SELECT node_id FROM phones")]

    def _send_reading(self, node_id: str, row) -> None:
        msg_id = self.messenger.send(node_id, protocol.SHELF, self.packed_reading(row))
        self.db.execute("INSERT OR REPLACE INTO shelf_held (node_id, sid, version, msg_id) VALUES (?, ?, ?, ?)",
                        (node_id, row["id"], row["version"], msg_id))

    def _take_reading(self, node_id: str, sid: str) -> None:
        msg_id = self.messenger.send(node_id, protocol.SHELF, {"i": sid, "del": 1})
        self.db.execute("INSERT OR REPLACE INTO shelf_held (node_id, sid, version, msg_id) VALUES (?, ?, '', ?)", (node_id, sid, msg_id))

    def shelf_check_in(self, node_id: str, held: Dict[str, str]) -> None:
        """A phone said which readings it holds: send what it lacks, take away what is deleted."""
        held = {str(k)[:20]: str(v)[:16] for k, v in list(held.items())[:200]}
        current = {r["id"]: r for r in self.readings()}
        for sid, row in current.items():
            if held.get(sid) != row["version"]:
                sent = self.db.one("SELECT version, msg_id FROM shelf_held WHERE node_id = ? AND sid = ?", (node_id, sid))
                if sent and sent["version"] == row["version"] and self.messenger.message_status(sent["msg_id"]) == "pending":
                    continue   # already on its way
                self._send_reading(node_id, row)
        for sid in held:
            if sid not in current:
                self._take_reading(node_id, sid)
        for sid, version in held.items():
            if sid in current:
                self.db.execute("INSERT OR REPLACE INTO shelf_held (node_id, sid, version, msg_id) VALUES (?, ?, ?, NULL)",
                                (node_id, sid, version))

    def shelf_copied(self, node_id: str) -> None:
        """A phone took the readings with a course pack (Wi-Fi)."""
        for r in self.readings():
            self.db.execute("INSERT OR REPLACE INTO shelf_held (node_id, sid, version, msg_id) VALUES (?, ?, ?, NULL)",
                            (node_id, r["id"], r["version"]))

    def reading_frames(self, title: str, text: str) -> int:
        try:
            item = clean_reading(title, text)
        except ValueError:
            return 0
        return protocol.frame_count(protocol.SHELF, dict(item, i="l-0000000000", v="00000000"))

    # -- pages -----------------------------------------------------------------------------

    def shelf_panel(self) -> str:
        """For the Library page."""
        items = self.readings()
        phones = len(self._shelf_phones())
        rows = ""
        for r in items:
            have = self.db.one("SELECT COUNT(*) AS n FROM shelf_held WHERE sid = ? AND version = ?", (r["id"], r["version"]))["n"]
            rows += (f"<a href='/library/readings/{esc(r['id'])}'><span class='grow'><strong>{esc(r['title'])}</strong>"
                     f"<span class='small'>On {have} of {phones} phone{'' if phones == 1 else 's'}</span></span></a>")
        return ("<section class='panel'><h2>Your readings, by radio</h2>"
                "<p class='small'>A story, a notice or notes for a lesson, up to a page. It reaches every phone's library by radio, "
                "under “From your teacher”.</p>"
                + (f"<div class='list'>{rows}</div>" if rows else "")
                + "<a class='button secondary wide' href='/library/readings/new'>Write a reading</a></section>")

    def reading_page(self, req: Request) -> Response:
        sid = req.params.get("sid", "")
        row = self.db.one("SELECT * FROM shelf WHERE id = ? AND gone = 0", (sid,)) if sid else None
        if sid and not row:
            return redirect("/library")
        title, text = (row["title"], row["text"]) if row else ("", "")
        msg = f"<div class='notice{' warn' if req.query.get('warn') else ''}' role='status'>{esc(req.query['msg'])}</div>" if req.query.get("msg") else ""
        title = req.query.get("title", title)
        status = ""
        if row:
            held = {r["node_id"]: r for r in self.db.all("SELECT * FROM shelf_held WHERE sid = ?", (sid,))}
            names = self._phone_names()
            lines = ""
            for node, name in names.items():
                h = held.get(node)
                if h and h["version"] == row["version"]:
                    state = "Has it" if not h["msg_id"] or self.messenger.message_status(h["msg_id"]) == "acked" else "Sending by radio"
                else:
                    state = "Gets it when it next checks in"
                lines += f"<div><span class='grow'><strong>{esc(name)}</strong></span><span class='small'>{state}</span></div>"
            status = f"<h2>Phones</h2><div class='list'>{lines}</div>" if lines else "<p class='small'>No phones yet.</p>"
        form = (f"<form method='post' action='/library/readings/save' class='panel'><input type='hidden' name='sid' value='{esc(sid)}'>"
                f"<label for='rt'>Title</label><input type='text' id='rt' name='title' maxlength='{MAX_TITLE}' value='{esc(title)}' required>"
                f"<label for='rx'>The reading</label><textarea id='rx' name='text' rows='14' maxlength='{MAX_TEXT}' required>{esc(text)}</textarea>"
                "<p class='small'>Leave an empty line between paragraphs. A line starting with # is a heading.</p>"
                f"<p class='small' id='rsize' aria-live='polite'></p><span class='sizebar' id='rbar'><span></span></span>"
                "<button>Save and send</button></form>"
                "<script>(()=>{const t=document.getElementById('rt'),x=document.getElementById('rx'),s=document.getElementById('rsize'),"
                "b=document.querySelector('#rbar span');let timer;async function size(){const r=await fetch('/api/readings/size',{method:'POST',"
                "headers:{'Content-Type':'application/json'},body:JSON.stringify({title:t.value,text:x.value})}).catch(()=>null);if(!r||!r.ok)return;"
                f"const j=await r.json();s.textContent=j.frames?`About ${{j.frames}} radio packet${{j.frames==1?'':'s'}} for each phone · ${{x.value.length}} of {MAX_TEXT} letters`:'';"
                "b.style.width=Math.min(100,j.frames/24*100)+'%';b.parentElement.className='sizebar'+(j.frames>16?' big':j.frames>8?' mid':'')}"
                "function later(){clearTimeout(timer);timer=setTimeout(size,400)}t.oninput=x.oninput=later;size()})()</script>")
        delete = ""
        if row:
            delete = (f"<form method='post' action='/library/readings/delete' onsubmit=\"return confirm('Take this reading off every phone?')\">"
                      f"<input type='hidden' name='sid' value='{esc(sid)}'><button class='secondary'>Delete from every phone</button></form>")
        body = msg + f"<div class='cols'><div class='col wide'>{form}</div><aside class='col'>{status}{delete}</aside></div>"
        return Response(self._page("Edit reading" if row else "New reading", body, current="library",
                                   sub="Goes to every phone's library by radio"))

    def reading_save(self, req: Request) -> Response:
        try:
            row = self.save_reading(req.form.get("title", ""), req.form.get("text", ""), req.form.get("sid", ""))
        except ValueError as exc:
            back = "/library/readings/" + req.form["sid"] if req.form.get("sid") else "/library/readings/new"
            return redirect(back + "?" + urlencode({"msg": str(exc), "warn": 1}))
        return redirect(f"/library/readings/{row['id']}?" + urlencode({"msg": "Saved. Phones get it by radio, or with their next lessons."}))

    def reading_delete(self, req: Request) -> Response:
        self.delete_reading(req.form.get("sid", ""))
        return redirect("/library?" + urlencode({"msg": "Deleted. Phones take it out of their library when the radio reaches them."}))

    def reading_size(self, req: Request) -> Response:
        try:
            data = req.json() or {}
        except ValueError:
            data = {}
        return json_response({"frames": self.reading_frames(str(data.get("title", "")), str(data.get("text", "")))})
