"""Ways to move frames between nodes.

* UdpSimTransport: a simulated radio on one computer (UDP on localhost), with
  optional packet loss and delay, so the whole system can be demoed without
  hardware.
* MeshtasticTransport: real LoRa radios running Meshtastic firmware, reached
  over Bluetooth, USB serial or Wi-Fi (TCP). Requires `pip install meshtastic`.
"""

from __future__ import annotations

import logging
import random
import socket
import threading
import time
from typing import Callable, Dict, Optional, Tuple

log = logging.getLogger(__name__)

FrameHandler = Callable[[bytes, str], None]


class Transport:
    """Sends single frames to a named node and reports frames received."""

    node_id: str = ""

    def last_signal(self, src: str) -> dict:
        """The last packet from src as the radio heard it: rssi (dBm), snr (dB), hops. Empty where unknown."""
        return {}

    def problem(self) -> str:
        """Why nothing can be sent right now (the radio was unplugged...), or "" when all is well."""
        return ""

    def start(self, on_frame: FrameHandler) -> None:
        raise NotImplementedError

    def send(self, frame: bytes, dest: str) -> None:
        raise NotImplementedError

    def close(self) -> None:
        pass


class _Pacer:
    """Keeps a minimum gap between transmissions, as a real radio needs."""

    def __init__(self, min_interval_s: float):
        self.min_interval_s = min_interval_s
        self._last = 0.0
        self._lock = threading.Lock()

    def wait(self) -> None:
        with self._lock:
            gap = self.min_interval_s - (time.monotonic() - self._last)
            if gap > 0:
                time.sleep(gap)
            self._last = time.monotonic()


def parse_peers(specs) -> Dict[str, Tuple[str, int]]:
    """Turn ["hub=127.0.0.1:47001", ...] into {"hub": ("127.0.0.1", 47001)}."""
    peers = {}
    for spec in specs or []:
        name, _, addr = spec.partition("=")
        host, _, port = addr.rpartition(":")
        if not name or not port:
            raise ValueError(f"bad peer spec {spec!r}; expected name=host:port")
        peers[name] = (host or "127.0.0.1", int(port))
    return peers


class UdpSimTransport(Transport):
    """Simulated mesh: each node is a UDP port; drop_rate imitates lost packets."""

    def __init__(
        self,
        node_id: str,
        listen_port: int,
        peers: Dict[str, Tuple[str, int]],
        drop_rate: float = 0.0,
        latency_s: float = 0.0,
        min_interval_s: float = 0.0,
        seed: Optional[int] = None,
    ):
        self.node_id = node_id
        self.listen_port = listen_port
        self.peers = dict(peers)
        self.drop_rate = drop_rate
        self.latency_s = latency_s
        self._pacer = _Pacer(min_interval_s)
        self._rng = random.Random(seed)
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.bind(("127.0.0.1", listen_port))
        self._sock.settimeout(0.5)
        self._running = False
        self._thread: Optional[threading.Thread] = None

    def start(self, on_frame: FrameHandler) -> None:
        self._running = True

        def loop():
            while self._running:
                try:
                    data, _ = self._sock.recvfrom(2048)
                except socket.timeout:
                    continue
                except OSError:
                    break
                name_len = data[0]
                src = data[1:1 + name_len].decode("utf-8", "replace")
                frame = data[1 + name_len:]
                try:
                    on_frame(frame, src)
                except Exception:  # keep the radio loop alive whatever the handler does
                    log.exception("frame handler failed")

        self._thread = threading.Thread(target=loop, name=f"udp-{self.node_id}", daemon=True)
        self._thread.start()

    def send(self, frame: bytes, dest: str) -> None:
        if dest not in self.peers:
            raise KeyError(f"unknown peer {dest!r}")
        self._pacer.wait()
        if self._rng.random() < self.drop_rate:
            log.debug("sim: dropped frame to %s", dest)
            return
        name = self.node_id.encode("utf-8")
        datagram = bytes([len(name)]) + name + frame
        if self.latency_s:
            time.sleep(self.latency_s)
        self._sock.sendto(datagram, self.peers[dest])

    def close(self) -> None:
        self._running = False
        try:
            self._sock.close()
        except OSError:
            pass


class MeshtasticTransport(Transport):
    """Real LoRa radios running Meshtastic firmware.

    Connect with `ble="Meshtastic_a8a2"` (Bluetooth name or address: how the
    student phone reaches its radio), `device="/dev/ttyUSB0"` (USB serial: how
    the hub laptop does) or `host="192.168.43.20"` (a Wi-Fi node). Frames go
    on Meshtastic's PRIVATE_APP port, so normal chat traffic is untouched.
    Node ids are Meshtastic ids such as "!a1b2c3d4".

    min_interval_s paces transmissions; on the default LongFast preset a gap of
    a few seconds keeps the radio's queue from overflowing.

    channel is the node's channel index to send on. Use a private channel (its own
    key) rather than 0, the public default, so other people's mesh doesn't carry
    MeshLearn traffic. None picks the channel named MeshLearn, else 0. hop_limit
    caps relays (0 = direct only; None = the node's setting).
    """

    RECONNECT_S = 5.0   # how often to look for a radio that went away

    def __init__(self, device: Optional[str] = None, host: Optional[str] = None, min_interval_s: float = 3.0,
                 channel: Optional[int] = None, hop_limit: Optional[int] = None, ble: Optional[str] = None,
                 find_port: Optional[Callable[[], str]] = None):
        """find_port, for a radio found by looking (--radio-serial auto), finds it again after it was unplugged:
        Windows may give it a new COM port."""
        try:
            from pubsub import pub  # installed with meshtastic
            try:
                from meshtastic.protobuf import portnums_pb2  # meshtastic >= 2.3
            except ImportError:  # older releases
                from meshtastic import portnums_pb2  # type: ignore
        except ImportError as exc:
            raise RuntimeError("Real radios need the meshtastic package: pip install meshtastic") from exc

        self._pub = pub
        self._port = portnums_pb2.PortNum.PRIVATE_APP
        self._port_name = "PRIVATE_APP"
        self._pacer = _Pacer(min_interval_s)
        self.channel = channel
        self.hop_limit = hop_limit
        self._ble, self._host, self._device, self._find_port = ble, host, device, find_port
        self._down_since: Optional[float] = None
        self._why = ""
        self._closed = False
        self._state_lock = threading.Lock()
        self.reconnects = 0
        self._iface = self._open()
        self.node_id = self._node_id(self._iface)
        if channel is None:
            from .radioports import meshlearn_channel
            found = meshlearn_channel(getattr(getattr(self._iface, "localNode", None), "channels", None))
            self.channel = 0 if found is None else found
            self.channel_note = (f"channel {found}, named MeshLearn" if found is not None else
                                 "channel 0, the public one: this radio has no channel named MeshLearn "
                                 "(docs/hardware.md shows how to add one)")
        else:
            self.channel_note = f"channel {channel}"
        self._on_frame: Optional[FrameHandler] = None
        self._signals: Dict[str, dict] = {}

    def _open(self):
        if self._ble:
            return _ble_interface()(self._ble)
        if self._host:
            from meshtastic.tcp_interface import TCPInterface
            return TCPInterface(hostname=self._host)
        from meshtastic.serial_interface import SerialInterface
        return SerialInterface(devPath=self._device)

    @staticmethod
    def _node_id(iface) -> str:
        return ((iface.getMyNodeInfo() or {}).get("user") or {}).get("id", "")

    def start(self, on_frame: FrameHandler) -> None:
        self._on_frame = on_frame
        self._pub.subscribe(self._receive, "meshtastic.receive")
        self._pub.subscribe(self._lost, "meshtastic.connection.lost")

    def last_signal(self, src: str) -> dict:
        return dict(self._signals.get(src) or {})

    # -- losing the radio and finding it again ------------------------------------------------
    # Meshtastic notices a USB cable pulled out (or a radio switched off, or Bluetooth or Wi-Fi
    # dropping) but never reconnects by itself, so the hub would go on saying all is well while
    # nothing gets through. Instead: say so, hold messages back, and keep trying to reopen it.

    def problem(self) -> str:
        if self._down_since is None:
            connected = getattr(self._iface, "isConnected", None)
            if connected is not None and hasattr(connected, "is_set") and not connected.is_set():
                self._went_down()  # a lost-connection notice that never came
        since = self._down_since
        if since is None:
            return ""
        when = time.strftime("%I:%M %p", time.localtime(since)).lstrip("0")
        what = ("The radio was unplugged or switched off" if not (self._ble or self._host) else
                "Lost the connection to the radio")
        return f"{what} at {when}. " + (f"{self._why} " if self._why else "") + \
            "The hub keeps trying, and sends what is waiting once it is back."

    def _lost(self, interface=None) -> None:
        if interface is not None and interface is not self._iface:
            return  # another radio in this process, or the one we already replaced
        self._went_down()

    def _went_down(self) -> None:
        with self._state_lock:
            if self._closed or self._down_since is not None:
                return
            self._down_since = time.time()
        log.warning("Lost the radio. Plug it back in (or switch it on): the hub reconnects by itself.")
        threading.Thread(target=self._reconnect, name="radio-reconnect", daemon=True).start()

    def _reconnect(self) -> None:
        self._close_iface(self._iface)
        while not self._closed:
            time.sleep(self.RECONNECT_S)
            if self._closed:
                return
            try:
                if self._find_port:
                    self._device = self._find_port()
                iface = self._open()
                node_id = self._node_id(iface)
            except Exception as exc:
                why = str(exc) if exc.__class__.__name__ == "NoRadioFound" and "More than one" in str(exc) else ""
                self._why = why
                log.debug("radio not back yet: %s", exc)
                continue
            if self._closed:
                self._close_iface(iface)
                return
            if node_id and self.node_id and node_id != self.node_id:
                log.warning("A different radio (%s) is plugged in now, instead of %s. Phones set up for %s "
                            "won't reach it until their settings say %s.", node_id, self.node_id, self.node_id, node_id)
            self.node_id = node_id or self.node_id
            self._iface = iface
            self._why = ""
            self.reconnects += 1
            with self._state_lock:
                self._down_since = None
            log.warning("The radio is back%s.", f" on {self._device}" if self._device else "")
            return

    def _close_iface(self, iface) -> None:
        # Closing a dead link can hang (Bluetooth especially), so don't wait more than a few seconds.
        closer = threading.Thread(target=iface.close, name="radio-close", daemon=True)
        closer.start()
        closer.join(timeout=5)

    def _receive(self, packet, interface=None):
        if interface is not None and interface is not self._iface:
            return  # another radio open in this process (radio-test opens two)
        decoded = packet.get("decoded") or {}
        if decoded.get("portnum") != self._port_name or self._on_frame is None:
            return
        payload = decoded.get("payload")
        if isinstance(payload, (bytes, bytearray)):
            src = packet.get("fromId") or ""
            signal = {"rssi": packet.get("rxRssi"), "snr": packet.get("rxSnr")}
            if isinstance(packet.get("hopStart"), int) and isinstance(packet.get("hopLimit"), int):
                signal["hops"] = packet["hopStart"] - packet["hopLimit"]
            self._signals[src] = {k: v for k, v in signal.items() if isinstance(v, (int, float))}
            try:
                self._on_frame(bytes(payload), src)
            except Exception:
                log.exception("frame handler failed")

    def send(self, frame: bytes, dest: str) -> None:
        if self._down_since is not None:
            raise RuntimeError("the radio is not connected")
        self._pacer.wait()
        self._iface.sendData(frame, destinationId=dest, portNum=self._port, wantAck=True,
                             channelIndex=self.channel, hopLimit=self.hop_limit)

    def close(self) -> None:
        self._closed = True
        for handler, topic in ((self._receive, "meshtastic.receive"), (self._lost, "meshtastic.connection.lost")):
            try:
                self._pub.unsubscribe(handler, topic)
            except Exception:
                pass
        self._close_iface(self._iface)


def _ble_interface():
    """Meshtastic's BLEInterface, with one write to the radio at a time.

    The library writes from several threads (its reader sends a heartbeat when
    it connects, a timer sends more). On macOS, Bluetooth tracks one pending
    write per characteristic, so when two overlap one never completes. If that
    one belonged to the reader thread, nothing is ever received again, though
    the radio keeps saying it has data. Found on the bench with meshtastic 2.7.
    """
    from meshtastic.ble_interface import BLEInterface

    class SerializedBLEInterface(BLEInterface):
        _write_lock = threading.Lock()

        def _sendToRadioImpl(self, toRadio):
            with self._write_lock:
                super()._sendToRadioImpl(toRadio)

    return SerializedBLEInterface
