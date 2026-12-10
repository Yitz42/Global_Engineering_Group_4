"""The range test, hub side. A phone on a range test sends a ping by radio every so often, with where it is (from
its GPS) and how far that is from where the test started. The hub answers each one with the amount of data the
phone asked for, a checksum of it, and how strong the phone's signal was here. So one walk shows how far the radios
reach, both ways, and how much they can carry at each distance. The phone keeps the full log (android RangeTest.kt);
this page shows what reached this laptop.
"""

from __future__ import annotations

import base64
import hashlib
import math
import os
import time
from typing import List, Optional

from . import protocol
from .web import Request, Response, esc, redirect

MAX_REPLY_PACKETS = 20


def reply_data(packets: int) -> str:
    """Random text that takes about this many radio packets. Random, so compression can't shrink it."""
    packets = max(1, min(MAX_REPLY_PACKETS, packets))
    if packets == 1:
        return ""
    length = (packets - 1) * protocol.CHUNK_BYTES * 4 // 3
    data = base64.b64encode(os.urandom(length)).decode("ascii")[:length]
    while length > 0 and protocol.frame_count(protocol.PONG, {"i": 0, "d": data, "h": "0" * 12}, sealed=True) > packets:
        length -= 40
        data = data[:length]
    return data


def data_hash(data: str) -> str:
    return hashlib.sha256(data.encode("utf-8")).hexdigest()[:12]


def _num(value, lo: float, hi: float) -> Optional[float]:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and lo <= value <= hi else None


class HubRange:
    """Mixed into Hub."""

    def _range_routes(self) -> None:
        self.app.add_route("GET", "/phones/range", self.range_page)
        self.app.add_route("POST", "/phones/range/clear", self.range_clear)

    def on_ping(self, src: str, p: dict) -> None:
        seq = int(p["i"]) if isinstance(p.get("i"), int) else 0
        packets = int(p["r"]) if isinstance(p.get("r"), int) else 1
        signal = self.radio_signal(src)
        data = reply_data(packets)
        reply = {"i": seq, "d": data, "h": data_hash(data), "t": round(time.time(), 1)}
        if signal.get("rssi") is not None:
            reply["rs"] = signal["rssi"]
        if signal.get("snr") is not None:
            reply["sn"] = signal["snr"]
        msg_id = self.messenger.send(src, protocol.PONG, reply)
        self.db.execute(
            "INSERT INTO range_pings (node_id, seq, at, lat, lon, acc, dist, packets, rssi, snr, hops, reply_msg) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (src, seq, time.time(), _num(p.get("la"), -90, 90), _num(p.get("lo"), -180, 180), _num(p.get("ac"), 0, 1e5),
             _num(p.get("dm"), 0, 1e7), max(1, min(MAX_REPLY_PACKETS, packets)), signal.get("rssi"), signal.get("snr"),
             signal.get("hops"), msg_id))

    def radio_signal(self, src: str) -> dict:
        """How strong the last packet from this phone was here, where the radio says (a simulated radio doesn't)."""
        transport = getattr(self.messenger, "transport", None)
        getter = getattr(transport, "last_signal", None)
        return (getter(src) or {}) if getter else {}

    # -- the page ---------------------------------------------------------------------

    def range_page(self, req: Request) -> Response:
        names = self._phone_names()
        rows = [dict(r) for r in self.db.all("SELECT * FROM range_pings ORDER BY at DESC LIMIT 300")]
        status = getattr(self.messenger, "message_status", lambda _m: None)
        far = max((r["dist"] for r in rows if r["dist"] is not None), default=None)
        back = [r for r in rows if status(r["reply_msg"]) == "acked"]
        far_back = max((r["dist"] for r in back if r["dist"] is not None), default=None)
        summary = (f"<div class='kv'><span><span class='k'>Pings heard here</span><strong>{len(rows)}</strong></span>"
                   f"<span><span class='k'>Farthest heard</span><strong>{_metres(far)}</strong></span>"
                   f"<span><span class='k'>Farthest with the reply delivered</span><strong>{_metres(far_back)}</strong></span></div>")
        lines = ""
        for r in rows:
            state = status(r["reply_msg"])
            reply = {"acked": "Delivered", "pending": "Sending", "failed": "Gave up"}.get(state or "", "Sent")
            where = (f"<a href='https://www.openstreetmap.org/?mlat={r['lat']:.6f}&amp;mlon={r['lon']:.6f}#map=16/{r['lat']:.6f}/{r['lon']:.6f}'>"
                     f"{r['lat']:.5f}, {r['lon']:.5f}</a>" if r["lat"] is not None and r["lon"] is not None else "No GPS fix")
            lines += (f"<tr><td class='nowrap'>{time.strftime('%H:%M:%S', time.localtime(r['at']))}</td><td>{esc(names.get(r['node_id'], r['node_id']))}</td>"
                      f"<td class='nowrap'>{_metres(r['dist'])}</td><td>{where}</td>"
                      f"<td class='nowrap'>{'' if r['rssi'] is None else str(r['rssi']) + ' dBm'}{'' if r['snr'] is None else ' · ' + format(r['snr'], '.1f') + ' dB'}</td>"
                      f"<td>{r['packets']}</td><td>{reply}</td></tr>")
        table = ("<div class='scroll'><table class='plain'><thead><tr><th>Time</th><th>Phone</th><th>Distance</th><th>Where</th>"
                 "<th>Signal here</th><th>Reply packets</th><th>Reply</th></tr></thead>"
                 f"<tbody>{lines}</tbody></table></div>" if rows else
                 "<div class='panel'><strong>No pings yet.</strong><p class='small' style='margin:4px 0 0'>On the phone, open the "
                 "MeshLearn app, then <strong>Range test</strong>. Start it next to this laptop, then walk away with the phone.</p></div>")
        clear = ("<form method='post' action='/phones/range/clear' style='margin-top:12px' "
                 "onsubmit=\"return confirm('Clear the range test log on this laptop?')\"><button class='secondary'>Clear this log</button></form>"
                 if rows else "")
        body = (self.phone_tabs("range") + "<section class='panel' style='margin-bottom:16px'>" + summary
                + "<p class='small' style='margin:10px 0 0'>Distance is from where the phone started the test. The phone keeps the full "
                  "log, with whether each reply came back intact, as a CSV file on its memory card.</p></section>" + table + clear)
        return Response(self._page("Phones and radio", body, current="phones", sub="Range test: how far the radios reach"))

    def range_clear(self, req: Request) -> Response:
        self.db.execute("DELETE FROM range_pings")
        return redirect("/phones/range")


def _metres(m: Optional[float]) -> str:
    if m is None or (isinstance(m, float) and math.isnan(m)):
        return "–"
    return f"{m / 1000:.2f} km" if m >= 1000 else f"{m:.0f} m"
