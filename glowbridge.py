#!/usr/bin/env python3
"""Read-only HomePod playback monitor for pyatv 0.18.0."""
import argparse
import asyncio
from datetime import datetime, timezone
import hashlib
import hmac
from importlib.metadata import version
import ipaddress
import json
import logging
import math
import os
import secrets
import sys
import time

import pyatv
from pyatv import exceptions
from pyatv.const import Protocol
from pyatv.protocols.mrp import protobuf as pb
from pyatv.storage.file_storage import FileStorage

MRP_EVENTS = (
    pb.SET_STATE_MESSAGE,
    pb.UPDATE_CONTENT_ITEM_MESSAGE,
    pb.SET_NOW_PLAYING_CLIENT_MESSAGE,
    pb.SET_NOW_PLAYING_PLAYER_MESSAGE,
    pb.REMOVE_CLIENT_MESSAGE,
    pb.REMOVE_PLAYER_MESSAGE,
)


def field(message, name):
    if message is not None and message.HasField(name):
        value = getattr(message, name)
        return None if isinstance(value, float) and not math.isfinite(value) else value
    return None


class Journal:
    def __init__(self, output, titles):
        self.output = output
        self.titles = titles
        self.key = secrets.token_bytes(32)
        self.started = time.monotonic()
        self.phase = None

    def token(self, value):
        if not value:
            return None
        return hmac.new(self.key, value.encode(), hashlib.sha256).hexdigest()[:16]

    def write(self, event, **data):
        record = {
            "utc": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "seconds": round(time.monotonic() - self.started, 3),
            "event": event,
            "phase": self.phase,
            **data,
        }
        print(json.dumps(record, allow_nan=False), file=self.output, flush=True)


class Monitor:
    def __init__(self, journal):
        self.journal = journal
        self.lost = asyncio.Event()
        self.changed = asyncio.Event()
        self.mrp = None

    def connection_lost(self, error):
        self.journal.write("connection_lost", error=type(error).__name__)
        self.lost.set()
        self.changed.set()

    def connection_closed(self):
        self.lost.set()
        self.changed.set()

    async def raw_event(self, message):
        payload = pb.extract_inner(message)
        path = getattr(payload, "playerPath", None)
        client = getattr(path, "client", getattr(payload, "client", None))
        player = getattr(path, "player", None)
        queue = getattr(payload, "playbackQueue", None)
        items = getattr(payload, "contentItems", getattr(queue, "contentItems", ()))
        self.journal.write(
            "mrp", message=pb.ProtocolMessage.Type.Name(message.type),
            client=field(client, "bundleIdentifier"),
            player=self.journal.token(field(player, "identifier")),
            items=[
                {"item": self.journal.token(item.identifier),
                 "media_type": field(item.metadata, "mediaType"),
                 "media_subtype": field(item.metadata, "mediaSubType")}
                for item in items[:16]
            ],
        )
        self.changed.set()

    async def sample(self, device):
        playing = await device.metadata.playing()
        try:
            app = device.metadata.app
        except exceptions.NotSupportedError:
            app = None
        content = playing.content_identifier or ""
        # Spotify's observed identifier is a URI plus an opaque instance suffix.
        stable, separator, suffix = content.partition("#") if content.startswith("spotify:") else (content, "", "")
        data = {
            "state": playing.device_state.name,
            "media_type": playing.media_type.name,
            "position_seconds": playing.position,
            "duration_seconds": playing.total_time,
            "app": app.identifier if app else None,
            "app_label": app.name if app else None,
            "track": self.journal.token(stable),
            "content": self.journal.token(content),
            "suffix": self.journal.token(suffix) if separator else None,
        }
        if self.journal.titles:
            data.update(title=playing.title, artist=playing.artist, album=playing.album)
        if self.mrp:
            state = self.mrp.psm.playing
            md = state.metadata
            data.update(
                player=self.journal.token(state.identifier),
                item=self.journal.token(state.item_identifier),
                mrp_media_type=field(md, "mediaType"),
                mrp_media_subtype=field(md, "mediaSubType"),
                rate=field(md, "playbackRate"),
                artwork_flag=field(md, "artworkAvailable"),
                artwork_reference=self.journal.token(self.mrp.artwork_id),
                artwork_url_advertised=bool(field(md, "artworkURL")),
            )
        self.journal.write("sample", **data)

    async def artwork(self):
        if self.mrp is None:
            self.journal.write("artwork", result="mrp_unavailable")
            return
        before = self.mrp.psm.playing
        context = (before.parent.bundle_identifier, before.identifier, before.item_identifier)
        if not before.item_identifier:
            self.journal.write("artwork", result="no_active_item")
            return
        try:
            # Bypass pyatv's URL and cache paths. Request bytes from HomePod only.
            image = await asyncio.wait_for(self.mrp._fetch_local_artwork(256, -1), 4)
            after = self.mrp.psm.playing
            if context != (after.parent.bundle_identifier, after.identifier, after.item_identifier):
                self.journal.write("artwork", result="item_changed_during_request")
            elif image and image.bytes:
                self.journal.write(
                    "artwork", result="bytes", item=self.journal.token(context[2]),
                    sha256=hashlib.sha256(image.bytes).hexdigest(), size=len(image.bytes),
                    width=image.width, height=image.height,
                )
            else:
                self.journal.write("artwork", result="no_bytes")
        except Exception as error:
            self.journal.write("artwork", result="error", error=type(error).__name__)


async def capture(args, journal):
    loop = asyncio.get_running_loop()
    storage = FileStorage.default_storage(loop)
    if args.storage:
        storage = FileStorage(args.storage, loop)
    await storage.load()  # Read the existing pairing. Never save settings.
    monitor = None
    artwork_task = None
    stop = asyncio.Event()

    def read_marker():
        nonlocal artwork_task
        line = sys.stdin.readline()
        if not line:
            loop.remove_reader(sys.stdin)
            return
        label = line.strip()
        if label == "quit":
            stop.set()
        elif label == "art":
            if monitor and not monitor.lost.is_set() and (not artwork_task or artwork_task.done()):
                artwork_task = asyncio.create_task(monitor.artwork())
            else:
                journal.write("artwork", result="unavailable_or_busy")
        elif label:
            journal.phase = label
            journal.write("mark")
            if monitor:
                monitor.changed.set()

    if sys.stdin.isatty():
        loop.add_reader(sys.stdin, read_marker)
    deadline = loop.time() + args.seconds if args.seconds else math.inf
    identity = None
    failures = 0
    captured = False
    try:
        while not stop.is_set() and loop.time() < deadline:
            device = None
            monitor = Monitor(journal)
            try:
                matches = await pyatv.scan(
                    loop, timeout=min(3, max(0.1, deadline - loop.time())),
                    hosts=[args.host] if args.host and failures == 0 else None,
                    protocol=Protocol.AirPlay, storage=storage, identifier=identity,
                )
                devices = [target for target in matches if identity or target.name == args.name]
                if len(devices) != 1:
                    if len(devices) > 1:
                        raise RuntimeError("ambiguous_target")
                    raise LookupError("target_not_discovered")
                device = await asyncio.wait_for(
                    pyatv.connect(devices[0], loop, protocol=Protocol.AirPlay, storage=storage), 12,
                )
                identity = devices[0].identifier
                device.listener = monitor
                monitor.mrp = device.metadata.get(Protocol.MRP)
                if monitor.mrp is None:
                    raise RuntimeError("mrp_metadata_unavailable")
                for kind in MRP_EVENTS:
                    monitor.mrp.psm.protocol.listen_to(kind, monitor.raw_event)
                journal.write("connected", model=device.device_info.model.name,
                              reported_version=device.device_info.version)
                failures = 0
                while not monitor.lost.is_set() and not stop.is_set() and loop.time() < deadline:
                    monitor.changed.clear()
                    await asyncio.wait_for(monitor.sample(device), 5)
                    captured = True
                    if args.once:
                        if args.artwork:
                            await monitor.artwork()
                        return 0
                    wake = [asyncio.create_task(event.wait()) for event in (stop, monitor.changed)]
                    try:
                        await asyncio.wait(
                            wake, timeout=min(args.interval, max(0, deadline - loop.time())),
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                    finally:
                        for task in wake:
                            task.cancel()
                        await asyncio.gather(*wake, return_exceptions=True)
            except (exceptions.AuthenticationError, exceptions.NoCredentialsError,
                    exceptions.InvalidCredentialsError, exceptions.ConnectionFailedError,
                    exceptions.ConnectionLostError, exceptions.ProtocolError,
                    exceptions.OperationTimeoutError, OSError, TimeoutError,
                    LookupError, RuntimeError) as error:
                journal.write("capture_error", error=type(error).__name__,
                              reason=error.args[0] if type(error) in (LookupError, RuntimeError)
                              and error.args and error.args[0] in {
                                  "ambiguous_target", "target_not_discovered",
                                  "mrp_metadata_unavailable",
                              } else None)
                if args.once:
                    return 1
            finally:
                if artwork_task and not artwork_task.done():
                    artwork_task.cancel()
                    await asyncio.gather(artwork_task, return_exceptions=True)
                if device:
                    await asyncio.gather(*device.close(), return_exceptions=True)
                monitor = None
            # Retry from the pinned receiver identifier after the first connection.
            failures += 1
            delay = min(2 ** min(failures, 5), max(0, deadline - loop.time()))
            journal.write("retry", delay_seconds=round(delay, 2))
            try:
                await asyncio.wait_for(stop.wait(), delay)
            except TimeoutError:
                pass
        return 0 if captured or stop.is_set() else 1
    finally:
        if sys.stdin.isatty():
            loop.remove_reader(sys.stdin)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--name", default="HomePod")
    parser.add_argument("--host", type=lambda value: str(ipaddress.IPv4Address(value)))
    parser.add_argument("--storage", help="existing atvremote settings file")
    parser.add_argument("--output", help="new JSONL file (0600). Defaults to stdout")
    parser.add_argument("--seconds", type=int, default=0, help="capture duration, 0 for continuous")
    parser.add_argument("--interval", type=float, default=2, help="maximum seconds between samples")
    parser.add_argument("--once", action="store_true", help="take a single snapshot")
    parser.add_argument("--artwork", action="store_true", help="request uncached receiver artwork with --once")
    parser.add_argument("--titles", action="store_true", help="include track titles, artists and albums")
    args = parser.parse_args()
    if args.seconds < 0 or not math.isfinite(args.interval) or args.interval < 0.25:
        parser.error("seconds must be nonnegative and interval at least 0.25")
    if args.artwork and not args.once:
        parser.error("use --once --artwork, or enter art during a live capture")
    if version("pyatv") != "0.18.0":
        parser.error("GlowBridge needs pyatv 0.18.0 for its raw MRP observer")
    logging.getLogger("pyatv").setLevel(logging.CRITICAL)
    try:
        output = (os.fdopen(os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
                            "w", encoding="utf-8") if args.output else sys.stdout)
    except OSError as error:
        parser.exit(1, f"Cannot create output file: {error.strerror}\n")
    journal = Journal(output, args.titles)
    journal.write("capture_start", schema=1)
    if sys.stdin.isatty() and not args.once:
        print("Enter a phase label, art to request receiver artwork, or quit.", file=sys.stderr)
    try:
        return asyncio.run(capture(args, journal))
    except KeyboardInterrupt:
        return 130
    except Exception as error:
        journal.write("fatal", error=type(error).__name__)
        return 1
    finally:
        journal.write("capture_stop")
        if args.output:
            output.close()


if __name__ == "__main__":
    sys.exit(main())
