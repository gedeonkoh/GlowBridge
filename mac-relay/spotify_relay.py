"""Experimental Spotify Soloist to HomePod sender for pyatv 0.18.0."""
import argparse
import asyncio
from dataclasses import dataclass
from importlib.metadata import version
import ipaddress
import json
import math
import os
from pathlib import Path
import signal
import sys
import time
from urllib.parse import urlsplit

import aiohttp
import pyatv
from pyatv import exceptions
from pyatv.const import DeviceState, Protocol
from pyatv.interface import MediaMetadata
from pyatv.protocols.raop import extract_credentials
from pyatv.protocols.raop.audio_source import AudioSource, _to_audio_samples
from pyatv.protocols.raop.protocols.airplayv2 import AirPlayV2
from pyatv.protocols.raop.stream_client import pct_to_dbfs
from pyatv.storage.file_storage import FileStorage

FRAME_BYTES = 4
RATE = 44100
CONTROL_RECOVERY_SECONDS = 6
MAX_BUFFER = RATE * FRAME_BYTES // 2
TRANSPORT_ERRORS = (OSError, TimeoutError, RuntimeError, exceptions.ConnectionLostError)
AUTH_ERRORS = (exceptions.AuthenticationError, exceptions.InvalidCredentialsError, exceptions.NoCredentialsError)
ALLOWED_ART_HOSTS = {"i.scdn.co", "image-cdn-ak.spotifycdn.com"}


def log(event, **values):
    print(json.dumps({"event": event, "unix_time": round(time.time(), 3), **values}),
          file=sys.stderr, flush=True)


@dataclass(frozen=True)
class Track:
    uri: str = ""
    title: str = "GlowBridge"
    album: str = ""
    artist: str = ""
    duration: int = 0
    cover_url: str = ""

    @classmethod
    def from_entity(cls, entity):
        def decorations(item):
            return item.get("decorations") or {}

        def name(item):
            return (decorations(item).get("identity") or {}).get("name") or ""

        fields = decorations(entity)
        artists = [name(creator.get("entity") or {}) for creator in fields.get("creators") or []]
        cover = (fields.get("visual_identity") or {}).get("cover") or []
        images = {image.get("size"): image.get("url") for image in cover if image.get("url")}
        return cls(
            uri=entity.get("uri") or "",
            title=name(entity) or "GlowBridge",
            album=name((fields.get("parent") or {}).get("entity") or {}),
            artist=", ".join(filter(None, artists)),
            duration=int((fields.get("playback") or {}).get("duration_ms") or 0) // 1000,
            cover_url=next((images[size] for size in ("default", "large", "xlarge", "small") if size in images), ""),
        )

    async def metadata(self, http):
        artwork = None
        if self.cover_url:
            url = urlsplit(self.cover_url)
            if url.scheme == "https" and url.hostname in ALLOWED_ART_HOSTS and not url.username:
                try:
                    async with http.get(self.cover_url, allow_redirects=False) as response:
                        if response.status == 200:
                            data = bytearray()
                            async for chunk in response.content.iter_chunked(65536):
                                data.extend(chunk)
                                if len(data) > 2_000_000:
                                    break
                            if len(data) <= 2_000_000 and data.startswith(b"\xff\xd8\xff"):
                                artwork = bytes(data)
                except (TimeoutError, aiohttp.ClientError, asyncio.IncompleteReadError) as error:
                    log("cover_unavailable", error=type(error).__name__)
        return MediaMetadata(title=self.title, artist=self.artist, album=self.album,
                             artwork=artwork, duration=self.duration)


class CaptureBuffer(AudioSource):
    sample_rate = RATE
    channels = 2
    sample_size = 2
    duration = 0

    def __init__(self):
        self.data = bytearray()
        self.started = asyncio.Event()
        self.ended = False
        self.gaps = 0
        self.drops = 0

    async def read_input(self, reader):
        try:
            while data := await reader.read(8192):
                self.data.extend(data)
                excess = (len(self.data) - MAX_BUFFER) // FRAME_BYTES * FRAME_BYTES
                if excess > 0:
                    del self.data[:excess]
                    self.drops += excess // FRAME_BYTES
                if len(self.data) >= RATE * FRAME_BYTES // 8:
                    self.started.set()
        finally:
            self.ended = True
            self.started.set()

    async def readframes(self, nframes):
        nbytes = nframes * FRAME_BYTES
        end = min(nbytes, len(self.data) // FRAME_BYTES * FRAME_BYTES)
        output = bytes(self.data[:end])
        del self.data[:end]
        if self.ended:
            # pyatv pads a short final packet and drains its receiver buffer on EOF.
            return _to_audio_samples(output) if output else b""
        if end < nbytes:
            self.gaps += (nbytes - end) // FRAME_BYTES
        # The tap emits s16le. Use the same wire conversion as pyatv's FileSource.
        return _to_audio_samples(output.ljust(nbytes, b"\0"))

    async def get_metadata(self):
        return MediaMetadata()


class SoloistState:
    def __init__(self):
        self.track = Track()
        self.active = False
        self.status = "idle"
        self.volume = None
        self.volume_revision = 0
        self.position_anchor = None
        self.control_lost_at = None
        self.updated = asyncio.Event()

    def apply(self, event):
        original = (self.active, self.status, self.track, self.volume_revision, self.position_anchor)
        volume = event.get("volume")
        if event.get("type") == "volume_changed" and type(volume) in (int, float) and 0 <= volume <= 100:
            self.volume = volume
            self.volume_revision += 1
        if type(event.get("is_active")) is bool:
            self.active = event["is_active"]
            self.control_lost_at = None
            self.updated.set()
        if "status" in event:
            self.status = event["status"]
        if "item" in event:
            track = Track.from_entity(event["item"] or {})
            if track.uri != self.track.uri:
                self.position_anchor = None
            self.track = track
        position = event.get("position")
        if isinstance(position, dict):
            milliseconds = position.get("position_ms")
            timestamp = position.get("timestamp_ms")
            speed = position.get("speed")
            if all(type(value) in (int, float) and math.isfinite(value)
                   for value in (milliseconds, timestamp, speed)) and milliseconds >= 0 and speed >= 0:
                self.position_anchor = (milliseconds, timestamp, speed)
        if (self.active, self.status, self.track, self.volume_revision, self.position_anchor) != original:
            self.updated.set()

    async def listen(self, http, port):
        while True:
            try:
                async with http.ws_connect(f"http://127.0.0.1:{port}", max_msg_size=2**20, heartbeat=10) as ws:
                    log("soloist_connected")
                    await ws.send_json({"type": "command", "command": "get_state"})
                    async for packet in ws:
                        if packet.type == aiohttp.WSMsgType.TEXT:
                            payload = json.loads(packet.data)
                            if isinstance(payload, dict):
                                self.apply(payload)
            except (aiohttp.ClientError, TimeoutError, ValueError) as error:
                log("soloist_wait", error=type(error).__name__)
            finally:
                if self.control_lost_at is None:
                    self.control_lost_at = time.monotonic()
                    log("soloist_control_disconnected")
                self.updated.set()
            await asyncio.sleep(2)

    def can_start(self):
        return self.control_lost_at is None and self.active and self.status == "playing"

    def can_continue(self):
        return self.active and (self.control_lost_at is None
                                or time.monotonic() - self.control_lost_at < CONTROL_RECOVERY_SECONDS)

    async def wait_for_playback(self):
        while not self.can_start():
            self.updated.clear()
            await self.updated.wait()


class Receiver:
    """Reuse the last address, then rediscover only the same receiver."""
    def __init__(self, args):
        self.name = args.name
        self.address = args.host
        self.identifier = None

    async def discover(self, loop, storage):
        candidates = await pyatv.scan(
            loop, timeout=3, hosts=[self.address] if self.address else None,
            identifier=self.identifier, storage=storage,
        )
        matches = [
            item for item in candidates
            if (self.identifier in item.all_identifiers if self.identifier else item.name == self.name)
            and item.identifier and item.get_service(Protocol.RAOP) and item.get_service(Protocol.AirPlay)
        ]
        if len(matches) != 1:
            self.address = None
            log("receiver_unavailable", candidates=len(matches), pinned=self.identifier is not None)
            return None
        return matches[0]

    def connected(self, config):
        self.identifier = self.identifier or config.identifier
        self.address = str(config.address)


def supervise_rtsp(client):
    """Observe the AirPlay 2 sender's existing heartbeat on the pinned pyatv version."""
    rtsp = client.rtsp
    feedback = rtsp.feedback
    teardown = rtsp.teardown
    consecutive_failures = 0

    async def monitored_feedback(allow_error=False):
        nonlocal consecutive_failures
        try:
            response = await feedback(allow_error=allow_error)
        except (*TRANSPORT_ERRORS, *AUTH_ERRORS) as error:
            consecutive_failures += 1
            log("receiver_feedback_failed", error=type(error).__name__, failures=consecutive_failures)
            if consecutive_failures >= 2:
                log("receiver_connection_lost")
                client.stop()
                rtsp.connection.close()
            raise
        except exceptions.HttpError as error:
            if error.status_code in (454, 455):
                log("receiver_session_gone", status=error.status_code)
                client.stop()
                rtsp.connection.close()
            else:
                # A receiver that rejects /feedback is still reachable.
                consecutive_failures = 0
            raise
        consecutive_failures = 0
        return response

    async def guarded_teardown(session):
        try:
            return await teardown(session)
        except (*TRANSPORT_ERRORS, *AUTH_ERRORS, exceptions.HttpError) as error:
            # pyatv closes the datagram socket and event channel after this call.
            log("receiver_teardown_unacknowledged", error=type(error).__name__)

    rtsp.feedback = monitored_feedback
    rtsp.teardown = guarded_teardown


async def publish_track(client, metadata):
    context = client.context
    parameters = (context.rtsp_session, context.rtpseq, context.rtptime)
    text = await client.rtsp.set_metadata(*parameters, metadata)
    art = await client.rtsp.set_artwork(*parameters, metadata.artwork) if metadata.artwork else None
    log("track_update", text_status=text.code, artwork_status=art.code if art else None)


def track_progress(rtptime, duration, anchor, now):
    """Express Spotify's playhead in the AirPlay stream's wrapping RTP clock."""
    elapsed = 0.0
    if anchor:
        milliseconds, timestamp, speed = anchor
        elapsed = (milliseconds + max(0, now * 1000 - timestamp) * speed) / 1000
    start = rtptime - int(min(elapsed, duration) * RATE)
    end = start + duration * RATE
    return "/".join(str(value % (2**32)) for value in (start, rtptime, end))


async def session_metadata(state, initial, http, client, source, link_volume):
    current = initial
    reported_progress = None
    volume_revision = state.volume_revision  # Never apply a cached Spotify volume on connect.
    while True:
        state.updated.clear()
        if not state.can_continue():
            if client._is_playing:
                client.stop()
                return
        track = state.track
        if link_volume and state.active and client._is_playing and volume_revision != state.volume_revision:
            volume_revision = state.volume_revision
            try:
                await client.set_volume(pct_to_dbfs(state.volume))
                log("volume_update", percentage=state.volume)
            except Exception as error:
                log("volume_update_failed", error=type(error).__name__)
        if track != current and track.uri and state.active and client._is_playing:
            try:
                metadata = await track.metadata(http)
                if track == state.track:
                    await publish_track(client, metadata)
                    current = track
                else:
                    continue
            except Exception as error:
                log("track_update_failed", error=type(error).__name__)
        progress = (track.uri, track.duration, state.position_anchor)
        if (client._is_playing and state.active and track == current == state.track
                and track.uri and track.duration > 0 and progress != reported_progress):
            try:
                value = track_progress(client.context.rtptime, track.duration, state.position_anchor, time.time())
                await client.rtsp.set_parameter("progress", value)
                reported_progress = progress
            except Exception as error:
                log("progress_update_failed", error=type(error).__name__)
        try:
            await asyncio.wait_for(state.updated.wait(), 1)
        except TimeoutError:
            if not state.can_continue():
                client.stop()
                return
            if source.drops or source.gaps:
                log("buffer", dropped_frames=source.drops, missing_frames=source.gaps)
                source.drops = source.gaps = 0


async def relay_once(args, state, http, receiver):
    loop = asyncio.get_running_loop()
    storage = FileStorage.default_storage(loop)
    await storage.load()
    config = await receiver.discover(loop, storage)
    if config is None:
        return
    async with asyncio.timeout(15):
        observer = await pyatv.connect(config, loop, protocol=Protocol.AirPlay, storage=storage)
    receiver.connected(config)
    sender = None
    manager = None
    grabber = None
    tasks = []
    try:
        initial = await observer.metadata.playing()
        if initial.device_state not in {DeviceState.Idle, DeviceState.Paused, DeviceState.Stopped}:
            log("receiver_busy", state=initial.device_state.name)
            return
        sender = await pyatv.connect(config, loop, protocol=Protocol.RAOP, storage=storage)
        service = config.get_service(Protocol.RAOP)
        manager = sender.stream.get(Protocol.RAOP).playback_manager
        manager.acquire()
        track = state.track
        metadata = await track.metadata(http)
        if not state.can_start():
            return
        current = await observer.metadata.playing()
        if current.device_state not in {DeviceState.Idle, DeviceState.Paused, DeviceState.Stopped}:
            log("receiver_busy", state=current.device_state.name)
            return
        if not state.can_start():
            return
        client, context = await manager.setup(service)
        context.credentials = extract_credentials(service)
        context.password = service.password
        async with asyncio.timeout(15):
            await client.initialize(service.properties)
        if isinstance(client._protocol, AirPlayV2):
            supervise_rtsp(client)
        if (context.sample_rate, context.channels, context.bytes_per_channel) != (RATE, 2, 2):
            raise CaptureError("unsupported receiver PCM format")
        initial_volume = client.info.get("initialVolume")
        if isinstance(initial_volume, float):
            context.volume = initial_volume
        if not state.can_start():
            return
        grabber = await asyncio.create_subprocess_exec(
            args.tap, str(args.pid), "--mute-source", stdout=asyncio.subprocess.PIPE,
            limit=MAX_BUFFER,
        )
        source = CaptureBuffer()
        source.duration = track.duration
        tasks.append(asyncio.create_task(source.read_input(grabber.stdout)))
        # Prime the capture after AirPlay setup so its startup time cannot fill the PCM buffer.
        try:
            await asyncio.wait_for(source.started.wait(), 12)
        except TimeoutError as error:
            if state.active and state.status == "playing":
                raise CaptureError("capture did not start within 12 seconds") from error
            return
        if source.ended and not source.data:
            raise CaptureError("capture produced no PCM")
        tasks.append(asyncio.create_task(session_metadata(state, track, http, client, source, args.link_volume)))
        log("relay_started")
        await client.send_audio(source, metadata)
        log("relay_stopped")
        if grabber.returncode:
            raise CaptureError("capture process exited")
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if grabber and grabber.returncode is None:
            try:
                grabber.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(grabber.communicate(), 3)
            except TimeoutError:
                grabber.kill()
                await grabber.communicate()
        try:
            if manager:
                await manager.teardown()
        finally:
            await asyncio.gather(*observer.close(), *(sender.close() if sender else ()), return_exceptions=True)


class CaptureError(Exception):
    """A local capture or configuration fault requiring user action."""


async def watch_soloist(pid, relay_task):
    """Release the relay if its Spotify source process exits."""
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            log("soloist_exited")
            relay_task.cancel()
            return
        await asyncio.sleep(1)


async def main(args):
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    loop.add_signal_handler(signal.SIGTERM, task.cancel)
    state = SoloistState()
    receiver = Receiver(args)
    timeout = aiohttp.ClientTimeout(total=4)
    async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as http:
        events = asyncio.create_task(state.listen(http, args.ws_port))
        source_watch = asyncio.create_task(watch_soloist(args.pid, task))
        try:
            while True:
                await state.wait_for_playback()
                started = loop.time()
                try:
                    await relay_once(args, state, http, receiver)
                except (CaptureError, *AUTH_ERRORS) as error:
                    log("relay_action_required", error=type(error).__name__, reason=str(error))
                    return 1
                except (*TRANSPORT_ERRORS, exceptions.ProtocolError, exceptions.ConnectionFailedError) as error:
                    log("relay_retry", error=type(error).__name__)
                    receiver.address = None
                await asyncio.sleep(1 if loop.time() - started >= 15 else 4)
        except asyncio.CancelledError:
            if source_watch.done():
                return 1
            raise
        finally:
            events.cancel()
            source_watch.cancel()
            await asyncio.gather(events, source_watch, return_exceptions=True)
            loop.remove_signal_handler(signal.SIGTERM)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", type=lambda value: str(ipaddress.IPv4Address(value)))
    parser.add_argument("--name", default="HomePod")
    parser.add_argument("--pid", type=int, required=True, help="running official Spotify Soloist process")
    parser.add_argument("--ws-port", type=int, required=True, help="Soloist loopback WebSocket port")
    parser.add_argument("--tap", required=True, help="absolute path to GlowTap in its signed app bundle")
    parser.add_argument("--link-volume", action="store_true",
                        help="experimental: mirror subsequent Spotify slider changes to HomePod")
    args = parser.parse_args()
    if args.pid < 2 or not 1 <= args.ws_port < 65536 or not Path(args.tap).is_file():
        parser.error("valid PID, loopback port, and native tap are required")
    if version("pyatv") != "0.18.0":
        parser.error("this prototype is pinned to pyatv 0.18.0")
    try:
        sys.exit(asyncio.run(main(args)))
    except (KeyboardInterrupt, asyncio.CancelledError):
        sys.exit(130)
