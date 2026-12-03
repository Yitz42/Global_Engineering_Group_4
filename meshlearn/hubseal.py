"""Sealed messages on the hub: the school's own key, on top of the radio channel's (protocol.py says how).

Every radio on a Meshtastic channel shares its key, and the default channel's key is public, so anyone with a radio in
range could read answers and names, or fake a phone's answers. With sealing on, the hub makes a school key that goes
to phones only with their lessons, by Wi-Fi or memory card, never by radio. A phone with the key seals everything it
sends; the hub seals to each phone once it has heard a sealed message from it, and from then on refuses anything
unsealed that claims to come from that phone. A new key can be made at any time; the old ones still open messages
from phones that have not had their lessons since.
"""

from __future__ import annotations

import secrets
import time
from typing import List, Optional, Tuple
from urllib.parse import urlencode

from . import protocol
from .web import Request, Response, esc, redirect


class HubSeal:
    """Mixed into Hub. Also the messenger's sealer (send_key, key_named, open_keys, heard)."""

    def _seal_setup(self) -> None:
        for sql in ("ALTER TABLE phones ADD COLUMN seal_key TEXT", "ALTER TABLE phones ADD COLUMN seal_strict INTEGER NOT NULL DEFAULT 0",
                    "ALTER TABLE phones ADD COLUMN seal_refused INTEGER NOT NULL DEFAULT 0"):
            try:
                self.db.execute(sql)
            except Exception:
                pass   # already there
        self._load_keys()
        if hasattr(self.messenger, "send"):
            self.messenger.sealer = self
        self.app.add_route("POST", "/phones/seal", self.seal_turn_on)
        self.app.add_route("POST", "/phones/seal/allow", self.seal_allow)

    # -- keys -------------------------------------------------------------------------

    def _load_keys(self) -> None:
        rows = self.db.all("SELECT name, key, current FROM seal_keys ORDER BY made")
        self._keys = {r["name"]: bytes.fromhex(r["key"]) for r in rows}
        current = [r["name"] for r in rows if r["current"]]
        self._current = current[-1] if current else ""

    def sealing(self) -> bool:
        return bool(self._current)

    def new_seal_key(self) -> str:
        key = secrets.token_bytes(protocol.KEY_BYTES)
        name = protocol.key_name(key)
        self.db.execute("UPDATE seal_keys SET current = 0")
        self.db.execute("INSERT OR REPLACE INTO seal_keys (name, key, made, current) VALUES (?, ?, ?, 1)", (name, key.hex(), time.time()))
        self._load_keys()
        return name

    def seal_bundle(self) -> Optional[dict]:
        """What phones get with their lessons (Wi-Fi and memory card only)."""
        return {"n": self._current, "k": self._keys[self._current].hex()} if self._current else None

    # -- the messenger's sealer ------------------------------------------------------------

    def send_key(self, dest: str) -> Optional[Tuple[str, bytes]]:
        if not self._keys:
            return None
        row = self.db.one("SELECT seal_key FROM phones WHERE node_id = ?", (dest,))
        name = row["seal_key"] if row else None
        return (name, self._keys[name]) if name in self._keys else None

    def key_named(self, name: str) -> Optional[bytes]:
        return self._keys.get(name)

    def open_keys(self, kid: int) -> List[bytes]:
        return [k for k in self._keys.values() if protocol.key_id(k) == kid]

    def heard(self, src: str, key: Optional[bytes]) -> bool:
        if key is not None:
            self.db.execute("INSERT OR IGNORE INTO phones (node_id, name) VALUES (?, ?)", (src, src))
            self.db.execute("UPDATE phones SET seal_key = ?, seal_strict = 1 WHERE node_id = ?", (protocol.key_name(key), src))
            return True
        row = self.db.one("SELECT seal_strict FROM phones WHERE node_id = ?", (src,))
        if row and row["seal_strict"]:
            self.db.execute("UPDATE phones SET seal_refused = seal_refused + 1 WHERE node_id = ?", (src,))
            return False
        return True

    # -- the Phones page ---------------------------------------------------------------------

    def seal_panel(self) -> str:
        if not self.sealing():
            return ("<section class='panel' aria-labelledby='seal' style='margin-top:12px'><h2 id='seal'>Seal messages</h2>"
                    "<p class='small'>Anyone with a radio on the same channel can read MeshLearn messages, and on the public "
                    "channel anyone at all. Sealing locks answers, names and marks with the school's own key, and stops anyone "
                    "faking a phone's answers.</p><p class='small'>Phones get the key with their next lessons by Wi-Fi or memory card; "
                    "until then they keep working as now. Each message gets about 9 bytes longer. Anyone on the hub's Wi-Fi "
                    "can fetch lessons, and so the key: keep the Wi-Fi password for the school.</p>"
                    "<form method='post' action='/phones/seal'><button>Seal messages</button></form></section>")
        phones = self.db.all("SELECT node_id, name, seal_key, seal_strict, seal_refused FROM phones ORDER BY name")
        sealed = [p for p in phones if p["seal_key"] == self._current]
        old = [p for p in phones if p["seal_key"] and p["seal_key"] != self._current]
        rows = ""
        for p in phones:
            if p["seal_key"] == self._current:
                state = "Sealed"
            elif p["seal_key"]:
                state = "Sealed with an older key: gets the new one with its next lessons"
            else:
                state = "Not sealed yet: gets the key with its next lessons by Wi-Fi or memory card"
            refused = ""
            if p["seal_refused"]:
                refused = (f"<span class='small'>Refused {p['seal_refused']} unsealed message{'' if p['seal_refused'] == 1 else 's'} "
                           "claiming to be from it. If the phone was reset, give it its lessons again, or:</span>"
                           f"<form method='post' action='/phones/seal/allow'><input type='hidden' name='node' value='{esc(p['node_id'])}'>"
                           "<button class='secondary tiny'>Accept unsealed from it until it seals again</button></form>")
            rows += f"<div><span class='grow'><strong>{esc(p['name'])}</strong><span class='small'>{state}</span>{refused}</span></div>"
        return ("<section class='panel' aria-labelledby='seal' style='margin-top:12px'><h2 id='seal'>Sealed messages</h2>"
                f"<p class='small'>{len(sealed)} of {len(phones)} phone{'' if len(phones) == 1 else 's'} sealed with the current key "
                f"({esc(self._current)}){f', {len(old)} with an older one' if old else ''}.</p>"
                + (f"<div class='list'>{rows}</div>" if rows else "")
                + "<details style='margin-top:10px'><summary>Make a new key</summary><p class='small'>If a phone was lost or stolen, "
                  "make a new key and give every other phone its lessons again. Messages from phones with the old key are still "
                  "opened until then.</p><form method='post' action='/phones/seal'><button class='secondary'>Make a new key</button>"
                  "</form></details></section>")

    def seal_turn_on(self, req: Request) -> Response:
        first = not self.sealing()
        self.new_seal_key()
        msg = ("Sealing is on. Give each phone its lessons by Wi-Fi or memory card to give it the key." if first else
               "Made a new key. Give each phone its lessons again to give it the new key.")
        return redirect("/phones?" + urlencode({"msg": msg}))

    def seal_allow(self, req: Request) -> Response:
        self.db.execute("UPDATE phones SET seal_key = NULL, seal_strict = 0, seal_refused = 0 WHERE node_id = ?", (req.form.get("node", ""),))
        return redirect("/phones")
