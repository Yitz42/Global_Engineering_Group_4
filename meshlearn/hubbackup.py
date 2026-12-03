"""Backing up the whole school, and bringing it back: classes, students, assignments, every answer and mark, pictures,
recordings, the library choices and the teachers. A backup is one zip file. The hub keeps one a day by itself (the
last 7), and a teacher can download one or copy it to a memory card. Downloaded Kolibri lessons and books are not in
it: they come from the internet again.

Restoring first saves what is there now, so a restore can be undone.
"""

from __future__ import annotations

import datetime
import io
import json
import logging
import os
import shutil
import sqlite3
import tempfile
import threading
import time
import zipfile
from typing import List, Optional, Tuple
from urllib.parse import urlencode

from . import __version__
from . import hublessons
from . import voices
from .hubteachers import is_local
from .web import Request, Response, esc, json_response, redirect

log = logging.getLogger(__name__)

FORMAT = "meshlearn-hub-backup"
VERSION = 1
KEEP_DAILY = 7
DAILY_S = 24 * 3600
CARD_FOLDER = "MeshLearn-backup"
NOT_RESTORED = {"teacher_sessions"}    # nobody stays signed in across a restore
MAX_UPLOAD = 32 * 1024 * 1024


def _stamp(ts: float) -> str:
    return time.strftime("%Y-%m-%d-%H%M%S", time.localtime(ts))


class HubBackup:
    """Mixed into Hub."""

    def _backup_routes(self) -> None:
        self.data_dir = os.path.dirname(os.path.abspath(self.db_path))
        self.backup_dir = os.path.join(self.data_dir, "backups")
        self._backup_lock = threading.Lock()
        app = self.app
        app.add_route("GET", "/backup", self.backup_page)
        app.add_route("GET", "/backup/download.zip", self.backup_download)
        app.add_route("POST", "/backup/card", self.backup_to_card)
        app.add_route("POST", "/backup/now", self.backup_now)
        app.add_route("POST", "/backup/restore", self.backup_restore)
        app.add_route("POST", "/api/backup/restore", self.backup_upload)
        threading.Thread(target=self._daily_backups, name="daily-backup", daemon=True).start()

    # -- making one ---------------------------------------------------------------------

    def _tables(self) -> List[str]:
        return [r["name"] for r in self.db.all("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")]

    def backup_bytes(self) -> bytes:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "hub.db")
            self.db.copy_to(path)
            con = sqlite3.connect(path)
            try:
                con.execute("DELETE FROM teacher_sessions")
                counts = {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                          for t in ("assignments", "submissions", "students", "courses", "teachers")}
                con.commit()
                con.execute("VACUUM")
            finally:
                con.close()
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("meshlearn-backup.json", json.dumps({
                    "format": FORMAT, "version": VERSION, "made": time.time(), "meshlearn": __version__, "counts": counts}, indent=1))
                zf.write(path, "hub.db")
                catalog = os.path.join(self.data_dir, "catalog.json")
                if os.path.isfile(catalog):
                    zf.write(catalog, "catalog.json")
                for key, f in sorted(voices.folder_files(self.voice_dir).items()):
                    zf.write(f, "voice/" + os.path.basename(f))
            return buf.getvalue()

    def save_backup(self, folder: str, kind: str = "backup") -> str:
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, f"meshlearn-{kind}-{_stamp(time.time())}.zip")
        data = self.backup_bytes()
        with open(path + ".tmp", "wb") as fh:
            fh.write(data)
        os.replace(path + ".tmp", path)
        return path

    def _daily_backups(self) -> None:
        time.sleep(600)   # not while the hub is starting
        while True:
            try:
                last = float(self.setting("backup_last") or 0)
                if time.time() - last >= DAILY_S and self.db.one("SELECT 1 AS x FROM assignments LIMIT 1"):
                    with self._backup_lock:
                        self.save_backup(self.backup_dir, "daily")
                        self.set_setting("backup_last", str(time.time()))
                        for old in self.backups(self.backup_dir, "daily")[KEEP_DAILY:]:
                            os.remove(old[0])
            except Exception:
                log.exception("daily backup failed")
            time.sleep(3600)

    @staticmethod
    def backups(folder: str, kind: str = "") -> List[Tuple[str, float, int]]:
        """(path, when made, size) for each backup in a folder, newest first."""
        out = []
        try:
            for entry in os.scandir(folder):
                if entry.is_file() and entry.name.startswith("meshlearn-" + kind) and entry.name.endswith(".zip"):
                    out.append((entry.path, entry.stat().st_mtime, entry.stat().st_size))
        except OSError:
            pass
        return sorted(out, key=lambda b: -b[1])

    # -- bringing one back ----------------------------------------------------------------

    def check_backup(self, data: bytes) -> Tuple[str, dict]:
        """(what is wrong or '', its description)."""
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                about = json.loads(zf.read("meshlearn-backup.json"))
                if about.get("format") != FORMAT:
                    return "That is not a MeshLearn hub backup.", {}
                if int(about.get("version", 0)) > VERSION:
                    return "That backup is from a newer MeshLearn. Update this hub first.", {}
                if "hub.db" not in zf.namelist():
                    return "That backup is missing its database.", {}
                return "", about
        except (zipfile.BadZipFile, KeyError, ValueError):
            return "That is not a MeshLearn hub backup.", {}

    def restore_backup(self, data: bytes) -> str:
        """Put the school back as the backup has it. Returns what went wrong ('' = done)."""
        problem, _ = self.check_backup(data)
        if problem:
            return problem
        with self._backup_lock, tempfile.TemporaryDirectory() as tmp:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                path = os.path.join(tmp, "hub.db")
                with open(path, "wb") as fh:
                    fh.write(zf.read("hub.db"))
                con = sqlite3.connect(path)
                try:
                    if con.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                        return "That backup's database is damaged."
                    theirs = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
                except sqlite3.DatabaseError:
                    return "That backup's database is damaged."
                finally:
                    con.close()
                if "assignments" not in theirs:
                    return "That backup's database is not a hub's."
                self.save_backup(self.backup_dir, "before-restore")
                tables = [t for t in self._tables() if t not in NOT_RESTORED]
                self.db.replace_from(path, [t for t in tables if t in theirs])
                self.db.execute("DELETE FROM teacher_sessions")
                names = zf.namelist()
                if "catalog.json" in names:
                    with open(os.path.join(self.data_dir, "catalog.json"), "wb") as fh:
                        fh.write(zf.read("catalog.json"))
                for key in list(voices.folder_files(self.voice_dir)):
                    voices.remove(self.voice_dir, key)
                for name in names:
                    base = name[len("voice/"):] if name.startswith("voice/") else ""
                    key, _, ext = base.partition(".")
                    if voices.KEY.fullmatch(key) and ext in voices.TYPES:
                        voices.save(self.voice_dir, key, ext, zf.read(name))
        self._migrate()
        self._load_keys()
        if hasattr(self, "catalog"):
            self.catalog = type(self.catalog)(self.catalog.cache_path)
        return ""

    # -- pages ---------------------------------------------------------------------------

    def backup_page(self, req: Request) -> Response:
        msg = req.query.get("msg", "")
        notice = f"<div class='notice{' warn' if req.query.get('warn') else ''}' role='status'>{esc(msg)}</div>" if msg else ""
        local = is_local(req)
        last = float(self.setting("backup_last") or 0)
        daily = self.backups(self.backup_dir, "daily")
        kept = self.backups(self.backup_dir)
        when = time.strftime("%a %d %b, %H:%M", time.localtime(daily[0][1])) if daily else "not yet"
        save = ("<section class='panel'><h2>Save a backup</h2>"
                "<p>Everything about the school in one file: classes, students, assignments, every answer and mark, "
                "pictures, recordings, the library choices and the teachers.</p>"
                "<a class='button' href='/backup/download.zip'>Download a backup</a>")
        if local:
            drives = hublessons.removable_drives()
            if drives:
                picks = "".join(f"<label class='cardpick'><input type='radio' name='drive' value='{esc(d)}' required>"
                                f"<span>{esc(d)}</span></label>" for d in drives)
                save += (f"<form method='post' action='/backup/card'><h3>Or copy it to a memory card or USB drive</h3>{picks}"
                         f"<p class='small'>It goes in a <code>{CARD_FOLDER}</code> folder. Nothing else on the card changes.</p>"
                         "<button class='secondary'>Copy to the card</button></form>")
            else:
                save += "<p class='small'>Put in a memory card or USB drive to copy a backup to it.</p>"
            save += ("<form method='post' action='/backup/now'><button class='secondary'>Keep a copy on this laptop now</button></form>")
        save += (f"<p class='small'>The hub keeps one a day by itself (the last {KEEP_DAILY}). Latest: {esc(when)}. "
                 "Kolibri lessons and books are not in a backup; they download again.</p></section>")
        if local:
            found = [(p, t, s, "this laptop") for p, t, s in kept]
            for d in hublessons.removable_drives():
                found += [(p, t, s, d) for p, t, s in self.backups(os.path.join(d, CARD_FOLDER))]
            rows = "".join(
                f"<label class='cardpick'><input type='radio' name='path' value='{esc(p)}' required>"
                f"<span class='grow'><strong>{esc(time.strftime('%a %d %b %Y, %H:%M', time.localtime(t)))}</strong>"
                f"<span class='small'>{esc(os.path.basename(p))} · {s / 1e6:.1f} MB · {esc(where)}</span></span></label>"
                for p, t, s, where in found[:20])
            restore = ("<section class='panel'><h2>Bring a backup back</h2>"
                       "<p class='notice warn'>This replaces everything on this hub with the backup. What is here now is kept "
                       "as a backup first, so you can go back.</p>"
                       + (f"<form method='post' action='/backup/restore' "
                          "onsubmit=\"return confirm('Replace everything on this hub with this backup?')\">"
                          f"{rows}<button>Bring this one back</button></form>" if rows else "")
                       + f"<h3>{'Or a backup file' if rows else 'From a backup file'}</h3><input type='file' id='bkfile' accept='.zip'>"
                       "<button id='bkup' class='secondary' type='button'>Bring this file back</button><p id='bkmsg' class='small'></p>"
                       "<script>document.getElementById('bkup').onclick=async()=>{const f=document.getElementById('bkfile').files[0];"
                       "const m=document.getElementById('bkmsg');if(!f){m.textContent='Choose a backup file first.';return}"
                       "if(!confirm('Replace everything on this hub with this backup?'))return;m.textContent='Bringing it back…';"
                       "const r=await fetch('/api/backup/restore',{method:'POST',headers:{'Content-Type':'application/zip'},body:f});"
                       "const j=await r.json().catch(()=>({error:'That did not work.'}));"
                       "if(r.ok)location.href='/?'+new URLSearchParams({msg:j.message});else m.textContent=j.error}</script></section>")
        else:
            restore = ("<section class='panel'><h2>Bring a backup back</h2>"
                       "<p>Do this on the hub laptop itself.</p></section>")
        body = notice + f"<div class='cols'><div class='col'>{save}</div><div class='col'>{restore}</div></div>"
        return Response(self._page("Backup", body, sub="Keep the school safe if this laptop breaks or is lost"))

    def backup_download(self, req: Request) -> Response:
        data = self.backup_bytes()
        name = f"meshlearn-backup-{_stamp(time.time())}.zip"
        return Response(data, content_type="application/zip", headers={"Content-Disposition": f"attachment; filename={name}"})

    def _done(self, msg: str, warn: bool = False) -> Response:
        return redirect("/backup?" + urlencode(dict({"msg": msg}, **({"warn": 1} if warn else {}))))

    def backup_now(self, req: Request) -> Response:
        if not is_local(req):
            return self._done("Do this on the hub laptop itself.", True)
        with self._backup_lock:
            path = self.save_backup(self.backup_dir)
        return self._done(f"Saved {os.path.basename(path)} on this laptop.")

    def backup_to_card(self, req: Request) -> Response:
        drive = req.form.get("drive", "")
        if not is_local(req) or drive not in hublessons.removable_drives():
            return self._done("Choose a memory card or USB drive in this laptop.", True)
        try:
            path = self.save_backup(os.path.join(drive, CARD_FOLDER))
        except OSError as exc:
            return self._done(f"Could not write to the card: {exc.strerror or exc}", True)
        return self._done(f"Copied the backup to {path}. Keep the card somewhere safe, away from the laptop.")

    def _known_backup(self, path: str) -> bool:
        places = [self.backup_dir] + [os.path.join(d, CARD_FOLDER) for d in hublessons.removable_drives()]
        return any(os.path.abspath(path) == os.path.abspath(p) for place in places for p, _, _ in self.backups(place))

    def backup_restore(self, req: Request) -> Response:
        path = req.form.get("path", "")
        if not is_local(req) or not self._known_backup(path):
            return self._done("Choose one of the backups listed.", True)
        with open(path, "rb") as fh:
            problem = self.restore_backup(fh.read())
        if problem:
            return self._done(problem, True)
        return redirect("/?" + urlencode({"msg": "The backup is back. What was here before was kept as a backup."}))

    def backup_upload(self, req: Request) -> Response:
        if not is_local(req):
            return json_response({"error": "Do this on the hub laptop itself."}, status=403)
        problem = self.restore_backup(req.body)
        if problem:
            return json_response({"error": problem}, status=400)
        return json_response({"message": "The backup is back. What was here before was kept as a backup."})
