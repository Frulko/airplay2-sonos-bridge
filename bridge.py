#!/usr/bin/env python3
"""AirPlay 2 to Sonos bridge, built on shairport-sync.

One shairport-sync instance runs per Sonos room and handles AirPlay 2. Speakers
selected together on a sender form a session: the first one plays the stream, the
others join its Sonos group, so Sonos does the room-to-room synchronisation.
"""
import argparse
import base64
import collections
import configparser
import contextlib
import hashlib
import html
import http.server
import io
import json
import os
import queue
import re
import secrets
import shutil
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from xml.sax.saxutils import escape

VERSION = "dev"     # set by tools/dist
HERE = os.path.dirname(os.path.abspath(__file__))
AVT = "urn:schemas-upnp-org:service:AVTransport:1"
RC = "urn:schemas-upnp-org:service:RenderingControl:1"
ZONE_PLAYER = "urn:schemas-upnp-org:device:ZonePlayer:1"
TOPOLOGY = "urn:schemas-upnp-org:service:ZoneGroupTopology:1"
NO_INFO = "No track information"

START_WAIT = 1.0        # senders give title and cover just after starting, while nothing plays
TRACK_SETTLE = 2.0      # a track change is a burst of items, and zapping several bursts
STOP_GRACE = 2.5        # a track change is a short pend then prsm, not a stop
WATCH_GRACE = 6.0       # how long Sonos may take to load a stream, measured at 4 s at most
LOST_POLLS = 3          # polls, one per second, before believing Sonos plays another source
STOPPED_POLLS = 5       # the same for what can be a glitch: no source at all, or a stopped state while loading
SOAP_TIMEOUT = 3        # a poll: another comes soon
LOAD_TIMEOUT = 8        # loading a stream: measured over 3 s, and giving up means loading it again
ERROR_RETRIES = 3       # reloads of a stream Sonos failed to play
DELIVER_RETRIES = 10    # attempts to reach Sonos, two seconds apart
UNREACHABLE_POLLS = 15  # failed polls before giving up on a session
STALL_TIMEOUT = 20.0    # "playing" without audio for this long means a stuck instance
JOIN_RETRY = 5.0        # a call to an offline speaker blocks the main loop for 3 s
DISCOVERY_INTERVAL = 60.0
ICY_INTERVAL = 16000
MP3_SYNC = b"\xff\xfb"    # MPEG 1 layer III, what the encoder writes
CLIENT_QUEUE = 1024     # 4 KiB chunks, about 100 s of MP3: past that a client is stuck


CODECS = {
    "mp3": {
        "ext": "mp3", "type": "audio/mpeg", "scheme": "x-rincon-mp3radio://", "icy": True,
        "quality": 320, "range": range(32, 321),    # kbit/s
        # On a reload, what Sonos gets at once instead of waiting for it: within its own lag, so it isn't heard twice.
        "prebuffer": 2.0, "wait": False,
        "protocol": "x-rincon-mp3radio:*:*:*",
        "ffmpeg": ["-c:a", "libmp3lame", "-b:a", "{q}k", "-reservoir", "0", "-id3v2_version", "0",
                   "-write_xing", "0", "-f", "mp3"],
    },
    "flac": {
        "ext": "flac", "type": "audio/flac", "scheme": "", "icy": False,
        "quality": 5, "range": range(0, 9),         # compression level, not audio quality
        # Sonos doesn't buffer this path by itself: without this head start, it stutters.
        "prebuffer": 3.0, "wait": True,
        "protocol": "http-get:*:audio/flac:*",
        "ffmpeg": ["-af", "aresample=out_sample_fmt=s16:dither_method=triangular", "-c:a", "flac",
                   "-compression_level", "{q}", "-f", "flac"],
    },
}


LOG = collections.deque(maxlen=500)     # the last lines, for the web page


def log(*args):
    line = " ".join([time.strftime("%H:%M:%S"), *map(str, args)])
    LOG.append(line)
    print(line, flush=True)


# ---------------------------------------------------------------- pure helpers
def sonos_volume(db, limit):
    """AirPlay's slider is -30..0 dB (-144 when muted); all of it maps to 0..limit."""
    return round(limit * min(1, max(0, (db + 30) / 30)))


def parse_items(buf):
    """Returns the complete (code, data) metadata items of buf, and what is left to read."""
    items, end = [], 0
    pattern = (rb'<item><type>\w+</type><code>(\w+)</code><length>\d+</length>'
               rb'(?:\s*<data encoding="base64">\s*(.*?)</data>)?\s*</item>')
    for m in re.finditer(pattern, buf, re.S):
        end = m.end()
        try:
            items.append((bytes.fromhex(m.group(1).decode()).decode("latin1"), base64.b64decode(m.group(2) or b"")))
        except ValueError:
            log(f"metadata: skipping a malformed item: {m.group(1)!r}")
    return items, buf[end:]


def display(title, artist, art, source):
    """(main line, second line) for Sonos. A track is shown only with both title and cover."""
    if title and art:
        return title, artist or ""
    main = f"AirPlay - {source}" if source else "AirPlay"
    if artist and title:
        return main, f"{artist} - {title}"
    return main, title or artist or NO_INFO


def didl(uri, protocol, main, second, art_url, track=False):
    art = f"<upnp:albumArtURI>{escape(art_url)}</upnp:albumArtURI>" if art_url else ""
    duration = ' duration="24:00:00.000"' if track else ""  # a track Sonos can chain needs one
    return ('<DIDL-Lite xmlns:dc="http://purl.org/dc/elements/1.1/" '
            'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/" '
            'xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/">'
            '<item id="1" parentID="0" restricted="1">'
            f"<dc:title>{escape(main)}</dc:title><dc:creator>{escape(second)}</dc:creator>"
            f"<upnp:artist>{escape(second)}</upnp:artist>{art}"
            f"<upnp:class>object.item.audioItem.{'musicTrack' if track else 'audioBroadcast'}</upnp:class>"
            f'<res protocolInfo="{escape(protocol)}"{duration}>{escape(uri)}</res></item></DIDL-Lite>')


def id3_tag(title, artist, art=None):
    """What Sonos reads to show a plain track: it ignores the metadata it is given for one."""
    def frame(name, body):
        return name + len(body).to_bytes(4, "big") + b"\0\0" + body
    def text(value):
        return b"\1" + value.encode("utf-16")      # with a BOM, ID3v2.3 has no UTF-8
    frames = frame(b"TIT2", text(title)) + frame(b"TPE1", text(artist))
    if art:
        mime = b"image/png" if art.startswith(b"\x89PNG") else b"image/jpeg"
        frames += frame(b"APIC", b"\0" + mime + b"\0\3\0" + art)
    # Sonos reads about this much of a plain track before it plays: padding gives it at once, instead of
    # waiting for that much audio (measured: playing after 1.1 s instead of 3.4 s, 2.3 s behind instead of 3.9)
    size = len(frames) + ID3_PADDING
    return b"ID3\3\0\0" + bytes((size >> shift) & 0x7f for shift in (21, 14, 7, 0)) + frames + bytes(ID3_PADDING)


def icy_block(text):
    """An ICY metadata block: a length byte, then text padded to 16-byte blocks."""
    data = b""
    if text:
        data = f"StreamTitle='{text.replace(chr(39), chr(8217))}';".encode()[:255 * 16]
    blocks = (len(data) + 15) // 16
    return bytes([blocks]) + data.ljust(blocks * 16, b"\0")


def flac_header_end(data):
    """Offset of the first audio frame, or None if data doesn't hold the whole header yet."""
    if len(data) < 4:
        return None
    pos = 4
    while pos + 4 <= len(data):
        last, size = data[pos] & 0x80, int.from_bytes(data[pos + 1:pos + 4], "big")
        pos += 4 + size
        if last:
            return pos if pos <= len(data) else None
    return None


def flac_frame_start(data):
    """Offset of the first real frame in data. Its 2-byte sync also occurs inside audio, so
    the whole frame header is checked: stereo 16-bit as we encode it, and its CRC-8."""
    pos = data.find(b"\xff\xf8")
    while pos >= 0:
        size = flac_frame_header_size(data[pos:pos + 16])
        if size and flac_crc8(data[pos:pos + size - 1]) == data[pos + size - 1]:
            return pos
        pos = data.find(b"\xff\xf8", pos + 1)
    return -1


def flac_frame_header_size(h):
    if len(h) < 16 or h[3] & 0x0f != 0x08 or h[3] >> 4 not in (0x1, 0x8, 0x9, 0xa):
        return None
    leading = 0
    while leading < 8 and h[4] & (0x80 >> leading):
        leading += 1
    number = 1 if leading == 0 else leading
    if leading == 1 or number > 6:
        return None
    blocksize = {6: 1, 7: 2}.get(h[2] >> 4, 0)
    rate = {12: 1, 13: 2, 14: 2}.get(h[2] & 0x0f, 0)
    return 4 + number + blocksize + rate + 1


def flac_crc8(data):
    crc = 0
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc << 1 ^ 0x07 if crc & 0x80 else crc << 1) & 0xff
    return crc


def field(xml, name):
    m = re.search(f"<{name}>(.*?)</{name}>", xml or "", re.S)
    return html.unescape(m.group(1)) if m else ""


def sd_notify(message):
    """systemd's notify protocol, so that a hung bridge gets restarted."""
    path = os.environ.get("NOTIFY_SOCKET")
    if path:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.sendto(message.encode(), "\0" + path[1:] if path.startswith("@") else path)


# What happens on a track change, and what Sonos shows.
MODES = {
    "reload": "title, artist and cover, with a cut on track changes",
    "gapless": "title, artist and cover, tracks chained without reloading the stream (MP3)",
    "text": "title and artist without a cut and without a cover (MP3)",
    "source": "only the sender's name, without a cut",
}
ID3_PADDING = 100_000
PROGRESS_RATE = 44100   # the unit of shairport-sync's prgr item
SHAIRPORT_WARNING = re.compile(r"\bwarning\b|\bfatal\b", re.I)
STREAM_PATH = re.compile(r"/ap2-([0-9a-f]+)(?:-(\d+))?\.\w+$")


def api_allowed(client, authorization, args):
    """Commands: from this machine, or with the token of --api-token. Without one, nobody else."""
    if same_machine(client, args.bind):
        return True
    return bool(args.api_token) and secrets.compare_digest(
        (authorization or "").encode(), f"Bearer {args.api_token}".encode())


def same_machine(client, bind):
    return client in ("127.0.0.1", bind)


def local_ip(peer):
    """The address of the interface that reaches peer: it can change with the network."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect((peer, 1400))
        return s.getsockname()[0]


def describe(ip):
    """(rincon, room) of a Sonos, or None for one that plays no audio or can't be reached."""
    try:
        xml = urllib.request.urlopen(f"http://{ip}:1400/xml/device_description.xml", timeout=4).read().decode()
    except (urllib.error.URLError, OSError, ValueError):
        return None
    if re.search("Boost|Bridge", field(xml, "modelName")):
        return None
    rincon, room = field(xml, "UDN").replace("uuid:", ""), field(xml, "roomName")
    return (rincon, room) if rincon and room else None


def ssdp_search(timeout=3.0, bind=None):
    """IPs of the Sonos answering on the network."""
    request = ("M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nMAN: \"ssdp:discover\"\r\n"
               f"MX: 2\r\nST: {ZONE_PLAYER}\r\n\r\n").encode()
    found = set()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        if bind:
            s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(bind))
        s.settimeout(0.5)
        s.sendto(request, ("239.255.255.250", 1900))
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                data, addr = s.recvfrom(4096)
            except socket.timeout:
                continue
            if ZONE_PLAYER.encode() in data:
                found.add(addr[0])
    return found


def hidden_speakers(ip):
    """Rincons of those that take no command: the second side of a stereo pair, the surrounds of a home theatre.
    Any speaker knows them for the whole household. None if this one doesn't answer."""
    request = urllib.request.Request(
        f"http://{ip}:1400/ZoneGroupTopology/Control",
        ('<?xml version="1.0"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
         's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
         f'<u:GetZoneGroupState xmlns:u="{TOPOLOGY}"></u:GetZoneGroupState></s:Body></s:Envelope>').encode(),
        {"Content-Type": 'text/xml; charset="utf-8"', "SOAPACTION": f'"{TOPOLOGY}#GetZoneGroupState"'})
    try:
        xml = html.unescape(urllib.request.urlopen(request, timeout=4).read().decode())
    except (urllib.error.URLError, OSError, ValueError):
        return None
    return set(re.findall(r'<(?:ZoneGroupMember|Satellite) UUID="([^"]+)"[^>]*\bInvisible="1"', xml))


# ---------------------------------------------------------------- state
class Speaker:
    def __init__(self, rincon, ip, room, name, port, pipe):
        self.rincon, self.ip, self.room, self.name, self.port, self.pipe = rincon, ip, room, name, port, pipe
        self.proc = None
        self.album, self.duration, self.duration_at = None, 0.0, 0.0
        self.track_at, self.progress, self.progress_at = 0.0, 0.0, 0.0
        self.started_at = 0.0
        self.respawn_at = 0.0
        self.kill_at = 0.0
        self.backoff = 1.0
        self.log_tail = collections.deque(maxlen=40)
        self.reset()

    def reset(self):
        self.playing = False
        self.changed_at = 0.0
        self.last_audio = 0.0
        self.client = None
        self.source = None
        self.title = self.artist = self.art = None
        self.info_at = 0.0
        self.volume_db = None       # last volume from the sender
        self.volume_due = None      # to be sent to Sonos
        self.joined = False
        self.join_at = 0.0          # next attempt to join a group after a failure
        self.lost = 0


class Session:
    """What is played from one sender: one encoder, one stream, one Sonos group."""

    def __init__(self, key, primary):
        self.key, self.primary = key, primary
        self.id = secrets.token_hex(4)
        self.encoder = None
        self.encoder_restarts = 0
        self.uri = None
        self.protocol = None
        self.delivered = False      # Sonos was told to play and shows the current track
        self.shown = None
        self.attempts = 0
        self.retry_at = 0.0
        self.watch_after = 0.0
        self.poll_at = 0.0
        self.lost = self.stopped = self.unreachable = self.errors = 0
        self.icy = ""
        self.icy_serial = 0
        self.clients = []
        self.header = b""           # FLAC: every new connection needs it
        self.header_done = False
        self.backlog = collections.deque()  # (time, number, chunk), the last seconds, for a new connection
        self.tags = {}      # gapless: track number -> ID3 tag at the start of its stream
        self.chunks = 0
        self.track = 0              # gapless: the track of the stream Sonos was last told about
        self.cut_for = None         # gapless: the track to start at the next frame
        self.starts = {}            # gapless: track -> the chunk it starts at
        self.lock = threading.Lock()        # a new client must not miss or repeat a chunk

    def key_of_track(self):
        sp = self.primary
        return sp.title, sp.artist, bool(sp.art)


# ---------------------------------------------------------------- the bridge
class Bridge:
    def __init__(self, args):
        self.args = args
        self.wanted_mode = None     # asked over HTTP, applied by the main loop
        self.wanted_stops = set()   # rooms, likewise
        self.volume_wake, self.volume_lock = threading.Event(), threading.Lock()
        self.set_mode(args.mode)
        self.skipped = set()
        self.speakers = {}          # by rincon
        self.sessions = {}          # by sender
        self.next_port = args.first_port
        self.arts = collections.OrderedDict()
        self.nqptp = None
        self.nqptp_started = self.nqptp_at = 0.0
        self.nqptp_backoff = 1.0
        self.discover_now = threading.Event()
        self.threads = {}
        self.tick_failures = 0
        self.last_session_at = None # set when a session ended and nothing cleaned up since
        self.running = True

    def set_mode(self, mode):
        self.mode = mode
        self.codec = codec_settings(self.args.codec)
        self.gapless = mode == "gapless" and self.codec["ext"] == "mp3"
        if mode == "gapless" and not self.gapless:
            log("gapless needs MP3: with this codec, track changes reload the stream")
        if self.gapless:
            # Sonos only chains plain tracks. It then keeps playing what it has while it gets the next one.
            self.codec = {**self.codec, "scheme": "", "protocol": "http-get:*:audio/mpeg:*", "icy": False, "wait": True}
        self.prebuffer = self.codec["prebuffer"] if self.args.prebuffer is None else self.args.prebuffer

    def switch_mode(self):
        wanted, self.wanted_mode = self.wanted_mode, None
        if not wanted or wanted == self.mode:
            return
        log(f"mode: {wanted}, {MODES[wanted]}")
        self.set_mode(wanted)
        for sp in self.speakers.values():
            if wanted == "source":
                sp.title = sp.artist = sp.art = None
            elif wanted == "text":
                sp.art = None
        for session in self.sessions.values():
            session.delivered, session.retry_at = False, 0.0    # what plays changes: one reload

    # ------------------------------------------------------------ Sonos calls
    def soap(self, ip, service, action, args="", timeout=SOAP_TIMEOUT):
        """The body of the answer, or None if the speaker couldn't be reached or refused."""
        path = "AVTransport" if service == AVT else "RenderingControl"
        body = ('<?xml version="1.0"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
                's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
                f'<u:{action} xmlns:u="{service}"><InstanceID>0</InstanceID>{args}</u:{action}>'
                "</s:Body></s:Envelope>")
        request = urllib.request.Request(f"http://{ip}:1400/MediaRenderer/{path}/Control", body.encode(), {
            "Content-Type": 'text/xml; charset="utf-8"', "SOAPACTION": f'"{service}#{action}"'})
        try:
            return urllib.request.urlopen(request, timeout=timeout).read().decode()
        except urllib.error.HTTPError as e:
            log(f"Sonos {ip}: {action} refused: {e.code}")
        except (urllib.error.URLError, OSError) as e:
            log(f"Sonos {ip}: {action} failed: {e}")
        return None

    def play(self, sp, uri, metadata=""):
        if self.soap(sp.ip, AVT, "SetAVTransportURI", f"<CurrentURI>{escape(uri)}</CurrentURI>"
                     f"<CurrentURIMetaData>{escape(metadata)}</CurrentURIMetaData>", LOAD_TIMEOUT) is None:
            return False
        return self.soap(sp.ip, AVT, "Play", "<Speed>1</Speed>", LOAD_TIMEOUT) is not None

    def leave_group(self, sp):
        sp.joined = False
        log(f"{sp.room}: leaves the group")
        self.soap(sp.ip, AVT, "BecomeCoordinatorOfStandaloneGroup")

    # ------------------------------------------------------------ processes
    def spawn_nqptp(self):
        if self.args.nqptp:
            self.nqptp = subprocess.Popen([self.args.nqptp], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def spawn(self, sp):
        cmd = [self.args.shairport, "-c", self.args.shairport_config, "-a", sp.name, f"--port={sp.port}", "-o", "stdout",
               f"--metadata-pipename={sp.pipe}", "-vv"]
        sp.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        for target, stream in ((self.read_audio, sp.proc.stdout), (self.read_log, sp.proc.stderr)):
            threading.Thread(target=target, args=(sp, stream), daemon=True).start()
        if sp.rincon not in self.threads:
            self.threads[sp.rincon] = threading.Thread(target=self.read_meta, args=(sp,), daemon=True)
            self.threads[sp.rincon].start()

    def terminate(self, sp, now):
        if sp.proc and sp.proc.poll() is None:
            sp.proc.terminate()
            sp.kill_at = now + 3.0

    def restart(self, sp, now, why):
        """Closes the sender's connection to this speaker, then offers it again."""
        log(f"{sp.name}: restarting, {why}")
        self.terminate(sp, now)
        sp.reset()
        sp.backoff = 1.0
        sp.respawn_at = now + 0.5

    def supervise(self, now):
        if self.args.nqptp and self.nqptp and self.nqptp.poll() is not None:
            if not self.nqptp_at:
                # same as the instances: a crash loop must not burn the machine, or starve them
                self.nqptp_backoff = 1.0 if now - self.nqptp_started > 30 else min(30.0, self.nqptp_backoff * 2)
                self.nqptp_at = now + self.nqptp_backoff
                log(f"nqptp died, restarting it in {self.nqptp_backoff:.0f} s")
            elif now >= self.nqptp_at:
                self.nqptp_at, self.nqptp_started = 0.0, now
                self.spawn_nqptp()
                for sp in list(self.speakers.values()):
                    self.restart(sp, now, "nqptp restarted")
        for sp in list(self.speakers.values()):
            if sp.proc is None or sp.proc.poll() is not None:
                if sp.proc is not None and sp.respawn_at == 0.0:
                    # not asked for: back off, a crash loop must not burn the machine
                    tail = " | ".join(list(sp.log_tail)[-3:])
                    sp.backoff = 1.0 if now - sp.started_at > 30 else min(30.0, sp.backoff * 2)
                    log(f"{sp.name}: instance exited, restarting in {sp.backoff:.0f} s. Last output: {tail[:300]}")
                    sp.reset()
                    sp.respawn_at = now + sp.backoff
                elif now >= sp.respawn_at:
                    self.spawn(sp)
                    sp.started_at, sp.respawn_at, sp.kill_at = now, 0.0, 0.0
                    log(f"{sp.name}: instance started on port {sp.port}")
            elif sp.kill_at and now >= sp.kill_at:
                sp.proc.kill()
                sp.kill_at = 0.0

    def read_audio(self, sp, out):
        while True:
            data = out.read1(65536)
            if not data:
                return
            sp.last_audio = time.monotonic()
            session = self.sessions.get(sp.client or sp.rincon)
            if session and session.primary is sp and session.encoder:
                try:
                    session.encoder.stdin.write(data)
                except (OSError, ValueError):
                    pass

    def read_log(self, sp, err):
        source = re.compile(rb'Source: "([^"]*)"')
        for line in err:
            text = line.decode("utf8", "replace").strip()
            sp.log_tail.append(text)
            # ponytail: only its warnings: -vv is too chatty to log, and the rest is in the crash tail
            if SHAIRPORT_WARNING.search(text):
                log(f"{sp.room}: shairport-sync: {text}")
            m = source.search(line)
            if m:
                sp.source = m.group(1).decode("utf8", "replace")

    def read_meta(self, sp):
        while self.running:
            if not os.path.exists(sp.pipe):
                time.sleep(0.5)
                continue
            buf = b""
            try:
                with open(sp.pipe, "rb", buffering=0) as f:
                    while True:
                        data = f.read(1 << 16)
                        if not data:
                            break
                        items, buf = parse_items(buf + data)
                        for code, value in items:
                            try:
                                self.on_item(sp, code, value, time.monotonic())
                            except ValueError as e:
                                log(f"{sp.name}: ignoring bad metadata {code}: {e}")
            except OSError as e:
                log(f"{sp.name}: metadata pipe: {e}")
                time.sleep(0.5)

    def on_item(self, sp, code, value, now):
        # dropped here, so that a track change doesn't reload the stream either
        if (code in ("minm", "asar", "PICT") and self.mode == "source"
                or code == "PICT" and (self.mode == "text" or not self.setting(sp.room, "artwork"))):
            return
        if code == "clip":
            client = value.decode("utf8", "replace") or None
            if client != sp.client:
                # a group of the previous sender says nothing about the new one
                sp.joined, sp.lost = False, 0
            sp.client = client
        elif code == "pbeg":
            sp.title = sp.artist = sp.art = sp.volume_db = None
        if code in ("pbeg", "prsm"):
            if not sp.playing:
                sp.playing, sp.changed_at, sp.last_audio = True, now, now
                log(f"{sp.name}: playing")
        elif code in ("pend", "paus", "aend"):
            if sp.playing:
                sp.playing, sp.changed_at = False, now
                log(f"{sp.name}: {code}")
        elif code in ("minm", "asar"):
            text = value.decode("utf8", "replace") or None
            attribute = "title" if code == "minm" else "artist"
            if getattr(sp, attribute) != text:
                setattr(sp, attribute, text)
                sp.info_at = now
                if code == "minm":
                    sp.track_at, sp.progress_at = now, 0.0
                    if now - sp.duration_at > 1.0:     # the sender may give it just before the title
                        sp.duration = 0.0
        elif code == "asal":
            sp.album = value.decode("utf8", "replace") or None
        elif code == "astm" and len(value) == 4:
            sp.duration, sp.duration_at = int.from_bytes(value, "big") / 1000, now
        elif code == "prgr":
            start, current, end = (int(n) for n in value.decode().split("/"))
            sp.duration, sp.duration_at = (end - start) / PROGRESS_RATE, now
            sp.progress, sp.progress_at = (current - start) / PROGRESS_RATE, now
        elif code == "PICT" and value != sp.art:
            sp.art, sp.info_at = value or None, now
        elif code == "pvol":
            db = float(value.decode().split(",")[0])
            if db != sp.volume_db:
                volume = sonos_volume(db, self.setting(sp.room, "max_volume"))
                # the slider may have been left high: a session must not start at full blast
                with self.volume_lock:
                    sp.volume_due = min(volume, self.setting(sp.room, "start_volume")) if sp.volume_db is None else volume
                sp.volume_db = db
                self.volume_wake.set()

    # ------------------------------------------------------------ discovery
    def setting(self, room, name):
        return self.args.rooms.get(room.casefold(), {}).get(name, getattr(self.args, name))

    def offered(self, room):
        key = room.casefold()
        return (self.setting(room, "enabled") and key not in self.args.exclude
                and (not self.args.only or key in self.args.only))

    def add_speaker(self, ip, rincon, room):
        if not self.offered(room):
            if room not in self.skipped:
                self.skipped.add(room)
                log(f"{room}: left out by the configuration")
            return
        known = self.speakers.get(rincon)
        if known:
            if known.ip != ip:
                log(f"{room}: moved from {known.ip} to {ip}")
                known.ip = ip
            return
        # the two sides of a stereo pair share a room name, and only one must be offered
        if any(s.room == room for s in self.speakers.values()):
            return
        port, self.next_port = self.next_port, self.next_port + 1
        pipe = os.path.join(self.args.runtime_dir, f"meta-{port}")
        self.speakers[rincon] = Speaker(rincon, ip, room, self.setting(room, "name").format(room=room), port, pipe)
        log(f"{room}: found at {ip}")
        # what a previous run of this bridge left: Sonos would keep trying to reach it
        if "/ap2-" in field(self.soap(ip, AVT, "GetMediaInfo"), "CurrentURI"):
            log(f"{room}: stopping a stream left by a previous run")
            self.soap(ip, AVT, "Stop")

    def discover(self):
        found = set(self.args.sonos)
        try:
            found |= ssdp_search(bind=self.args.bind)
        except OSError as e:
            log(f"discovery: {e}")
        hidden = next((h for h in map(hidden_speakers, found) if h is not None), set())
        for ip in found:
            info = describe(ip)
            if info and info[0] not in hidden:
                self.add_speaker(ip, *info)

    def discovery_loop(self):
        while self.running:
            self.discover()
            self.discover_now.wait(DISCOVERY_INTERVAL)
            self.discover_now.clear()

    # ------------------------------------------------------------ encoder
    def start_encoder(self, session):
        session.header, session.header_done = b"", False
        session.starts.clear()
        session.backlog.clear()     # frames of a dead encoder don't follow the new header
        session.encoder = subprocess.Popen(
            # raw PCM of a known format: probing it only holds back the first second (FFmpeg before 8)
            [self.args.ffmpeg, "-hide_banner", "-loglevel", "error", "-probesize", "32", "-analyzeduration", "0",
             "-f", "s32le", "-ar", "48000", "-ac", "2", "-i", "pipe:0",
             *self.codec["ffmpeg"], "-flush_packets", "1", "pipe:1"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)
        threading.Thread(target=self.read_encoder, args=(session, session.encoder), daemon=True).start()

    def stop_encoder(self, session):
        encoder, session.encoder = session.encoder, None
        if encoder:
            encoder.stdin.close()
            encoder.terminate()

    def read_encoder(self, session, encoder):
        pending = b""
        while True:
            data = encoder.stdout.read(4096)
            # a replaced encoder still flushes: that must not end up after the new header
            if not data or session.encoder is not encoder:
                return
            if self.codec["ext"] == "flac" and not session.header_done:
                pending += data
                end = flac_header_end(pending)
                if end is None:
                    continue
                session.header, session.header_done = pending[:end], True
                data = pending[end:]
            with session.lock:
                if session.cut_for is not None:
                    # ponytail: a sync found inside audio cuts a frame short, heard as a tick at worst
                    start = data.find(MP3_SYNC)
                    if start >= 0:
                        self.send_chunk(session, data[:start])
                        for q in session.clients:
                            q.put(None)         # ends the track: Sonos moves on to the next one
                        data = data[start:]
                        session.starts[session.cut_for] = session.chunks + 1
                        session.cut_for = None
                self.send_chunk(session, data)

    def send_chunk(self, session, data):
        if not data:
            return
        now = time.monotonic()
        session.chunks += 1
        session.backlog.append((now, session.chunks, data))
        while now - session.backlog[0][0] > self.prebuffer + 0.5:
            session.backlog.popleft()
        for q in session.clients:
            try:
                q.put_nowait(data)
            except queue.Full:
                pass

    # ------------------------------------------------------------ sessions
    def art_url(self, host, art):
        if not art:
            return None
        key = hashlib.sha1(art).hexdigest()[:16]
        self.arts[key] = art
        while len(self.arts) > 8:
            self.arts.popitem(last=False)
        return f"http://{host}:{self.args.http_port}/art/{key}.jpg"

    def open_session(self, key, primary, now):
        session = Session(key, primary)
        self.sessions[key] = session
        self.start_encoder(session)
        log(f"{primary.room}: session opened")
        return session

    def close_session(self, session, stop, now):
        self.sessions.pop(session.key, None)
        self.stop_encoder(session)
        self.last_session_at = now
        for sp in self.speakers.values():
            if sp is not session.primary and sp.joined and (sp.client or sp.rincon) == session.key:
                self.leave_group(sp)
        if stop:
            log(f"{session.primary.room}: stop")
            self.soap(session.primary.ip, AVT, "Stop")

    def release(self, session, now, why):
        """Sonos was given something else: let it play and disconnect the sender."""
        log(f"{session.primary.room}: {why}, disconnecting the sender")
        members = [s for s in self.speakers.values() if s.joined and (s.client or s.rincon) == session.key]
        self.sessions.pop(session.key, None)
        self.stop_encoder(session)
        self.last_session_at = now
        for sp in [session.primary, *members]:
            self.restart(sp, now, "the speaker moved to another source")

    def deliver(self, session, now):
        """Sonos reads title and cover only when told what to play, which restarts its stream."""
        sp = session.primary
        try:
            host = self.args.bind or local_ip(sp.ip)
        except OSError as e:
            log(f"{sp.room}: no route: {e}")
            self.deliver_failed(session, now)
            return
        stream = f"{self.codec['scheme']}http://{host}:{self.args.http_port}/ap2-{session.id}.{self.codec['ext']}"
        main, second = display(sp.title, sp.artist, sp.art, sp.source)
        session.icy, session.icy_serial = second, session.icy_serial + 1
        session.uri = stream
        session.track, session.cut_for = 0, None
        session.starts.clear()
        art = self.art_url(host, sp.art) if sp.title else None
        # a group member would only follow its coordinator
        current = field(self.soap(sp.ip, AVT, "GetMediaInfo"), "CurrentURI")
        if current.startswith("x-rincon:"):
            self.leave_group(sp)
        session.tags[0] = id3_tag(main, second, sp.art if sp.title else None)
        log(f"{sp.room}: playing '{main}' / '{second}'" + (" with cover" if art else ""))
        if self.play(sp, stream, didl(stream, self.codec["protocol"], main, second, art, track=self.gapless)):
            session.delivered, session.shown = True, session.key_of_track()
            session.attempts, session.lost, session.stopped = 0, 0, 0
            session.watch_after = now + WATCH_GRACE
            return
        self.deliver_failed(session, now)

    def track_changed(self, session, now):
        """Shows the new track, without a cut when there is a way."""
        sp = session.primary
        if self.gapless and self.next_track(session, now):
            return
        if self.mode == "text" and self.codec["icy"]:
            session.icy = display(sp.title, sp.artist, None, sp.source)[1]
            session.icy_serial += 1
            session.shown = session.key_of_track()
            log(f"{sp.room}: now '{session.icy}'")
            return
        self.deliver(session, now)

    def next_track(self, session, now):
        """Tells Sonos what follows, then ends the current track where the next one starts."""
        sp = session.primary
        try:
            host = self.args.bind or local_ip(sp.ip)
        except OSError:
            return False
        track = session.track + 1
        uri = f"http://{host}:{self.args.http_port}/ap2-{session.id}-{track}.{self.codec['ext']}"
        main, second = display(sp.title, sp.artist, sp.art, sp.source)
        art = self.art_url(host, sp.art) if sp.title else None
        meta = didl(uri, self.codec["protocol"], main, second, art, track=True)
        # before asking: Sonos reads the start of the track while it answers
        session.tags = {track - 1: session.tags.get(track - 1), track: id3_tag(main, second, sp.art if sp.title else None)}
        if self.soap(sp.ip, AVT, "SetNextAVTransportURI", f"<NextURI>{escape(uri)}</NextURI>"
                     f"<NextURIMetaData>{escape(meta)}</NextURIMetaData>", LOAD_TIMEOUT) is None:
            log(f"{sp.room}: Sonos refuses a next track, loading it instead")
            return False
        log(f"{sp.room}: next '{main}' / '{second}'" + (" with cover" if art else ""))
        with session.lock:
            session.track, session.cut_for = track, track
        session.shown = session.key_of_track()
        session.watch_after = now + WATCH_GRACE
        return True

    def deliver_failed(self, session, now):
        sp = session.primary
        session.delivered = False
        session.attempts += 1
        session.retry_at = now + 2.0
        self.discover_now.set()
        if session.attempts >= DELIVER_RETRIES:
            log(f"{sp.room}: can't be reached, giving up")
            self.release(session, now, "unreachable")

    def watch(self, session, now):
        """Polls what the primary plays: Sonos doesn't tell us when another source takes over."""
        if now < session.poll_at or now < session.watch_after:
            return
        session.poll_at = now + 1.0
        sp = session.primary
        info = self.soap(sp.ip, AVT, "GetTransportInfo")
        media = info and self.soap(sp.ip, AVT, "GetMediaInfo")
        if info is None or media is None:
            session.unreachable += 1
            if session.unreachable == 3:
                self.discover_now.set()     # its address may have changed
            if session.unreachable >= UNREACHABLE_POLLS:
                self.release(session, now, "unreachable")
            return
        session.unreachable = 0
        uri = field(media, "CurrentURI")
        ours = STREAM_PATH.search(uri)      # in gapless, Sonos moves on to each next track of the session
        session.lost = 0 if ours and ours.group(1) == session.id else session.lost + 1
        if session.lost >= (LOST_POLLS if uri else STOPPED_POLLS):
            self.release(session, now, f"moved to {uri[:50] or 'nothing'}")
            return
        state, status = field(info, "CurrentTransportState"), field(info, "CurrentTransportStatus")
        if status.startswith("ERROR"):
            session.errors += 1
            log(f"{sp.room}: reports {status} ({session.errors}/{ERROR_RETRIES})")
            if session.errors > ERROR_RETRIES:
                self.release(session, now, "keeps failing")
            else:
                session.delivered, session.retry_at = False, now + 2.0 * session.errors
            return
        # stopped or paused on the Sonos side: the sender can't know unless we disconnect it
        session.stopped = session.stopped + 1 if state in ("STOPPED", "PAUSED_PLAYBACK") else 0
        if state == "PLAYING":
            session.errors = 0
        if session.stopped >= STOPPED_POLLS:
            self.release(session, now, "stopped from the Sonos side")

    def watch_member(self, session, sp, now):
        media = self.soap(sp.ip, AVT, "GetMediaInfo")
        if media is None:
            return
        sp.lost = 0 if field(media, "CurrentURI") == f"x-rincon:{session.primary.rincon}" else sp.lost + 1
        if sp.lost >= LOST_POLLS:
            sp.joined = False
            self.restart(sp, now, "it left the group")

    def step(self, session, now):
        sp = session.primary
        if session.encoder and session.encoder.poll() is not None:
            session.encoder_restarts += 1
            log(f"{sp.room}: encoder died ({session.encoder_restarts})")
            if session.encoder_restarts > 5:
                self.release(session, now, "encoder keeps dying")
                return
            self.start_encoder(session)
            session.delivered = False
        if not session.delivered:
            if now >= session.retry_at:
                self.deliver(session, now)
            return
        if sp.playing and session.key_of_track() != session.shown and now - sp.info_at >= self.args.track_settle:
            self.track_changed(session, now)
            return
        self.watch(session, now)
        if session.key not in self.sessions:
            return
        polling = session.poll_at == now + 1.0
        for other in self.speakers.values():
            if other is sp or (other.client or other.rincon) != session.key:
                continue
            if other.playing and not other.joined:
                if now < other.join_at:
                    continue
                log(f"{other.room}: joins {sp.room}")
                # uses play() and not a bare SetAVTransportURI: a Sonos that was stopped stays stopped
                other.joined = self.play(other, f"x-rincon:{sp.rincon}")
                other.lost = 0
                if not other.joined:
                    other.join_at = now + JOIN_RETRY
                    self.discover_now.set()     # its address may have changed
            elif other.joined and not other.playing and now - other.changed_at >= self.args.stop_grace:
                self.leave_group(other)
            elif other.joined and polling:
                self.watch_member(session, other, now)

    def reconcile(self, now):
        for session in list(self.sessions.values()):
            sp = session.primary
            if not sp.playing and now - sp.changed_at >= self.args.stop_grace:
                self.close_session(session, stop=True, now=now)
            elif sp.playing and (sp.client or sp.rincon) != session.key:
                # another sender took the speaker over: its own session replaces this one
                log(f"{sp.room}: taken over by another sender")
                self.close_session(session, stop=False, now=now)
        groups = collections.defaultdict(list)
        for sp in self.speakers.values():
            if sp.playing:
                groups[sp.client or sp.rincon].append(sp)
        for key, members in groups.items():
            if key not in self.sessions:
                primary = members[0]
                if (primary.title and primary.art) or now - primary.changed_at >= self.args.start_wait:
                    self.open_session(key, primary, now)
        for session in list(self.sessions.values()):
            self.step(session, now)

    def volume_loop(self):
        # not in the main loop: a slow speaker there holds a slider back by seconds
        while self.running:
            self.volume_wake.wait()
            self.volume_wake.clear()
            self.send_volumes()     # ponytail: one speaker after the other, a thread each if a slow one is felt

    def send_volumes(self):
        for sp in list(self.speakers.values()):
            with self.volume_lock:
                volume, sp.volume_due = sp.volume_due, None
            if volume is not None:
                log(f"{sp.name}: volume {volume}")
                self.soap(sp.ip, RC, "SetVolume", f"<Channel>Master</Channel><DesiredVolume>{volume}</DesiredVolume>")

    def housekeeping(self, now):
        for sp in self.speakers.values():
            if sp.playing and now - max(sp.changed_at, sp.last_audio) > self.args.stall_timeout:
                self.restart(sp, now, f"no audio for {self.args.stall_timeout:.0f} s")
        # a clean start after a burst of activity, once nobody can notice it
        idle = self.args.idle_restart * 60
        if (idle and self.last_session_at is not None and now - self.last_session_at >= idle
                and not self.sessions and not any(s.playing for s in self.speakers.values())):
            self.last_session_at = None
            for sp in self.speakers.values():
                self.restart(sp, now, f"idle for {self.args.idle_restart} min")

    def status(self, now):
        """What plays, for an application: see the README."""
        sessions = []
        for session in list(self.sessions.values()):
            sp = session.primary
            art = None
            if sp.art and sp.title:
                art = hashlib.sha1(sp.art).hexdigest()[:16]
                self.arts[art] = sp.art
            base, since = (sp.progress, sp.progress_at) if sp.progress_at else (0.0, sp.track_at)
            sessions.append({
                "room": sp.room,
                "rooms": [sp.room] + [s.room for s in self.members(session)],
                "title": sp.title or "", "artist": sp.artist or "", "album": sp.album or "",
                "source": sp.source or "",
                "duration": round(sp.duration, 1),
                "position": round(base + now - since, 1) if since else 0,
                "art": f"/art/{art}.jpg" if art else "",
            })
        rooms = [{"room": sp.room, "name": sp.name, "ip": sp.ip, "playing": sp.playing, "joined": sp.joined}
                 for sp in sorted(self.speakers.values(), key=lambda sp: sp.room)]
        return {"version": VERSION, "mode": self.mode, "codec": self.codec["ext"], "sessions": sessions,
                "rooms": rooms, "left_out": sorted(self.skipped)}

    def room_names(self):
        return sorted({sp.room for sp in self.speakers.values()} | self.skipped)

    def members(self, session):
        return [s for s in self.speakers.values()
                if s is not session.primary and s.joined and (s.client or s.rincon) == session.key]

    def apply_stops(self, now):
        rooms, self.wanted_stops = self.wanted_stops, set()
        for session in list(self.sessions.values()):
            if rooms & {session.primary.room, *(s.room for s in self.members(session))}:
                self.soap(session.primary.ip, AVT, "Stop")
                self.release(session, now, "stopped by an application")

    def tick(self, now):
        self.switch_mode()
        self.apply_stops(now)
        self.supervise(now)
        self.reconcile(now)
        self.send_volumes()
        self.housekeeping(now)

    # ------------------------------------------------------------ main loop
    def healthy(self):
        return all(t.is_alive() for t in (self.threads.get("http"), self.threads.get("discovery")) if t)

    def refuse_a_second_bridge(self):
        """Before anything else: a second bridge would stop the streams of the first one."""
        self.listener = socket.socket()  # kept for serve(): two bridges started together cannot both pass
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            self.listener.bind((self.args.bind or "", self.args.http_port))
            self.listener.listen(128)
        except OSError as e:
            self.listener.close()
            sys.exit(f"Port {self.args.http_port} is taken, is the bridge already running? ({e})\n"
                     "To install it as a service: --install-service")

    def run(self):
        self.refuse_a_second_bridge()
        os.makedirs(self.args.runtime_dir, exist_ok=True)
        # a bridge killed outright leaves its children holding the ports
        problems = missing_requirements(self.args)
        if problems:
            sys.exit("\n".join(problems))
        for path in filter(None, (self.args.shairport, self.args.nqptp)):
            try:
                # anchored: --shairport PATH is also on our own command line
                subprocess.run(["pkill", "-f", f"^{re.escape(path)}( |$)"], check=False)
            except OSError:
                pass    # no pkill on a minimal system, and nothing to clean up in a container
        self.spawn_nqptp()
        time.sleep(1)
        self.threads["http"] = threading.Thread(target=self.serve, daemon=True)
        self.threads["http"].start()
        threading.Thread(target=self.volume_loop, daemon=True).start()
        self.threads["discovery"] = threading.Thread(target=self.discovery_loop, daemon=True)
        self.threads["discovery"].start()
        sd_notify("READY=1")
        while self.running:
            try:
                self.tick(time.monotonic())
                self.tick_failures = 0
            except Exception as e:
                self.tick_failures += 1
                log(f"tick failed ({self.tick_failures}): {e!r}")
                if self.tick_failures >= 20:
                    log("too many failures, exiting so that the service manager restarts us")
                    self.shutdown(code=1)
            if self.healthy():
                sd_notify("WATCHDOG=1")
            time.sleep(0.25)

    def shutdown(self, *_, code=0):
        self.running = False
        now = time.monotonic()
        for session in list(self.sessions.values()):
            self.close_session(session, stop=True, now=now)
        for sp in self.speakers.values():
            self.terminate(sp, now)
        if self.nqptp:
            self.nqptp.terminate()
        os._exit(code)

    # ------------------------------------------------------------ HTTP
    def find_session(self, session_id):
        return next((s for s in self.sessions.values() if s.id == session_id), None)

    def serve(self):
        bridge = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"
            timeout = 15    # a Sonos that stopped reading must not hold a thread

            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path.startswith("/art/"):
                    art = bridge.arts.get(self.path[5:].split(".")[0])
                    if not art:
                        self.send_error(404)
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Content-Length", str(len(art)))
                    self.end_headers()
                    self.wfile.write(art)
                    return
                if self.path.startswith("/mode"):
                    self.mode_request()
                    return
                if self.path == "/api/status":
                    self.api_status()
                    return
                if self.path in ("/", "/index.html"):
                    with open(os.path.join(HERE, "ui.html"), "rb") as f:
                        self.reply(200, f.read(), "text/html; charset=utf-8")
                    return
                if self.path in ("/api/log", "/api/config"):
                    if not self.allowed():
                        return
                    if self.path == "/api/log":
                        self.reply(200, json.dumps(list(LOG)).encode(), "application/json")
                    else:
                        self.reply(200, config_text(bridge.args, bridge.room_names()).encode(), "text/plain; charset=utf-8")
                    return
                m = STREAM_PATH.match(self.path)
                session = bridge.find_session(m.group(1)) if m else None
                if not session:
                    self.send_error(404)
                    return
                self.stream(session, int(m.group(2) or 0))

            def mode_request(self):
                # from this machine only: this port is open to the network, for Sonos
                if not same_machine(self.client_address[0], bridge.args.bind):
                    self.send_error(403)
                    return
                wanted = self.path.partition("?set=")[2]
                if wanted and wanted not in MODES:
                    self.send_error(400)
                    return
                bridge.wanted_mode = wanted or None
                self.send_response(200)
                self.end_headers()
                self.wfile.write((wanted or bridge.mode).encode())

            def reply(self, code, body, content_type):
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def allowed(self):
                if api_allowed(self.client_address[0], self.headers.get("Authorization"), bridge.args):
                    return True
                self.send_error(403)
                return False

            def api_status(self):
                body = json.dumps(bridge.status(time.monotonic())).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                path, _, query = self.path.partition("?")
                if not self.allowed():
                    return
                if path == "/api/config":
                    length = int(self.headers.get("Content-Length") or 0)
                    if not 0 < length <= 65536:
                        self.send_error(400)
                        return
                    error = write_config(bridge.args.config_path, self.rfile.read(length).decode("utf8", "replace"))
                    if error:
                        self.reply(400, error.encode(), "text/plain; charset=utf-8")
                        return
                    log(f"settings saved to {bridge.args.config_path}, restarting")
                    self.send_response(204)
                    self.end_headers()
                    # Docker or systemd starts it again, with the new settings
                    threading.Timer(0.5, bridge.shutdown).start()
                    return
                key, _, value = query.partition("=")
                value = urllib.parse.unquote(value)
                if path == "/api/stop" and key == "room" and value:
                    bridge.wanted_stops = bridge.wanted_stops | {value}
                elif path == "/api/mode" and key == "set" and value in MODES:
                    bridge.wanted_mode = value
                else:
                    self.send_error(400)
                    return
                self.send_response(204)
                self.end_headers()

            def do_HEAD(self):
                # Sonos checks a plain track this way, and that must not count as a connection
                m = STREAM_PATH.match(self.path)
                self.send_response(200 if m and bridge.find_session(m.group(1)) else 404)
                self.send_header("Content-Type", bridge.codec["type"])
                self.end_headers()

            def stream(self, session, track=0):
                icy = bridge.codec["icy"] and self.headers.get("Icy-MetaData") == "1"
                self.send_response(200)
                self.send_header("Content-Type", bridge.codec["type"])
                self.send_header("Connection", "close")
                if icy:
                    self.send_header("icy-metaint", str(ICY_INTERVAL))
                self.end_headers()
                flac = bridge.codec["ext"] == "flac"
                alive = lambda: bridge.running and bridge.sessions.get(session.key) is session
                while bridge.codec["wait"] and not track and alive() and not (
                        session.backlog and session.backlog[-1][0] - session.backlog[0][0] >= bridge.prebuffer):
                    time.sleep(0.1)
                q = queue.Queue(CLIENT_QUEUE)
                with session.lock:
                    start = session.starts.get(track, 0)
                    for _, number, chunk in session.backlog:
                        if number >= start:
                            q.put_nowait(chunk)
                    session.clients.append(q)
                log(f"stream: {self.client_address[0]} connected")
                aligned = not flac
                remain, serial = ICY_INTERVAL, -1
                try:
                    if bridge.gapless and session.tags.get(track):
                        self.wfile.write(session.tags[track])
                    while alive():
                        try:
                            data = q.get(timeout=5)
                        except queue.Empty:
                            continue
                        if data is None:
                            return      # the end of this track
                        if not aligned:
                            # a connection must start with the header, then on a frame boundary
                            if not session.header_done:
                                continue
                            start = flac_frame_start(data)
                            if start < 0:
                                continue
                            self.wfile.write(session.header)
                            data, aligned = data[start:], True
                        while icy and len(data) >= remain:
                            self.wfile.write(data[:remain])
                            data = data[remain:]
                            block = b"\0"
                            if serial != session.icy_serial:
                                serial = session.icy_serial
                                block = icy_block(session.icy)
                            self.wfile.write(block)
                            remain = ICY_INTERVAL
                        self.wfile.write(data)
                        if icy:
                            remain -= len(data)
                except OSError:
                    pass
                finally:
                    with session.lock:
                        session.clients.remove(q)
                    log(f"stream: {self.client_address[0]} gone")

        class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        server = Server(self.listener.getsockname(), Handler, bind_and_activate=False)
        server.socket.close()
        server.socket = self.listener
        server.serve_forever()


def codec_settings(spec):
    name, _, quality = spec.partition(":")
    codec = CODECS[name]
    q = quality or codec["quality"]
    return {**codec, "ffmpeg": [a.format(q=q) for a in codec["ffmpeg"]]}


def codec_spec(text):
    name, _, quality = text.partition(":")
    codec = CODECS.get(name)
    if not codec or (quality and not (quality.isdigit() and int(quality) in codec["range"])):
        raise argparse.ArgumentTypeError(f"{text!r}: expected mp3[:32..320] or flac[:0..8]")
    return text


def yes_no(text):
    try:
        return configparser.ConfigParser.BOOLEAN_STATES[text.lower()]
    except KeyError:
        raise argparse.ArgumentTypeError(f"{text!r}: expected yes or no")


def volume(text):
    value = int(text)
    if not 0 <= value <= 100:
        raise argparse.ArgumentTypeError(f"{text}: expected 0 to 100")
    return value


def seconds(text):
    value = float(text)
    if not 0 <= value < 3600:
        raise argparse.ArgumentTypeError(f"{text}: expected seconds, from 0")
    return value


def name_format(text):
    try:
        text.format(room="x")
    except (KeyError, IndexError, ValueError):
        raise argparse.ArgumentTypeError(f"{text!r}: the only placeholder is {{room}}")
    return text


def ipv4(text):
    try:
        socket.inet_aton(text)
    except OSError:
        raise argparse.ArgumentTypeError(f"{text!r}: expected an IPv4 address")
    return text


def room_set(text):
    return {room.strip().casefold() for room in text.split(",") if room.strip()}


ROOM_OPTIONS = {"enabled": yes_no, "name": name_format, "max_volume": volume, "start_volume": volume,
                "artwork": yes_no}
NOT_IN_FILE = ("config_file", "save_config", "install_service", "switch_mode")
MACHINE_PATHS = ("shairport", "nqptp", "ffmpeg", "shairport_config", "runtime_dir")


def read_config(ap, path, known):
    """Sets the options of [common] as defaults, and returns the settings of each room."""
    config = configparser.ConfigParser(interpolation=None)
    try:
        with open(path, encoding="utf8") as f:
            config.read_file(f)
    except (OSError, configparser.Error, UnicodeDecodeError) as e:
        ap.error(f"{path}: {e}")
    rooms, common = {}, {}
    for key, value in config.items("common") if config.has_section("common") else ():
        if key not in known or key in NOT_IN_FILE:
            ap.error(f"{path}: unknown option '{key}' in [common]")
        common[key] = value
    for section in config.sections():
        if section == "common":
            continue
        room = rooms.setdefault(section.casefold(), {})
        for key, value in config.items(section):
            if key not in ROOM_OPTIONS:
                ap.error(f"{path}: option '{key}' can't be set per room, in [{section}]")
            try:
                room[key] = ROOM_OPTIONS[key](value)
            except (argparse.ArgumentTypeError, ValueError) as e:
                ap.error(f"{path}: [{section}] {key}: {e}")
    return common, rooms


def save_config(args):
    """Writes the current settings and the rooms found, as a starting point to edit."""
    if os.path.exists(args.save_config):
        sys.exit(f"{args.save_config} already exists, and could hold your settings")
    found = set(args.sonos)
    try:
        found |= ssdp_search(bind=args.bind)
    except OSError as e:
        print(f"discovery: {e}", file=sys.stderr)
    rooms = sorted({info[1] for info in map(describe, found) if info})
    with open(args.save_config, "x", encoding="utf8") as f:
        f.write(template(args, rooms))
    print(f"{args.save_config}: {len(rooms)} rooms")


def config_text(args, rooms):
    """The settings file, or a commented one to start from."""
    try:
        with open(args.config_path, encoding="utf8") as f:
            return f.read()
    except OSError:
        return template(args, rooms)


def write_config(path, text):
    """Checks the settings as the next start will read them, then writes them. Returns an error, if any."""
    tmp = f"{path}.new"
    try:
        with open(tmp, "w", encoding="utf8") as f:
            f.write(text)
        errors = io.StringIO()
        try:
            with contextlib.redirect_stderr(errors):
                parse_args(["--config-file", tmp])
        except SystemExit:
            os.unlink(tmp)
            return errors.getvalue().strip().splitlines()[-1].replace(tmp, os.path.basename(path))
        os.replace(tmp, path)
    except OSError as e:
        return f"can't write {path}: {e.strerror}"
    return None


def template(args, rooms):
    lines = ["# Every option of --help can go here, without its dashes and with _ instead of -.", "[common]"]
    for key, value in vars(args).items():
        if key in NOT_IN_FILE or key in ("rooms", "config_path"):
            continue
        if isinstance(value, set):
            value = ",".join(sorted(value))
        elif isinstance(value, list):
            value = " ".join(value)
        elif isinstance(value, bool):
            value = "yes" if value else "no"
        active = value not in (None, "") and key not in MACHINE_PATHS
        lines.append(f"{'' if active else '# '}{key} = {'' if value is None else value}")
    lines += ["", "# A section per room overrides [common] for: " + ", ".join(ROOM_OPTIONS)]
    for room in rooms:
        lines += ["", f"[{room}]", "# enabled = yes", f"# name = {args.name}", f"# max_volume = {args.max_volume}"]
    return "\n".join(lines) + "\n"


def missing_requirements(args):
    """What would make the bridge fail later, in words: an empty AirPlay menu says nothing."""
    problems = []
    for name, path in (("shairport-sync", args.shairport), ("nqptp", args.nqptp), ("ffmpeg", args.ffmpeg)):
        if path and not shutil.which(path):
            problems.append(f"{name} not found at {path}: run ./install.sh")
    if sys.platform.startswith("linux") and not os.path.exists("/run/avahi-daemon/socket"):
        problems.append("the Avahi daemon isn't running: sudo apt install avahi-daemon")
    if args.nqptp:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            try:
                s.bind(("", 319))
            except PermissionError:
                problems.append("nqptp needs UDP ports 319 and 320: run with sudo, or use --install-service")
            except OSError:
                pass    # taken: by the nqptp of a system service, or one that is about to exit
    return problems


def switch_mode(args):
    """Asks the running bridge, as only this machine can."""
    query = "" if args.switch_mode == "status" else f"?set={args.switch_mode}"
    try:
        with urllib.request.urlopen(f"http://{args.bind or '127.0.0.1'}:{args.http_port}/mode{query}", timeout=5) as r:
            print(f"mode: {r.read().decode()}")
    except OSError as e:
        sys.exit(f"The bridge doesn't answer on port {args.http_port}: {e}")


def install_service():
    executable = os.environ.get("BRIDGE_EXECUTABLE")
    if not sys.platform.startswith("linux"):
        sys.exit("--install-service is for Linux")
    if not executable:
        sys.exit("--install-service works from a release file. From source, see the README")
    if os.geteuid() != 0:
        sys.exit(f"--install-service needs root: sudo {executable} --install-service")
    if shutil.which("apt-get") and not shutil.which("avahi-daemon"):
        subprocess.run(["apt-get", "install", "-y", "--no-install-recommends", "avahi-daemon"], check=True)
    target = "/usr/local/bin/airplay2-sonos-bridge"
    if os.path.realpath(executable) != target:
        shutil.copy(executable, target + ".new")
        os.chmod(target + ".new", 0o755)
        os.replace(target + ".new", target)     # the running one keeps its file until it restarts
    if subprocess.run(["id", "airplay"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode:
        subprocess.run(["useradd", "--system", "--no-create-home", "airplay"], check=True)
    os.makedirs("/etc/airplay2-sonos-bridge", exist_ok=True)
    shutil.chown("/etc/airplay2-sonos-bridge", "airplay")     # the web page saves the settings there
    ini = os.path.join(os.environ.get("BRIDGE_HOME", HERE), "bridge.ini")
    if os.path.exists(ini) and not os.path.exists("/etc/airplay2-sonos-bridge/bridge.ini"):
        shutil.copy(ini, "/etc/airplay2-sonos-bridge/bridge.ini")
    shutil.copy(os.path.join(HERE, "systemd", "airplay2-sonos-bridge.service"), "/etc/systemd/system/")
    for command in (["daemon-reload"], ["enable", "airplay2-sonos-bridge"], ["restart", "airplay2-sonos-bridge"]):
        subprocess.run(["systemctl", *command], check=True)
    print("Installed and running. Settings: /etc/airplay2-sonos-bridge/bridge.ini. Logs: journalctl -fu airplay2-sonos-bridge")


def parse_args(argv=None):
    # bin/ in a release archive, .deps/ when built from source
    deps = os.path.join(HERE, "bin" if os.path.isdir(os.path.join(HERE, "bin")) else os.path.join(".deps", "bin"))
    ffmpeg = os.path.join(deps, "ffmpeg")
    ap = argparse.ArgumentParser(description="AirPlay 2 to Sonos bridge, built on shairport-sync.")
    ap.add_argument("--version", action="version", version=VERSION)
    ap.add_argument("sonos", nargs="*", help="Sonos IPs, for networks where discovery is blocked")
    ap.add_argument("--config-file", metavar="FILE", help="settings, per room as well (default: bridge.ini next to this file, if any)")
    ap.add_argument("--install-service", action="store_true", help="Linux, with sudo: install this file as a service started at boot, or update it")
    ap.add_argument("--save-config", metavar="FILE", help="write the current settings and the rooms found to FILE, then exit")

    ap.add_argument("--switch-mode", choices=[*MODES, "status"], help="change the mode of the running bridge until it restarts, or show it")

    group = ap.add_argument_group("audio")
    group.add_argument("--mode", choices=MODES, default="gapless", help="on a track change. " + "; ".join(f"{k}: {v}" for k, v in MODES.items()) + " (default: %(default)s)")
    group.add_argument("--codec", type=codec_spec, default="mp3", metavar="mp3[:32..320]|flac[:0..8]", help="format sent to Sonos, with its bitrate or compression level (default: %(default)s, 320 kbit/s)")
    group.add_argument("--prebuffer", type=seconds, metavar="S", help="seconds of audio Sonos holds ahead, sent at once on connection (default: 2 for MP3, 3 for FLAC). More resists a poor network, and delays the sound and the title")

    group = ap.add_argument_group("rooms, can also be set per room in the file")
    group.add_argument("--name", type=name_format, default="{room}+", help="speaker name in the AirPlay menu (default: %(default)s)")
    group.add_argument("--max-volume", type=volume, default=100, help="Sonos volume with the slider at full (default: %(default)s)")
    group.add_argument("--start-volume", type=volume, default=50, help="highest volume applied when a session starts (default: %(default)s)")
    group.add_argument("--artwork", type=yes_no, default=True, metavar="yes|no", help="show the cover (default: yes)")
    group.add_argument("--enabled", type=yes_no, default=True, metavar="yes|no", help="offer rooms in the AirPlay menu (default: yes)")
    group.add_argument("--only", type=room_set, default=set(), metavar="ROOMS", help="comma-separated rooms to offer, all others left out")
    group.add_argument("--exclude", type=room_set, default=set(), metavar="ROOMS", help="comma-separated rooms to leave out")


    group = ap.add_argument_group("timings, in seconds")
    group.add_argument("--start-wait", type=seconds, default=START_WAIT, metavar="S", help="wait for title and cover before starting (default: %(default)s)")
    group.add_argument("--track-settle", type=seconds, default=TRACK_SETTLE, metavar="S", help="wait for track information to settle before updating Sonos (default: %(default)s)")
    group.add_argument("--stop-grace", type=seconds, default=STOP_GRACE, metavar="S", help="how long a stop can last and still be a track change (default: %(default)s)")
    group.add_argument("--stall-timeout", type=seconds, default=STALL_TIMEOUT, metavar="S", help="restart an instance that plays without audio for this long (default: %(default)s)")
    group.add_argument("--idle-restart", type=int, default=30, metavar="MIN", help="restart idle instances this long after the last session, in minutes, 0 to disable (default: %(default)s)")

    group = ap.add_argument_group("network")
    group.add_argument("--bind", type=ipv4, metavar="IP", help="address for discovery and audio, on a machine with several networks (default: the one that reaches each Sonos)")
    group.add_argument("--http-port", type=int, default=7099, help="port of the audio stream (default: %(default)s)")
    group.add_argument("--api-token", metavar="TOKEN", help="lets applications on other machines send commands, see the README; the status can be read without it")
    group.add_argument("--first-port", type=int, default=7021, help="AirPlay port of the first speaker (default: %(default)s)")

    group = ap.add_argument_group("paths")
    group.add_argument("--shairport", default=os.path.join(deps, "shairport-sync"))
    group.add_argument("--nqptp", default=os.path.join(deps, "nqptp"), help="empty if a system service runs it")
    group.add_argument("--ffmpeg", default=ffmpeg if os.path.exists(ffmpeg) else "ffmpeg")
    group.add_argument("--shairport-config", default=os.path.join(HERE, "shairport-sync.conf"), help="settings of the instances, for what the bridge doesn't expose")
    group.add_argument("--runtime-dir", default=os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "airplay2-sonos-bridge"))

    known = ap.parse_known_args(argv)[0]
    path = known.config_file or os.path.join(os.environ.get("BRIDGE_HOME", HERE), "bridge.ini")
    common, rooms = read_config(ap, path, vars(known)) if known.config_file or os.path.exists(path) else ({}, {})
    sonos = common.pop("sonos", "").split()
    ap.set_defaults(**common)   # strings go through the option's type, and the command line wins
    args = ap.parse_args(argv)
    for action in ap._actions:     # argparse checks the choices of the command line, not of the file
        value = getattr(args, action.dest, None)
        if action.choices and value is not None and value not in action.choices:
            ap.error(f"{path}: {action.dest} = {value}: choose from {', '.join(action.choices)}")
    args.sonos = args.sonos or sonos
    args.rooms = rooms
    args.config_path = path
    return args


def main():
    args = parse_args()
    if args.install_service:
        install_service()
        return
    if args.switch_mode:
        switch_mode(args)
        return
    if args.save_config:
        save_config(args)
        return
    bridge = Bridge(args)
    signal.signal(signal.SIGTERM, bridge.shutdown)
    signal.signal(signal.SIGINT, bridge.shutdown)
    bridge.run()


if __name__ == "__main__":
    main()
