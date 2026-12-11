"""Command line: python -m meshlearn {demo,hub,phone,library} ..."""

from __future__ import annotations

import argparse
import errno
import json
import logging
import os
import signal
import sys
import tempfile
import threading

from .hub import Hub
from .library import run as run_library
from .messenger import Messenger
from .phone import Phone
from .radioports import NoRadioFound, choose_radio_port
from .transport import MeshtasticTransport, UdpSimTransport, parse_peers

SAMPLE_ASSIGNMENT = os.path.join(os.path.dirname(__file__), "sample_assignment.json")


def _add_radio_args(p: argparse.ArgumentParser, default_node: str, default_port: int) -> None:
    g = p.add_argument_group("radio link (pick one)")
    g.add_argument("--radio-ble", metavar="NAME", help="real Meshtastic radio over Bluetooth: its name (e.g. Meshtastic_a8a2) or address")
    g.add_argument("--radio-serial", metavar="DEVICE", nargs="?", const="auto",
                   help="real Meshtastic radio on USB, e.g. /dev/ttyUSB0 or COM3; on its own (or 'auto'), "
                        "finds the radio that is plugged in")
    g.add_argument("--radio-host", metavar="IP", help="real Meshtastic radio over Wi-Fi (TCP), e.g. 192.168.43.20")
    g.add_argument("--radio-channel", type=int, metavar="INDEX",
                   help="real radio: channel index to send on (default: the channel named MeshLearn, else 0, "
                        "the public one)")
    g.add_argument("--radio-hops", type=int, metavar="N", help="real radio: most relays a packet may take (default: the node's)")
    g.add_argument("--sim-node", default=default_node, help=f"simulator: this node's name (default {default_node})")
    g.add_argument("--sim-port", type=int, default=default_port, help=f"simulator: UDP port to listen on (default {default_port})")
    g.add_argument("--sim-peer", action="append", default=[], metavar="NAME=HOST:PORT",
                   help="simulator: another node, e.g. phone-1=127.0.0.1:47002 (repeatable)")
    g.add_argument("--sim-loss", type=float, default=0.0, help="simulator: fraction of packets to drop (0-1)")


class _Stop(Exception):
    """Can't start; the message says what to do."""


def _transport(args):
    if args.radio_ble or args.radio_serial or args.radio_host:
        device = args.radio_serial
        find_port = choose_radio_port if device == "auto" else None
        if device == "auto":
            try:
                device = choose_radio_port()
            except NoRadioFound as exc:
                raise _Stop(str(exc)) from None
            print(f"Found the radio on {device}.")
        try:
            transport = MeshtasticTransport(device=device, host=args.radio_host, ble=args.radio_ble,
                                            channel=args.radio_channel, hop_limit=args.radio_hops, find_port=find_port)
        except RuntimeError as exc:
            raise _Stop(str(exc)) from None
        except Exception as exc:
            where = device or args.radio_host or args.radio_ble
            raise _Stop(f"Couldn't talk to the radio on {where} ({exc}). If another program has it open "
                        "(an earlier hub still running, the Meshtastic app or website), close that and start "
                        "again. Otherwise unplug the radio, plug it back in, and start again.") from None
        print(f"Radio {transport.node_id or '(id unknown)'} on {transport.channel_note}.")
        return transport, 30.0
    return UdpSimTransport(args.sim_node, args.sim_port, parse_peers(args.sim_peer), drop_rate=args.sim_loss), 3.0


def _messenger_factory(transport, db_path, retry_s):
    return lambda handler: Messenger(transport, db_path, handler, retry_s=retry_s)


def _wait_forever(*stoppables):
    stop = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    while not stop.is_set():
        stop.wait(1)
    for s in stoppables:
        s()


def cmd_hub(args) -> int:
    os.makedirs(args.data, exist_ok=True)
    transport, retry = _transport(args)
    hub = Hub(os.path.join(args.data, "hub.db"), _messenger_factory(transport, os.path.join(args.data, "outbox.db"), retry))
    if getattr(args, "no_laptop_pin", False):
        hub.set_setting("pin_on_laptop", "0")
        print("The hub laptop no longer asks for a teacher PIN.")
    hub.messenger.start()
    server = hub.app.serve_in_thread(args.host, args.port)
    url = f"http://localhost:{args.port}"
    print(f"Teacher hub on {url}  (radio node: {transport.node_id or 'unknown'})")
    if args.host not in ("127.0.0.1", "localhost", "::1") and not hub.has_teachers():
        print("Other devices can fetch lessons, but the teacher pages open only on this laptop until you add a teacher "
              "on its Teachers page.")
    if args.open:
        print("Leave this window open while you use MeshLearn. To stop the hub, close it or press Ctrl+C.")
        import webbrowser
        webbrowser.open(url)
    _wait_forever(server.shutdown, hub.messenger.stop)
    return 0


def cmd_phone(args) -> int:
    transport, retry = _transport(args)
    phone = Phone(args.data, args.hub, args.name,
                  _messenger_factory(transport, os.path.join(args.data, "outbox.db"), retry), kiwix_url=args.kiwix_url,
                  batch_s=args.batch_seconds, admin_pin=args.admin_pin)
    phone.start()
    phone.say_hello()
    server = phone.app.serve_in_thread(args.host, args.port)
    print(f"Student site on http://<this phone's hotspot address>:{args.port}  (radio node: {phone.node_id or 'unknown'})")
    _wait_forever(server.shutdown, phone.stop)
    return 0


def cmd_pack(args) -> int:
    """Write the hub's course pack to a folder (e.g. on a microSD card in a card reader)."""
    hub = Hub(os.path.join(args.hub_data, "hub.db"), lambda handler: _NoRadio())
    out = os.path.join(args.out, "assignments") if os.path.basename(os.path.normpath(args.out)) != "assignments" else args.out
    os.makedirs(out, exist_ok=True)
    pack = hub.course_pack()
    for packed in pack:
        with open(os.path.join(out, f"{packed['i']}.json"), "w", encoding="utf-8") as fh:
            json.dump(packed, fh, ensure_ascii=False, indent=1)
    print(f"Wrote {len(pack)} assignments to {out}. The phone loads them when it starts or on 'Reload from card'.")
    return 0


class _NoRadio:
    """Stand-in messenger for offline commands that only read the hub database."""

    def status(self):
        return {"pending": 0, "acked": 0, "failed": 0, "frames_sent": 0}


def cmd_demo(args) -> int:
    """Hub and one phone in a single process, linked by the simulated radio."""
    root = args.data or tempfile.mkdtemp(prefix="meshlearn-demo-")
    hub_dir, phone_dir = os.path.join(root, "hub"), os.path.join(root, "phone")
    os.makedirs(hub_dir, exist_ok=True)
    hub_t = UdpSimTransport("hub", args.sim_port, {"phone-1": ("127.0.0.1", args.sim_port + 1)}, drop_rate=args.loss)
    phone_t = UdpSimTransport("phone-1", args.sim_port + 1, {"hub": ("127.0.0.1", args.sim_port)}, drop_rate=args.loss)
    hub = Hub(os.path.join(hub_dir, "hub.db"), _messenger_factory(hub_t, os.path.join(hub_dir, "outbox.db"), 2.0))
    phone = Phone(phone_dir, "hub", "Demo village phone",
                  _messenger_factory(phone_t, os.path.join(phone_dir, "outbox.db"), 2.0), batch_s=args.batch_seconds)
    hub.messenger.start()
    phone.start()
    hub.add_phone("phone-1", "Demo village phone")
    with open(SAMPLE_ASSIGNMENT, encoding="utf-8") as fh:
        sample = hub.create_assignment(json.load(fh))
    hub_srv = hub.app.serve_in_thread("127.0.0.1", args.hub_port)
    phone_srv = phone.app.serve_in_thread("127.0.0.1", args.phone_port)
    # Like a phone visiting school: copy every assignment over Wi-Fi, no radio...
    copied = phone.sync_from_hub(f"http://127.0.0.1:{args.hub_port}")
    # ...so opening it for students later costs a single radio packet.
    hub.set_open(sample["id"], "phone-1", True)
    if args.showcase:
        from . import showcase
        print("Filling the demo with a full school (this takes about a minute)…")
        counts = showcase.seed(hub, phone)
        try:
            if not hub.catalog.entries:
                hub.catalog.refresh()
            for item in hub.catalog.suggest("en", hub.library_budget(), hub.student_ages()):
                hub.select_item(item)
        except Exception as exc:  # offline: the Card library page offers to download the list later
            print(f"  (Card library list not downloaded: {exc})")
        print(f"  {counts['assignments']} assignments, {counts['students']} students, {counts['submissions']} submissions, "
              f"{counts['graded_by_teacher']} written answers graded.")
    print(f"""
MeshLearn demo running (simulated radio, {args.loss:.0%} packet loss). Data in {root}

  Teacher hub:   http://localhost:{args.hub_port}
  Student phone: http://localhost:{args.phone_port}

The phone copied {copied} assignment over "school Wi-Fi", and the hub has opened
it with a 1-packet radio message. Open the student site, enter a name, and
complete it. Submissions are batched for {args.batch_seconds:g} s before going
by radio. Ctrl+C to stop.
""" + ("""
Showcase: on the student site, type the name Lena, Ana, Bruno, Kofi or Mateus to see
a student who already has work and grades. Every name and answer is made up.
""" if args.showcase else ""))
    _wait_forever(hub_srv.shutdown, phone_srv.shutdown, hub.messenger.stop, phone.stop)
    return 0


def cmd_radio_test(args) -> int:
    from .radiotest import run
    return run(args.a, args.b, args.channel, args.hops, args.timeout, args.retry)


def cmd_library(args) -> int:
    if args.from_hub:
        return _library_from_hub(args)
    if args.sd_gb is None:
        print("Give --sd-gb (card size), or --from-hub to use the selection made on the hub's Card library page.",
              file=sys.stderr)
        return 2
    ages = [a.strip() for a in args.ages.split(",") if a.strip()]
    return run_library(args.sd_gb, args.lang, args.dest, reserve_gb=args.reserve_gb, dry_run=args.dry_run, ages=ages)


def _library_from_hub(args) -> int:
    """Download the collections the teacher chose on the hub's Card library page."""
    from .catalog import DownloadJob, remaining_bytes

    hub = Hub(os.path.join(args.from_hub, "hub.db"), lambda handler: _NoRadio())
    items = hub.selection()
    if not items:
        print("Nothing is chosen yet. Pick collections on the hub's Card library page first.", file=sys.stderr)
        return 1
    dest = os.path.dirname(os.path.normpath(args.dest)) if os.path.basename(os.path.normpath(args.dest)) == "library" else args.dest
    for item in items:
        print(f"  {item['size'] / 1e9:8.2f} GB  {item['title']}")
    print(f"  {remaining_bytes(items, dest) / 1e9:8.2f} GB  still to download into {os.path.join(dest, 'library')}")
    if args.dry_run:
        return 0
    job = DownloadJob(items, dest)
    job.start()
    while job.is_alive():
        job.join(5)
        p = job.progress()
        print(f"  {p['done'] / 1e9:.2f} / {p['total'] / 1e9:.2f} GB  {p['current']}")
    p = job.progress()
    if p["state"] != "done":
        print(f"Stopped: {p['error'] or p['state']}. Run again to resume.", file=sys.stderr)
        return 1
    print("Done. The phone's Library page lists everything.")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m meshlearn", description="Offline assignments and library over a LoRa mesh.")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    d = sub.add_parser("demo", help="run a hub and a phone together with a simulated radio")
    d.add_argument("--hub-port", type=int, default=8000)
    d.add_argument("--phone-port", type=int, default=8080)
    d.add_argument("--sim-port", type=int, default=47001)
    d.add_argument("--loss", type=float, default=0.2, help="fraction of radio packets to drop (default 0.2)")
    d.add_argument("--data", help="folder for demo data (default: a temporary folder)")
    d.add_argument("--batch-seconds", type=float, default=3.0, help="how long the phone collects submissions before sending")
    d.add_argument("--showcase", action="store_true",
                   help="fill the demo with a realistic school: courses, 13 students, graded work, comprehension")
    d.set_defaults(func=cmd_demo)

    h = sub.add_parser("hub", help="run the teacher hub")
    h.add_argument("--data", default="hub-data", help="folder for the hub database")
    h.add_argument("--host", default="127.0.0.1", help="use 0.0.0.0 to reach the dashboard from other devices")
    h.add_argument("--port", type=int, default=8000)
    h.add_argument("--open", action="store_true", help="open the hub in the web browser once it is running")
    h.add_argument("--no-laptop-pin", action="store_true", help="stop asking for a teacher PIN on the hub laptop itself")
    _add_radio_args(h, "hub", 47001)
    h.set_defaults(func=cmd_hub)

    p = sub.add_parser("phone", help="run the student phone server")
    p.add_argument("--data", required=True, help="folder on the microSD card, e.g. ~/storage/external-1/meshlearn")
    p.add_argument("--hub", required=True, help="the hub's radio node id (e.g. !a1b2c3d4, or 'hub' in the simulator)")
    p.add_argument("--name", default="Student phone", help="name shown to the teacher")
    p.add_argument("--host", default="0.0.0.0", help="address to serve on (0.0.0.0 = every network, incl. the hotspot)")
    p.add_argument("--port", type=int, default=8080)
    p.add_argument("--kiwix-url", default="", help="where kiwix-serve runs, e.g. http://127.0.0.1:8090, to open .zim files")
    p.add_argument("--batch-seconds", type=float, default=120.0,
                   help="collect submissions this long so several share radio packets (default 120)")
    p.add_argument("--admin-pin", default="", help="PIN that lets a teacher load assignments from another device")
    _add_radio_args(p, "phone-1", 47002)
    p.set_defaults(func=cmd_phone)

    pk = sub.add_parser("pack", help="write the course pack (every assignment) to a folder or memory card")
    pk.add_argument("--hub-data", default="hub-data", help="the hub's data folder")
    pk.add_argument("--out", required=True, help="the phone's MeshLearn folder on the card, e.g. /Volumes/SDCARD/.../meshlearn")
    pk.set_defaults(func=cmd_pack)

    rt = sub.add_parser("radio-test", help="send MeshLearn messages between two real radios plugged into this computer")
    rt.add_argument("--a", required=True, metavar="DEVICE", help="radio playing the hub, e.g. /dev/ttyUSB0")
    rt.add_argument("--b", required=True, metavar="DEVICE", help="radio playing the phone, e.g. /dev/ttyUSB1")
    rt.add_argument("--channel", type=int, default=0, metavar="INDEX", help="channel index on both radios (use a private one)")
    rt.add_argument("--hops", type=int, metavar="N", help="most relays a packet may take (0 = direct only)")
    rt.add_argument("--timeout", type=float, default=300, help="seconds to wait for each message (default 300)")
    rt.add_argument("--retry", type=float, default=30, help="seconds before the first resend (default 30)")
    rt.set_defaults(func=cmd_radio_test)

    lib = sub.add_parser("library", help="download open content sized to an SD card")
    lib.add_argument("--sd-gb", type=float, help="card size printed on the label, in GB")
    lib.add_argument("--from-hub", metavar="HUB_DATA", help="download the selection made on the hub's Card library page")
    lib.add_argument("--lang", default="en", choices=["en", "pt", "de"])
    lib.add_argument("--dest", required=True, help="the phone's library folder, e.g. /Volumes/SDCARD/meshlearn/library")
    lib.add_argument("--reserve-gb", type=float, default=2.0, help="space to leave free (default 2)")
    lib.add_argument("--ages", default="lower,upper",
                     help="students' age groups: early (5-8), primary (9-11), lower (12-14), upper (15-18), adult; "
                          "comma-separated (default lower,upper)")
    lib.add_argument("--dry-run", action="store_true", help="show the plan without downloading")
    lib.set_defaults(func=cmd_library)

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    try:
        return args.func(args)
    except _Stop as exc:
        print(exc, file=sys.stderr)
        return 1
    except OSError as exc:
        if exc.errno != errno.EADDRINUSE:
            raise
        other_ports = {
            "demo": "demo --hub-port 8100 --phone-port 8180 --sim-port 47101",
            "hub": "hub --port 8100 --sim-port 47101",
            "phone": "phone --port 8180 --sim-port 47102 " + " ".join(
                a for a in (f"--data {args.data}", f"--hub {args.hub}") if "None" not in a) if args.command == "phone" else "",
        }.get(args.command, "")
        print("A port MeshLearn needs is already in use, probably by another MeshLearn demo, hub or phone "
              "that is still running. (The demo already includes a teacher hub at http://localhost:8000.)\n"
              "Stop the other one with Ctrl+C in its terminal" + (f", or pick other ports:\n  python3 -m meshlearn {other_ports}"
                                                                 if other_ports else "."), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
