"""Tests for teacher sign-in, school backups, library updates by radio and sealed messages.

Run with: python -m unittest discover -s tests
"""

import io
import json
import types
import os
import shutil
import tempfile
import time
import unittest
import urllib.parse
import zipfile
from unittest import mock

from meshlearn import hubbackup, hubpresent, hubrange, language, voices, web
from meshlearn import protocol
from meshlearn.hub import Hub
from meshlearn.messenger import Messenger
from meshlearn.phone import Phone
from tests.test_meshlearn import _InstantLink, wait_for
from meshlearn.web import Request


class _QuietRadio:
    node_id = "hub"

    def __init__(self):
        self.sent = []

    def send(self, dest, kind, payload, **kw):
        self.sent.append((dest, kind, payload))
        return len(self.sent)

    def start(self):
        pass

    def stop(self):
        pass

    def status(self):
        return {"pending": 0, "failed": 0}

    def message_status(self, msg_id):
        return "acked"


def make_hub(tmp):
    return Hub(os.path.join(tmp, "hub.db"), lambda h: _QuietRadio())


class TeacherSignInTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.hub = make_hub(self.tmp)

    def call(self, path, method="GET", form=None, client="192.168.43.20", cookie=""):
        path, _, query = path.partition("?")
        body = urllib.parse.urlencode(form or {}).encode()
        headers = {"Cookie": cookie} if cookie else {}
        return self.hub.app.dispatch(Request(method, path, dict(urllib.parse.parse_qsl(query)), headers, body, client))

    def sign_in(self, name="Ms Wanjiru", pin="4821", client="192.168.43.20"):
        resp = self.call("/signin", "POST", {"name": name, "pin": pin, "next": "/marking"}, client=client)
        cookie = resp.headers.get("Set-Cookie", "")
        return resp, cookie.split(";")[0]

    def test_other_devices_cannot_open_teacher_pages_until_a_teacher_is_added(self):
        self.assertEqual(self.call("/", client="127.0.0.1").status, 200)          # the hub laptop itself
        resp = self.call("/marking")
        self.assertEqual(resp.status, 303)
        self.assertTrue(resp.headers["Location"].startswith("/signin?next="))
        self.assertIn("only on the hub laptop", self.call("/signin").body.decode())
        self.assertEqual(self.call("/api/assignments", "POST").status, 403)
        self.assertEqual(self.call("/data/export.json").status, 403)
        self.assertEqual(self.call("/assignments/x/grades.csv").status, 403)

    def test_phones_still_reach_what_they_need(self):
        self.assertEqual(self.call("/api/pack?node=p1&name=P").status, 200)
        self.assertEqual(self.call("/phone-setup").status, 200)
        self.assertNotEqual(self.call("/site/vendor/none.js").status, 303)
        self.assertNotEqual(self.call("/voice/0123456789abcdef").status, 303)

    def test_sign_in_with_the_right_pin_only(self):
        self.assertEqual(self.hub.set_teacher_pin("Ms Wanjiru", "12"), "A PIN needs 4 to 40 characters.")
        self.assertEqual(self.hub.set_teacher_pin("Ms Wanjiru", "4821"), "")
        resp, _ = self.sign_in(pin="0000")
        self.assertEqual(resp.status, 403)
        self.assertIn("do not match", resp.body.decode())
        resp, cookie = self.sign_in(name="ms wanjiru")    # names are not case-sensitive
        self.assertEqual((resp.status, resp.headers["Location"]), (303, "/marking"))
        self.assertIn("HttpOnly", resp.headers["Set-Cookie"])
        page = self.call("/marking", cookie=cookie)
        self.assertEqual(page.status, 200)
        self.assertIn("Signed in as <strong>Ms Wanjiru</strong>", page.body.decode())
        # The token itself is never stored, only its hash.
        token = cookie.split("=", 1)[1]
        self.assertFalse(self.hub.db.one("SELECT 1 FROM teacher_sessions WHERE token = ?", (token,)))
        # Signing out ends it.
        self.call("/signout", "POST", cookie=cookie)
        self.assertEqual(self.call("/marking", cookie=cookie).status, 303)

    def test_wrong_pins_lock_a_device_out_for_a_while(self):
        self.hub.set_teacher_pin("Ms Wanjiru", "4821")
        for _ in range(5):
            self.assertEqual(self.sign_in(pin="1111")[0].status, 403)
        resp, _ = self.sign_in()     # even the right PIN waits now
        self.assertEqual(resp.status, 429)
        self.assertIn("Try again in", resp.body.decode())
        self.assertEqual(self.sign_in(client="192.168.43.21")[0].status, 303)   # another device is not locked

    def test_a_new_pin_or_removal_signs_the_old_browsers_out(self):
        self.hub.set_teacher_pin("Ms Wanjiru", "4821")
        _, cookie = self.sign_in()
        self.hub.set_teacher_pin("MS WANJIRU", "9999")
        self.assertEqual(self.hub.teacher_names(), ["Ms Wanjiru"])
        self.assertEqual(self.call("/", cookie=cookie).status, 303)
        _, cookie = self.sign_in(pin="9999")
        self.call("/teachers/remove", "POST", {"name": "Ms Wanjiru"}, client="127.0.0.1")
        self.assertEqual(self.call("/", cookie=cookie).status, 303)

    def test_the_laptop_can_ask_for_a_pin_too(self):
        self.hub.set_teacher_pin("Ms Wanjiru", "4821")
        self.assertEqual(self.call("/", client="127.0.0.1").status, 200)
        # Not before you have signed in once, so you know your PIN.
        self.call("/teachers/laptop", "POST", {"on": "1"}, client="127.0.0.1")
        self.assertEqual(self.call("/", client="127.0.0.1").status, 200)
        _, cookie = self.sign_in(client="127.0.0.1")
        self.call("/teachers/laptop", "POST", {"on": "1"}, client="127.0.0.1", cookie=cookie)
        self.assertEqual(self.call("/", client="127.0.0.1").status, 303)
        self.assertEqual(self.call("/", client="127.0.0.1", cookie=cookie).status, 200)

    def test_sign_in_only_goes_on_to_pages_on_this_hub(self):
        self.hub.set_teacher_pin("Ms Wanjiru", "4821")
        for bad in ("https://evil.example/", "//evil.example/", "/\\evil.example"):
            resp = self.call("/signin", "POST", {"name": "Ms Wanjiru", "pin": "4821", "next": bad})
            self.assertEqual(resp.headers["Location"], "/")

    def test_teachers_page(self):
        html = self.call("/teachers", client="127.0.0.1").body.decode()
        self.assertIn("No teachers yet", html)
        resp = self.call("/teachers/add", "POST", {"name": "Mr Otieno", "pin": "5555", "pin2": "5556"}, client="127.0.0.1")
        self.assertIn("not+the+same", resp.headers["Location"])
        self.call("/teachers/add", "POST", {"name": "Mr Otieno", "pin": "5555", "pin2": "5555"}, client="127.0.0.1")
        html = self.call("/teachers", client="127.0.0.1").body.decode()
        self.assertIn("Mr Otieno", html)
        self.assertIn("Ask for a PIN on the hub laptop too", html)


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.hub = make_hub(self.tmp)

    def call(self, path, method="GET", body=b"", client="127.0.0.1", **headers):
        path, _, query = path.partition("?")
        return self.hub.app.dispatch(Request(method, path, dict(urllib.parse.parse_qsl(query)), headers, body, client))

    def fill(self):
        self.hub.create_assignment({"id": "a1", "title": "Fractions", "questions": [{"type": "text", "prompt": "1/2 + 1/2?", "accept": ["1"]}]})
        self.hub.db.execute("INSERT INTO students (name, pic, ages, secret, pin, added) VALUES ('Amani', 'sun', '', '', '', 1)")
        self.hub.set_teacher_pin("Ms Wanjiru", "4821")
        self.hub.db.execute("INSERT INTO teacher_sessions (token, name, expires) VALUES ('x', 'Ms Wanjiru', 9e12)")
        voices.save(self.hub.voice_dir, "0123456789abcdef", "webm", bytes([0x1a, 0x45, 0xdf, 0xa3]) + b" tone")

    def test_a_backup_brings_the_whole_school_back(self):
        self.fill()
        data = self.call("/backup/download.zip").body
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            about = json.loads(zf.read("meshlearn-backup.json"))
            self.assertIn("voice/0123456789abcdef.webm", zf.namelist())
        self.assertEqual(about["counts"]["assignments"], 1)
        self.assertEqual(about["counts"]["students"], 1)
        # Things go wrong after the backup ...
        self.hub.db.execute("DELETE FROM assignments")
        self.hub.db.execute("DELETE FROM students")
        voices.remove(self.hub.voice_dir, "0123456789abcdef")
        voices.save(self.hub.voice_dir, "fedcba9876543210", "webm", bytes([0x1a, 0x45, 0xdf, 0xa3]) + b" later")
        # ... and the backup puts it right.
        resp = self.call("/api/backup/restore", "POST", data)
        self.assertEqual(resp.status, 200, resp.body)
        self.assertEqual(self.hub.get_assignment("a1")["title"], "Fractions")
        self.assertEqual([r["name"] for r in self.hub.db.all("SELECT name FROM students")], ["Amani"])
        self.assertEqual(sorted(voices.folder_files(self.hub.voice_dir)), ["0123456789abcdef"])
        self.assertEqual(self.hub.teacher_names(), ["Ms Wanjiru"])
        self.assertIsNone(self.hub.db.one("SELECT 1 FROM teacher_sessions"))    # nobody stays signed in
        # What was there before the restore was kept, so it can be undone.
        kept = self.hub.backups(self.hub.backup_dir, "before-restore")
        self.assertEqual(len(kept), 1)
        with zipfile.ZipFile(kept[0][0]) as zf:
            self.assertIn("voice/fedcba9876543210.webm", zf.namelist())

    def test_only_a_real_backup_is_taken_and_only_on_the_laptop(self):
        self.fill()
        for junk in (b"not a zip", self._zip({"hello.txt": b"hi"}),
                     self._zip({"meshlearn-backup.json": json.dumps({"format": "meshlearn-hub-backup", "version": 1}).encode(),
                                "hub.db": b"not a database"})):
            resp = self.call("/api/backup/restore", "POST", junk)
            self.assertEqual(resp.status, 400)
        self.assertEqual(self.hub.get_assignment("a1")["title"], "Fractions")
        newer = self._zip({"meshlearn-backup.json": json.dumps({"format": "meshlearn-hub-backup", "version": 99}).encode()})
        self.assertIn("newer", json.loads(self.call("/api/backup/restore", "POST", newer).body)["error"])
        good = self.hub.backup_bytes()
        self.hub.set_teacher_pin("Mr Otieno", "1234")
        with mock.patch.object(self.hub.app, "guard", None):    # even a signed-in teacher on another device
            self.assertEqual(self.call("/api/backup/restore", "POST", good, client="192.168.43.9").status, 403)
            self.call("/backup/restore", "POST", urllib.parse.urlencode({"path": "C:/Windows/win.ini"}).encode(), client="127.0.0.1")
        self.assertIn("Mr Otieno", self.hub.teacher_names())

    def test_backups_kept_on_the_laptop_and_on_a_card(self):
        self.fill()
        card = os.path.join(self.tmp, "card")
        os.makedirs(card)
        with mock.patch.object(hubbackup.hublessons, "removable_drives", return_value=[card]):
            self.call("/backup/now", "POST")
            self.call("/backup/card", "POST", urllib.parse.urlencode({"drive": card}).encode())
            self.call("/backup/card", "POST", urllib.parse.urlencode({"drive": self.tmp}).encode())   # not a card
            on_card = self.hub.backups(os.path.join(card, hubbackup.CARD_FOLDER))
            self.assertEqual(len(on_card), 1)
            self.assertEqual(len(self.hub.backups(self.hub.backup_dir)), 1)
            self.assertFalse(os.path.isdir(os.path.join(self.tmp, hubbackup.CARD_FOLDER)))
            page = self.call("/backup").body.decode()
            self.assertIn("this laptop", page)
            self.assertIn(os.path.basename(on_card[0][0]), page)
            self.hub.db.execute("DELETE FROM students")
            resp = self.call("/backup/restore", "POST", urllib.parse.urlencode({"path": on_card[0][0]}).encode())
            self.assertEqual(resp.status, 303)
            self.assertEqual(len(self.hub.db.all("SELECT name FROM students")), 1)

    @staticmethod
    def _zip(files):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for name, data in files.items():
                zf.writestr(name, data)
        return buf.getvalue()


class PictureNameTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.hub = make_hub(self.tmp)

    def call(self, path, method="GET", form=None):
        path, _, query = path.partition("?")
        return self.hub.app.dispatch(Request(method, path, dict(urllib.parse.parse_qsl(query)), {},
                                             urllib.parse.urlencode(form or {}).encode(), "127.0.0.1"))

    def test_every_language_file_names_every_picture(self):
        keys = set(web.PICTURES)
        for code, data in language.bundled().items():
            if code != "eng":
                self.assertEqual(set(data.get("pictures", {})), keys, code)
                self.assertTrue(all(0 < len(v) <= language.MAX_PIC_NAME for v in data["pictures"].values()), code)
        self.assertEqual(language.regional("por", "BR")["pictures"]["bus"], "Ônibus")

    def test_students_hear_pictures_in_their_language(self):
        swa = language.Strings(language.build_pack("swa"))
        self.assertEqual(web.picture_name("goat", words=swa), "Mbuzi")
        self.assertEqual(web.picture_name("goat", words=language.Strings()), "Goat")
        self.assertIn("aria-label='Mbuzi, Kuku'", web.pictures_html("goat*2, hen", words=swa))
        self.assertEqual(language.Strings(language.build_pack("por", country="BR")).pic("bus"), "Ônibus")
        self.assertEqual(language.Strings(language.build_pack("por")).pic("bus"), "Autocarro")

    def test_a_teacher_can_rename_a_picture(self):
        self.hub.set_setting("lang", "swa")
        html = self.call("/pictures?pick=goat").body.decode()
        self.assertIn('"names": {"Swahili": "Mbuzi"}', html)
        self.assertIn('"edit": [["swa", "Swahili", "Mbuzi"]]', html)
        self.call("/pictures/names", "POST", {"key": "goat", "name-swa": "Mbuzi wetu"})
        self.assertEqual(self.hub.language_bundle()["school"]["pictures"]["goat"], "Mbuzi wetu")
        self.assertEqual(self.hub.phrases("swa"), {})          # not mixed in with the other words
        self.call("/pictures/names", "POST", {"key": "goat", "name-swa": ""})   # back to MeshLearn's
        self.assertEqual(self.hub.language_bundle()["school"]["pictures"]["goat"], "Mbuzi")
        self.assertIsNone(self.hub.db.one("SELECT 1 FROM phrases WHERE key = 'pic.goat'"))


class ReadingTests(unittest.TestCase):
    """The teacher's readings reach phones' libraries by radio."""

    STORY = "# The river\n\nAmani walked to the river.\nThe water was cold.\n\nShe sang a song."

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.hub = make_hub(self.tmp)
        self.hub.add_phone("p1", "North village")
        self.phone = Phone(os.path.join(self.tmp, "phone"), "hub", "P", lambda h: _QuietRadio())

    def deliver(self):
        """Hand the phone everything the hub sent it by radio."""
        for dest, kind, payload in self.hub.messenger.sent:
            if dest == "p1":
                self.phone.on_message(protocol.Message(1, kind, payload, src="hub"))
        self.hub.messenger.sent.clear()

    def call(self, app, path, method="GET", form=None, cookie=""):
        path, _, query = path.partition("?")
        return app.dispatch(Request(method, path, dict(urllib.parse.parse_qsl(query)), {"Cookie": cookie} if cookie else {},
                                    urllib.parse.urlencode(form or {}).encode(), "127.0.0.1"))

    def test_a_reading_goes_by_radio_and_shows_in_the_library(self):
        resp = self.call(self.hub.app, "/library/readings/save", "POST", {"title": "The river", "text": self.STORY})
        self.assertEqual(resp.status, 303)
        frames = self.hub.reading_frames("The river", self.STORY)
        self.assertTrue(1 <= frames <= 3, frames)
        self.assertEqual([k for _, k, _ in self.hub.messenger.sent], [protocol.SHELF])
        self.deliver()
        sid = self.hub.readings()[0]["id"]
        library = self.call(self.phone.app, "/library", cookie="student=Ana").body.decode()
        self.assertIn("From your teacher", library)
        self.assertIn(f"/library/teacher/{sid}", library)
        page = self.call(self.phone.app, f"/library/teacher/{sid}", cookie="student=Ana").body.decode()
        self.assertIn("<h2>The river</h2>", page)
        self.assertIn("<p>Amani walked to the river.<br>The water was cold.</p>", page)
        self.assertIn("On 1 of 1 phone", self.call(self.hub.app, "/library").body.decode())

    def test_check_ins_fill_gaps_and_take_away_deleted_ones(self):
        a = self.hub.save_reading("Song", "La la la")
        b = self.hub.save_reading("Notice", "No school on Friday.")
        self.hub.messenger.sent.clear()
        # A phone that missed b, and still has one the teacher deleted long ago.
        self.hub.on_message(protocol.Message(5, protocol.HELLO, {"n": "P", "inv": {}, "L": {a["id"]: a["version"], "l-old": "x"}}, src="p1"))
        sent = [(k, p.get("i"), bool(p.get("del"))) for _, k, p in self.hub.messenger.sent]
        self.assertIn((protocol.SHELF, b["id"], False), sent)
        self.assertIn((protocol.SHELF, "l-old", True), sent)
        self.assertNotIn((protocol.SHELF, a["id"], False), sent)
        self.deliver()
        self.hub.delete_reading(a["id"])
        self.deliver()
        self.assertEqual(sorted(self.phone.shelf_versions()), [b["id"]])
        # Changing one sends it again; saving it unchanged does not.
        self.hub.save_reading("Notice", "No school on Friday.", b["id"])
        self.assertEqual(self.hub.messenger.sent, [])
        self.hub.save_reading("Notice", "No school on Friday or Monday.", b["id"])
        self.deliver()
        self.assertIn("Monday", self.phone.db.one("SELECT text FROM shelf")["text"])

    def test_course_packs_carry_them_too(self):
        self.hub.save_reading("Song", "La la la")
        pack = json.loads(self.call(self.hub.app, "/api/pack?node=p9&name=Hill").body)
        self.assertEqual([r["T"] for r in pack["shelf"]], ["Song"])
        self.phone.db.execute("INSERT INTO shelf (id, title, text, version, added) VALUES ('l-gone', 'Old', 'x', 'v', 1)")
        self.phone.import_shelf(pack["shelf"])
        self.assertEqual([r["title"] for r in self.phone.db.all("SELECT title FROM shelf")], ["Song"])
        files = self.hub.course_pack_files()
        self.assertEqual(json.loads(files["assignments/shelf.json"])["shelf"][0]["T"], "Song")

    def test_readings_are_checked(self):
        resp = self.call(self.hub.app, "/library/readings/save", "POST", {"title": "", "text": "x"})
        self.assertIn("title", urllib.parse.unquote_plus(resp.headers["Location"]))
        self.assertFalse(self.phone.import_reading({"i": "../x", "T": "a", "x": "b"}))
        self.assertFalse(self.phone.import_reading({"i": "l-1", "T": "", "x": "b"}))
        self.assertEqual(self.hub.reading_frames("T", "x" * 9000), self.hub.reading_frames("T", "x" * 3000))


def phone_column(hub, column, node="p1"):
    row = hub.db.one(f"SELECT {column} FROM phones WHERE node_id = ?", (node,))
    return row[column] if row else None


class SealTests(unittest.TestCase):
    KEY = bytes(range(32))

    def test_a_sealed_message_opens_only_with_the_key_and_unchanged(self):
        msg_id, frames = protocol.encode(protocol.SUBMIT, {"s": [{"u": "Amani", "x": {"q1": "7"}}]}, key=self.KEY)
        self.assertTrue(all(protocol.parse_header(f).sealed for f in frames))
        self.assertNotIn(b"Amani", b"".join(frames))
        self.assertEqual(protocol.encode(protocol.SUBMIT, {"s": [{"u": "Amani", "x": {"q1": "7"}}]}, msg_id, key=self.KEY)[1], frames)
        keys = lambda kid: [self.KEY] if kid == protocol.key_id(self.KEY) else []
        got = protocol.Assembler(keys=keys).add(frames[0], "p1").message
        self.assertEqual(got.payload["s"][0]["u"], "Amani")
        self.assertEqual(got.key, self.KEY)
        with self.assertRaises(protocol.ProtocolError):
            protocol.Assembler().add(frames[0], "p1")                     # no key
        with self.assertRaises(protocol.ProtocolError):
            protocol.Assembler(keys=lambda kid: [bytes(32)]).add(frames[0], "p1")   # another school's key
        bad = bytearray(frames[0])
        bad[12] ^= 1
        with self.assertRaises(protocol.ProtocolError):
            protocol.Assembler(keys=keys).add(bytes(bad), "p1")           # changed on the way
        plain = protocol.Assembler().add(protocol.encode(protocol.HELLO, {"n": "P"})[1][0], "p1").message
        self.assertIsNone(plain.key)
        self.assertEqual(protocol.frame_count(protocol.HELLO, {"n": "P"}, sealed=True), 1)

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _pair(self):
        """A hub and a phone with real messengers over an instant radio link."""
        a, b = _InstantLink("hub"), _InstantLink("p1")
        a.peer, b.peer = b, a
        hub = Hub(os.path.join(self.tmp, "hub.db"), lambda h: Messenger(a, os.path.join(self.tmp, "hub-out.db"), h, retry_s=60))
        phone = Phone(os.path.join(self.tmp, "phone"), "hub", "North village",
                      lambda h: Messenger(b, os.path.join(self.tmp, "phone-out.db"), h, retry_s=60), batch_s=0.1)
        hub.messenger.start()
        phone.messenger.start()
        self.addCleanup(hub.messenger.stop)
        self.addCleanup(phone.messenger.stop)
        return hub, phone, a, b

    def test_hub_and_phone_seal_once_the_phone_has_the_key(self):
        hub, phone, hub_radio, phone_radio = self._pair()
        heard = []
        real = hub_radio.handler
        hub_radio.handler = lambda frame, src: (heard.append(frame), real(frame, src))
        # Before sealing, everything works as before.
        phone.say_hello()
        self.assertTrue(wait_for(lambda: phone_column(hub, "last_seen"), 5))
        self.assertFalse(protocol.parse_header(heard[-1]).sealed)
        # Sealing on: the phone takes the key with its lessons over Wi-Fi.
        self.call(hub, "/phones/seal", "POST")
        self.assertIn("Not sealed yet", self.call(hub, "/phones").body.decode())
        pack = json.loads(self.call(hub, "/api/pack?node=p1&name=North+village").body)
        self.assertEqual(pack["seal"]["n"], hub.seal_bundle()["n"])
        self.assertTrue(phone.import_seal(pack["seal"]))
        self.assertFalse(phone.import_seal(pack["seal"]))
        heard.clear()
        phone.say_hello()
        self.assertTrue(wait_for(lambda: phone_column(hub, "seal_strict") == 1, 5))
        self.assertTrue(heard and all(protocol.parse_header(f).sealed for f in heard))
        # The hub now seals to the phone, and its reading arrives.
        hub.save_reading("Notice", "No school on Friday.")
        self.assertTrue(wait_for(lambda: phone.shelf_versions(), 5))
        self.assertTrue(phone._seal_strict)
        self.assertIn("Sealed", self.call(hub, "/phones").body.decode())
        # An unsealed message claiming to be the phone is a fake, and is refused.
        before = hub.db.one("SELECT COUNT(*) AS n FROM submissions")["n"]
        _, frames = protocol.encode(protocol.SUBMIT, {"s": [{"id": "s-fake", "a": "x", "u": "Amani", "x": {}}]})
        for f in frames:
            real(f, "p1")
        self.assertEqual(hub.db.one("SELECT COUNT(*) AS n FROM submissions")["n"], before)
        self.assertEqual(hub.db.one("SELECT seal_refused FROM phones WHERE node_id = 'p1'")["seal_refused"], 1)
        self.assertIn("Refused 1 unsealed message", self.call(hub, "/phones").body.decode())
        # And so is an unsealed one to the phone claiming to be the hub.
        _, frames = protocol.encode(protocol.SHELF, {"i": "l-fake", "T": "Fake", "x": "Fake"})
        for f in frames:
            phone_radio.handler(f, "hub")
        self.assertNotIn("l-fake", phone.shelf_versions())

    def test_a_new_key_still_opens_messages_sealed_with_the_old_one(self):
        hub, phone, _, _ = self._pair()
        hub.new_seal_key()
        phone.import_seal(hub.seal_bundle())
        old = hub.seal_bundle()["n"]
        hub.new_seal_key()
        self.assertNotEqual(hub.seal_bundle()["n"], old)
        phone.say_hello()     # still sealed with the old key
        self.assertTrue(wait_for(lambda: phone_column(hub, "seal_key") == old, 5))
        self.assertIn("older key", self.call(hub, "/phones").body.decode())
        phone.import_seal(hub.seal_bundle())
        self.assertIsNotNone(phone.key_named(old))    # kept a while, for messages already sealed with it
        phone.say_hello()
        new = hub.seal_bundle()["n"]
        self.assertTrue(wait_for(lambda: phone_column(hub, "seal_key") == new, 5))

    def test_the_key_goes_on_memory_cards_and_into_backups_but_never_by_radio(self):
        hub = make_hub(self.tmp)
        self.assertNotIn("assignments/seal.json", hub.course_pack_files())
        hub.new_seal_key()
        bundle = json.loads(hub.course_pack_files()["assignments/seal.json"])["seal"]
        self.assertEqual(bundle, hub.seal_bundle())
        phone = Phone(os.path.join(self.tmp, "phone"), "hub", "P", lambda h: _QuietRadio())
        os.makedirs(phone.pack_dir, exist_ok=True)
        with open(os.path.join(phone.pack_dir, "seal.json"), "w") as fh:
            json.dump({"seal": bundle}, fh)
        phone.load_pack_folder()
        self.assertEqual(phone.send_key("hub")[0], bundle["n"])
        hub.add_phone("p1", "P")
        hub.save_reading("Song", "La la la")
        self.assertNotIn(bundle["k"], json.dumps(hub.messenger.sent))
        other = os.path.join(self.tmp, "other")
        os.makedirs(other)
        restored = make_hub(other)
        self.assertEqual(restored.restore_backup(hub.backup_bytes()), "")
        self.assertEqual(restored.seal_bundle(), bundle)

    def call(self, hub, path, method="GET", form=None):
        path, _, query = path.partition("?")
        return hub.app.dispatch(Request(method, path, dict(urllib.parse.parse_qsl(query)), {},
                                        urllib.parse.urlencode(form or {}).encode(), "127.0.0.1"))


class RangeTestTests(unittest.TestCase):
    """The hub's half of the phone's range test (hubrange.py; the phone's half is RangeTest.kt)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.hub = make_hub(self.tmp)
        self.hub.add_phone("p1", "North village")

    def test_the_hub_answers_with_the_data_asked_for(self):
        self.assertEqual(hubrange.data_hash("MeshLearn range test"), "b4f51ed61616")   # the same as RangeTest.kt
        for packets in (1, 2, 5, 10, 20, 99):
            data = hubrange.reply_data(packets)
            frames = protocol.frame_count(protocol.PONG, {"i": 1, "d": data, "h": "0" * 12, "t": 1.0}, sealed=True)
            self.assertEqual(frames, min(packets, hubrange.MAX_REPLY_PACKETS), packets)
        self.hub.messenger.transport = types.SimpleNamespace(last_signal=lambda src: {"rssi": -101, "snr": -3.5, "hops": 1})
        self.hub.on_message(protocol.Message(7, protocol.PING, {"i": 4, "r": 5, "la": -1.3, "lo": 36.83, "ac": 6.0, "dm": 1258.0}, src="p1"))
        dest, kind, reply = self.hub.messenger.sent[-1]
        self.assertEqual((dest, kind, reply["i"]), ("p1", protocol.PONG, 4))
        self.assertEqual(reply["h"], hubrange.data_hash(reply["d"]))
        self.assertEqual((reply["rs"], reply["sn"]), (-101, -3.5))
        row = self.hub.db.one("SELECT * FROM range_pings")
        self.assertEqual((row["dist"], row["packets"], row["rssi"], row["hops"]), (1258.0, 5, -101, 1))

    def test_bad_numbers_from_a_phone_are_left_out(self):
        self.hub.on_message(protocol.Message(8, protocol.PING, {"i": "x", "r": 1000, "la": 200, "lo": "east", "dm": -5}, src="p1"))
        row = self.hub.db.one("SELECT * FROM range_pings")
        self.assertEqual((row["seq"], row["lat"], row["lon"], row["dist"], row["packets"]), (0, None, None, None, 20))

    def test_the_range_test_page(self):
        def call(path, method="GET"):
            return self.hub.app.dispatch(Request(method, path, {}, {}, b"", "127.0.0.1"))
        self.assertIn("No pings yet", call("/phones/range").body.decode())
        self.hub.on_message(protocol.Message(9, protocol.PING, {"i": 1, "r": 1, "la": -1.3, "lo": 36.83, "ac": 5.0, "dm": 2450.0}, src="p1"))
        html = call("/phones/range").body.decode()
        self.assertIn("2.45 km", html)
        self.assertIn("North village", html)
        self.assertIn("openstreetmap.org/?mlat=-1.300000", html)
        self.assertIn("Range test", call("/phones").body.decode())
        call("/phones/range/clear", "POST")
        self.assertIsNone(self.hub.db.one("SELECT 1 FROM range_pings"))

    def test_a_meshtastic_radio_reports_signal_strength(self):
        from meshlearn.transport import MeshtasticTransport
        radio = MeshtasticTransport.__new__(MeshtasticTransport)
        radio._iface, radio._port_name, radio._signals = None, "PRIVATE_APP", {}
        got = []
        radio._on_frame = lambda frame, src: got.append((frame, src))
        radio._receive({"decoded": {"portnum": "PRIVATE_APP", "payload": b"x"}, "fromId": "!a1b2c3d4", "rxRssi": -95, "rxSnr": 4.25,
                        "hopStart": 3, "hopLimit": 2})
        self.assertEqual(got, [(b"x", "!a1b2c3d4")])
        self.assertEqual(radio.last_signal("!a1b2c3d4"), {"rssi": -95, "snr": 4.25, "hops": 1})


if __name__ == "__main__":
    unittest.main()


class LiveQuestionsTests(unittest.TestCase):
    """Live questions for an audience (hubpresent.py, phonelive.py): questions out by radio, answers back."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        a, b = _InstantLink("hub"), _InstantLink("p1")
        a.peer, b.peer = b, a
        self.hub = Hub(os.path.join(self.tmp, "hub.db"), lambda h: Messenger(a, os.path.join(self.tmp, "hub-out.db"), h, retry_s=60))
        self.phone = Phone(os.path.join(self.tmp, "phone"), "hub", "North village",
                           lambda h: Messenger(b, os.path.join(self.tmp, "phone-out.db"), h, retry_s=60))
        self.hub.messenger.start()
        self.phone.messenger.start()
        self.addCleanup(self.hub.messenger.stop)
        self.addCleanup(self.phone.messenger.stop)
        self.hub.add_phone("p1", "North village")

    @staticmethod
    def call(app, path, method="GET", form=None, cookie="", client="127.0.0.1"):
        path, _, query = path.partition("?")
        body = urllib.parse.urlencode(form or {}).encode()
        return app.dispatch(Request(method, path, dict(urllib.parse.parse_qsl(query)), {"Cookie": cookie} if cookie else {}, body, client))

    def person(self, form):
        """Someone in the audience: opens /live (and gets their cookie), then answers."""
        first = self.call(self.phone.app, "/live", client="192.168.43.20")
        cookie = first.headers["Set-Cookie"].split(";")[0]
        self.call(self.phone.app, "/live", "POST", form, cookie=cookie, client="192.168.43.20")
        return cookie

    def test_questions_are_written_one_a_line(self):
        qs = hubpresent.parse_questions("Would you use it? | Yes | No\n\nWhat first?\nOnly one | choice\n")
        self.assertEqual(qs, [{"p": "Would you use it?", "o": ["Yes", "No"]}, {"p": "What first?"}, {"p": "Only one"}])
        self.assertEqual(hubpresent.parse_questions(hubpresent.questions_text(qs)), qs)
        self.assertEqual(hubpresent.clean_answers(qs, [1, "  Reading  ", True]), [1, "Reading", None])
        self.assertEqual(hubpresent.clean_answers(qs, [5]), [None, None, None])
        self.assertEqual(hubpresent.wifi_qr("School;Wi-Fi", "pass:word"), "WIFI:T:WPA;S:School\;Wi-Fi;P:pass\\:word;;")
        self.assertEqual(hubpresent.wifi_qr("Open", ""), "WIFI:T:nopass;S:Open;;")

    def test_people_elsewhere_answer_online_into_the_same_results(self):
        store = {}   # a stand-in Firebase Realtime Database: path -> value

        def http(method, url, body=None):
            path = url.split("://", 1)[1].split("/", 1)[1][:-len(".json")]
            if method == "PUT":
                store[path] = body
                return body
            prefix = path + "/"
            found = {k[len(prefix):]: v for k, v in store.items() if k.startswith(prefix)}
            return store.get(path) or found or None

        self.hub._online_http = http
        self.hub.online_start = lambda: None   # sync by hand in this test, not every few seconds
        self.assertEqual(hubpresent.online_db("meshlearn-live-default-rtdb.firebaseio.com/"),
                         "https://meshlearn-live-default-rtdb.firebaseio.com")
        self.assertEqual(hubpresent.online_db("https://example.com"), "")
        self.call(self.hub.app, "/present", "POST", {
            "title": "Our talk", "questions": "Would it help? | Yes | Maybe | No\nWhat first?", "phone": "p1",
            "wifi": "MeshLearn demo", "password": "", "address": "192.168.43.1:8080",
            "online_db": "https://meshlearn-live-default-rtdb.firebaseio.com", "online_page": ""})
        pushed = self.hub.online_sync()
        poll_id = self.hub.current_poll()["id"]
        self.assertEqual(store["current"]["pub"], {"i": poll_id, "T": "Our talk", "on": 1,
                                                    "q": [{"p": "Would it help?", "o": ["Yes", "Maybe", "No"]}, {"p": "What first?"}]})
        self.assertEqual(store["current"]["k"], self.hub.online_key())
        self.assertIn(self.hub.online_key(), self.call(self.hub.app, "/present").body.decode())   # in the rules to paste

        now = int(time.time() * 1000)
        store[f"answers/{poll_id}/abcdEFGH1234"] = {"a": json.dumps([1, "  Reading "]), "n": "Sofia", "t": now}
        store[f"answers/{poll_id}/zzzzZZZZ9999"] = {"a": json.dumps([7, None]), "t": now}        # nothing usable
        store[f"answers/{poll_id}/bad key!"] = {"a": json.dumps([0, None]), "t": now}
        self.hub.online_sync(pushed)
        data = self.hub.present_data()
        self.assertEqual((data["people"], data["online"]), (1, 1))
        self.assertEqual(data["poll"]["questions"][0]["counts"], [0, 1, 0])
        self.assertEqual(data["poll"]["questions"][1]["words"], [{"n": "Sofia", "t": "Reading"}])
        self.assertEqual(data["online_url"], hubpresent.DEFAULT_ONLINE_PAGE + "?db=meshlearn-live-default-rtdb.firebaseio.com")
        self.assertEqual(data["messages"], 0)                         # nothing came by radio

        # Someone in the room answers by radio too: one pool.
        self.assertTrue(wait_for(lambda: self.phone.live_poll() is not None, 5))
        self.person({"q0": "0", "q1": "Maths"})
        self.phone.flush_live(force=True)
        self.assertTrue(wait_for(lambda: self.hub.present_data()["people"] == 2, 5))
        self.assertEqual(self.hub.present_data()["poll"]["questions"][0]["counts"], [1, 1, 0])

        # Cleared answers stay cleared, though the database still holds them; closing reaches the page too.
        self.call(self.hub.app, "/present/clear", "POST")
        time.sleep(0.01)
        self.hub.online_sync(pushed)
        self.assertEqual(self.hub.present_data()["people"], 0)
        self.call(self.hub.app, "/present/close", "POST")
        self.hub.online_sync(pushed)
        self.assertEqual(store["current"]["pub"]["on"], 0)

    def test_an_audience_answers_by_radio(self):
        self.assertIn("here yet", self.call(self.phone.app, "/live").body.decode())
        self.call(self.hub.app, "/present", "POST", {
            "title": "Our talk", "questions": "Would it help? | Yes | Maybe | No\nWhat first?", "phone": "p1",
            "wifi": "MeshLearn demo", "password": "learn123", "address": "192.168.43.1:8080"})
        self.assertTrue(wait_for(lambda: self.phone.live_poll() is not None, 5))
        html = self.call(self.phone.app, "/live").body.decode()
        self.assertIn("Would it help?", html)
        self.assertIn("Maybe", html)

        ana = self.person({"name": "Ana", "q0": "0", "q1": "Reading"})
        self.person({"q0": "2", "q1": ""})
        self.person({"q0": "", "q1": "   "})                       # nothing answered: nothing saved
        self.assertEqual(self.phone.db.one("SELECT COUNT(*) AS n FROM live_out")["n"], 2)
        self.assertEqual(self.phone.live_status(ana.split("=")[1])["state"], "saved")
        self.assertIsNone(self.phone.flush_live())                  # waits a few seconds for others
        self.phone.flush_live(force=True)                           # both people in one radio message
        self.assertTrue(wait_for(lambda: self.phone.live_status(ana.split("=")[1])["state"] == "arrived", 5))
        self.assertIn("On the presenter", self.call(self.phone.app, "/live", cookie=ana).body.decode())

        self.assertTrue(wait_for(lambda: self.hub.present_data()["people"] == 2, 5))   # stored just after the receipt
        data = self.hub.present_data()
        self.assertEqual((data["people"], data["messages"]), (2, 1))
        self.assertEqual(data["poll"]["questions"][0]["counts"], [1, 0, 1])
        self.assertEqual(data["poll"]["questions"][1]["words"], [{"n": "Ana", "t": "Reading"}])
        self.assertEqual(data["url"], "http://192.168.43.1:8080/live")
        self.assertEqual(data["wifi_qr"], "WIFI:T:WPA;S:MeshLearn demo;P:learn123;;")
        self.assertTrue(data["poll"]["delivered"])
        # Changing your mind replaces your answers instead of counting you twice.
        self.call(self.phone.app, "/live", "POST", {"name": "Ana", "q0": "1", "q1": "Maths"}, cookie=ana)
        self.phone.flush_live(force=True)
        self.assertTrue(wait_for(lambda: self.hub.present_data()["poll"]["questions"][0]["counts"] == [0, 1, 1], 5))
        self.assertEqual(self.hub.present_data()["people"], 2)
        # The audience is not the class: no students, no work to mark.
        self.assertIsNone(self.hub.db.one("SELECT 1 FROM submissions"))
        self.assertIsNone(self.hub.db.one("SELECT 1 FROM students"))

        page = self.call(self.hub.app, "/present").body.decode()
        self.assertIn("On the phone: people can answer", page)
        self.assertIn("Live questions", self.call(self.hub.app, "/phones").body.decode())
        self.assertIn("qrcode.js", self.call(self.hub.app, "/present/show").body.decode())
        self.assertEqual(self.call(self.hub.app, "/site/vendor/qrcode_generator/qrcode.js").status, 200)

        self.call(self.hub.app, "/present/close", "POST")
        self.assertTrue(wait_for(lambda: not self.phone.live_poll()["on"], 5))
        self.assertIn("questions are closed", self.call(self.phone.app, "/live", cookie=ana).body.decode())
        self.call(self.hub.app, "/present/clear", "POST")
        self.assertEqual(self.hub.present_data()["people"], 0)

    def test_the_same_questions_sent_again_keep_their_answers(self):
        form = {"title": "T", "questions": "Q? | A | B", "phone": "p1"}
        self.call(self.hub.app, "/present", "POST", form)
        first = self.hub.current_poll()["id"]
        self.call(self.hub.app, "/present", "POST", form)
        self.assertEqual(self.hub.current_poll()["id"], first)
        self.call(self.hub.app, "/present", "POST", dict(form, questions="Other? | A | B"))
        self.assertNotEqual(self.hub.current_poll()["id"], first)
        # Answers to old questions, or from nowhere, are left out.
        self.assertEqual(self.hub.on_votes("p1", {"i": first, "r": [{"k": "abcd1234", "a": [0]}]}), 1)
        self.assertEqual(self.hub.on_votes("p1", {"i": "nope", "r": [{"k": "abcd1234", "a": [0]}]}), 0)
        self.assertEqual(self.hub.on_votes("p1", {"i": first, "r": [{"k": "<bad>", "a": [0]}, "junk"]}), 0)
