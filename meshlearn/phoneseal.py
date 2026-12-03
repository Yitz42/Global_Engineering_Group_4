"""Sealed messages on a phone (hubseal.py has the whole story). The school key comes with the lessons, by Wi-Fi or memory
card. With it, the phone seals everything it sends; once a sealed message has come from the hub, unsealed ones that
claim to be from it are refused. The key before the newest is kept a while, for messages the hub sealed with it."""

from __future__ import annotations

import json
import re
from typing import List, Optional, Tuple

from . import protocol

_HEX_KEY = re.compile(r"^[0-9a-f]{%d}$" % (protocol.KEY_BYTES * 2))


class PhoneSeal:
    """Mixed into Phone. Also the messenger's sealer (send_key, key_named, open_keys, heard)."""

    def _seal_setup(self) -> None:
        row = self.db.one("SELECT value FROM settings WHERE key = 'seal'")
        try:
            data = json.loads(row["value"]) if row else {}
        except ValueError:
            data = {}
        self._seal_keys: List[Tuple[str, bytes]] = [(k["n"], bytes.fromhex(k["k"])) for k in data.get("keys", [])
                                                    if isinstance(k, dict) and _HEX_KEY.match(str(k.get("k", "")))]
        strict = self.db.one("SELECT value FROM settings WHERE key = 'seal_strict'")
        self._seal_strict = bool(strict and strict["value"] == "1")
        if hasattr(self.messenger, "send"):
            self.messenger.sealer = self

    def import_seal(self, bundle) -> bool:
        """The school key from a course pack. Returns True if it is new."""
        if not isinstance(bundle, dict) or not _HEX_KEY.match(str(bundle.get("k", ""))):
            return False
        key = bytes.fromhex(bundle["k"])
        name = protocol.key_name(key)
        if self._seal_keys and self._seal_keys[0][0] == name:
            return False
        self._seal_keys = [(name, key)] + [k for k in self._seal_keys if k[0] != name][:1]
        self.db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('seal', ?)",
                        (json.dumps({"keys": [{"n": n, "k": k.hex()} for n, k in self._seal_keys]}),))
        return True

    def sealed(self) -> bool:
        return bool(self._seal_keys)

    # -- the messenger's sealer ----------------------------------------------------------

    def send_key(self, dest: str) -> Optional[Tuple[str, bytes]]:
        return self._seal_keys[0] if self._seal_keys else None

    def key_named(self, name: str) -> Optional[bytes]:
        return next((k for n, k in self._seal_keys if n == name), None)

    def open_keys(self, kid: int) -> List[bytes]:
        return [k for _, k in self._seal_keys if protocol.key_id(k) == kid]

    def heard(self, src: str, key: Optional[bytes]) -> bool:
        if key is not None:
            if not self._seal_strict:
                self._seal_strict = True
                self.db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('seal_strict', '1')")
            return True
        return not self._seal_strict
