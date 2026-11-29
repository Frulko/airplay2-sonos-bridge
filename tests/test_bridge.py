"""Run with: python3 -m unittest discover tests"""
import contextlib
import html
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bridge as b


class FakeProc:
    def __init__(self):
        self.code = None
        self.stdin = self
        self.stdout = self

    def poll(self):
        return self.code

    def terminate(self):
        self.code = 0

    kill = terminate

    def close(self):
        pass


class FakeBridge(b.Bridge):
    """The real logic, without processes or a network: Sonos is a dict per IP."""

    def __init__(self, **options):
        super().__init__(b.parse_args(["--nqptp", "", "--mode", "reload"]))
        self.calls = []
        self.spawned = []
        self.sonos = {}
        self.reachable = True
        for key, value in options.items():
            setattr(self.args, key, value)
        self.set_mode(self.args.mode)

    def add(self, room, ip, current=""):
        rincon = f"RINCON_{room}"
        self.speakers[rincon] = b.Speaker(rincon, ip, room, f"{room} AP2", 7000 + len(self.speakers), "/nonexistent")
        self.sonos[ip] = {"uri": current, "state": "STOPPED", "status": "OK"}
        return self.speakers[rincon]

    def spawn(self, sp):
        sp.proc = FakeProc()
        self.spawned.append(sp.room)

    def start_encoder(self, session):
        session.encoder = FakeProc()

    def soap(self, ip, service, action, args="", timeout=3):
        if not self.reachable:
            return None
        self.calls.append((ip, action))
        sonos = self.sonos[ip]
        if action == "SetAVTransportURI":
            sonos["uri"] = b.html.unescape(b.field(args, "CurrentURI"))
            sonos["meta"] = b.html.unescape(b.field(args, "CurrentURIMetaData"))
        elif action == "Play":
            sonos["state"] = "PLAYING"
        elif action == "Stop":
            sonos["state"] = "STOPPED"
        elif action == "BecomeCoordinatorOfStandaloneGroup":
            sonos["uri"] = ""
        elif action == "SetVolume":
            sonos["volume"] = int(b.field(args, "DesiredVolume"))
        elif action == "GetMediaInfo":
            return f"<CurrentURI>{b.escape(sonos['uri'])}</CurrentURI>"
        elif action == "GetTransportInfo":
            return (f"<CurrentTransportState>{sonos['state']}</CurrentTransportState>"
                    f"<CurrentTransportStatus>{sonos['status']}</CurrentTransportStatus>")
        return "<ok/>"

    def actions(self, ip):
        return [a for i, a in self.calls if i == ip and not a.startswith("Get")]

    def start_playing(self, sp, now, client="phone", title="Tape", artist="Parcels", art=b"jpg"):
        self.on_item(sp, "clip", client.encode(), now)
        self.on_item(sp, "pbeg", b"", now)
        if title:
            self.on_item(sp, "minm", title.encode(), now)
            self.on_item(sp, "asar", artist.encode(), now)
        if art:
            self.on_item(sp, "PICT", art, now)
        sp.proc = sp.proc or FakeProc()

    def run_for(self, start, seconds, step=1.0):
        now = start
        while now < start + seconds:
            for sp in self.speakers.values():
                if sp.playing:
                    sp.last_audio = now
            self.tick(now)
            now += step
        return now


class Pure(unittest.TestCase):
    def test_volume_uses_the_whole_slider(self):
        self.assertEqual(b.sonos_volume(-144, 60), 0)
        self.assertEqual(b.sonos_volume(0, 60), 60)
        self.assertEqual(b.sonos_volume(-15, 60), 30)

    def test_partial_metadata_items_wait_for_the_rest(self):
        item = (b'<item><type>636f7265</type><code>6d696e6d</code><length>4</length>\n'
                b'<data encoding="base64">\nVGFwZQ==</data></item>')
        self.assertEqual(b.parse_items(item + b"<item><ty"), ([("minm", b"Tape")], b"<item><ty"))

    def test_display(self):
        self.assertEqual(b.display("Tape", "Parcels", b"x", "iPhone"), ("Tape", "Parcels"))
        self.assertEqual(b.display("Tape", "Parcels", None, "iPhone"), ("AirPlay - iPhone", "Parcels - Tape"))
        self.assertEqual(b.display(None, None, None, None), ("AirPlay", b.NO_INFO))

    def test_didl_escapes_what_the_sender_gives(self):
        meta = b.didl("http://x/a", "p", "R&B <1>", "", None)
        self.assertIn("R&amp;B &lt;1&gt;", meta)
        self.assertNotIn("albumArtURI", meta)

    def test_icy_block(self):
        self.assertEqual(b.icy_block(""), b"\0")
        self.assertEqual(len(b.icy_block("abc")), 33)
        self.assertIn("’".encode(), b.icy_block("l'homme"))

    def test_flac_header_end(self):
        block = bytes([0x80, 0, 0, 2]) + b"xx"
        self.assertEqual(b.flac_header_end(b"fLaC" + block + b"frames"), 10)
        self.assertIsNone(b.flac_header_end(b"fLaC" + block[:-1]))
        self.assertIsNone(b.flac_header_end(b"fL"))

    def test_flac_frame_start_ignores_a_sync_inside_audio(self):
        header = bytes([0xff, 0xf8, 0xc9, 0x18, 0x00])
        frame = header + bytes([b.flac_crc8(header)]) + b"\0" * 16
        self.assertEqual(b.flac_frame_start(b"\xff\xf8\xc9\x18\x00\x00garbage" + frame), 13)
        self.assertEqual(b.flac_frame_start(b"no frame here" + b"\0" * 16), -1)


class ReviewFixes(unittest.TestCase):
    def setUp(self):
        self.bridge = FakeBridge()
        self.a = self.bridge.add("A", "1.1.1.1")
        self.c = self.bridge.add("C", "1.1.1.3")
        self.addCleanup(setattr, b, "local_ip", b.local_ip)
        b.local_ip = lambda peer: "9.9.9.9"

    def test_second_sender_replaces_the_first_without_a_release(self):
        br = self.bridge
        now = br.run_for(100, 5)
        br.start_playing(self.a, now, client="phone")
        now = br.run_for(now, 15)
        br.on_item(self.a, "clip", b"laptop", now)
        now = br.run_for(now, 20)
        self.assertEqual(list(br.sessions), ["laptop"])
        self.assertTrue(self.a.playing)
        self.assertIn(br.sessions["laptop"].id, br.sonos["1.1.1.1"]["uri"])

    def test_second_sender_takes_a_group_member_for_its_own_group(self):
        br = self.bridge
        e = br.add("E", "1.1.1.5")
        now = br.run_for(100, 5)
        br.start_playing(self.a, now, client="phone")
        br.start_playing(self.c, now, client="phone")
        br.start_playing(e, now, client="laptop")
        now = br.run_for(now, 15)
        self.assertTrue(self.c.joined)
        br.on_item(self.c, "pend", b"", now)
        br.start_playing(self.c, now + 0.5, client="laptop")
        spawned = list(br.spawned)
        now = br.run_for(now + 1, 20)
        self.assertEqual(br.spawned, spawned)   # not thrown out after a few seconds
        self.assertEqual(self.c.client, "laptop")
        self.assertEqual(br.sonos["1.1.1.3"]["uri"], f"x-rincon:{e.rincon}")
        self.assertIn(br.sessions["phone"].id, br.sonos["1.1.1.1"]["uri"])

    def test_no_route_is_retried_and_does_not_break_the_tick(self):
        def no_route(peer):
            raise OSError("Network is unreachable")
        b.local_ip = no_route
        br = self.bridge
        now = br.run_for(100, 5)
        br.start_playing(self.a, now)
        now = br.run_for(now, 5)
        session = br.sessions["phone"]
        self.assertFalse(session.delivered)
        self.assertGreater(session.attempts, 0)
        b.local_ip = lambda peer: "9.9.9.9"
        br.run_for(now, 5)
        self.assertTrue(session.delivered)

    def test_nqptp_crash_loop_backs_off_and_instances_still_start(self):
        br = self.bridge
        br.args.nqptp = "/bin/nqptp"
        spawns = []

        def dead_on_arrival():
            spawns.append(1)
            br.nqptp = FakeProc()
            br.nqptp.code = 1
        br.spawn_nqptp = dead_on_arrival
        br.spawn_nqptp()
        spawns.clear()
        br.run_for(100, 60, step=0.25)
        self.assertLessEqual(len(spawns), 8)
        self.assertIn("A", br.spawned)

    def test_bad_metadata_is_skipped(self):
        good = (b'<item><type>636f7265</type><code>6d696e6d</code><length>4</length>\n'
                b'<data encoding="base64">\nVGFwZQ==</data></item>')
        bad = good.replace(b"VGFwZQ==", b"VGFwZ")
        self.assertEqual(b.parse_items(bad + good), ([("minm", b"Tape")], b""))
        with self.assertRaises(ValueError):
            self.bridge.on_item(self.a, "pvol", b"nope", 1.0)  # caught per item by read_meta

    def test_failed_join_waits_before_retrying(self):
        br = self.bridge
        now = br.run_for(100, 5)
        br.start_playing(self.a, now)
        br.start_playing(self.c, now)
        now = br.run_for(now, 5)
        real, attempts = br.play, []

        def refuse(sp, uri, metadata=""):
            if uri.startswith("x-rincon:"):
                attempts.append(now)
                return False
            return real(sp, uri, metadata)
        br.play = refuse
        self.c.joined = False
        br.run_for(now, 20, step=0.25)
        self.assertLessEqual(len(attempts), 5)
        self.assertTrue(br.discover_now.is_set())


class Options(unittest.TestCase):
    def ini(self, text):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        path = os.path.join(d, "bridge.ini")
        with open(path, "w") as f:
            f.write(text)
        return path

    def rejected(self, *argv):
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            b.parse_args(list(argv))

    def test_file_then_room_then_command_line(self):
        path = self.ini("[common]\ncodec = flac:8\nmax_volume = 60\nstart_wait = 1\nsonos = 1.1.1.1 1.1.1.2\n"
                        "[Cuisine]\nmax_volume = 30\nname = Kitchen\n[Bureau]\nenabled = no\n")
        args = b.parse_args(["--config-file", path, "--start-volume", "10", "--nqptp", ""])
        self.assertEqual((args.codec, args.max_volume, args.start_wait), ("flac:8", 60, 1.0))
        self.assertEqual(args.sonos, ["1.1.1.1", "1.1.1.2"])
        br = b.Bridge(args)
        self.assertEqual(br.setting("cuisine", "max_volume"), 30)
        self.assertEqual(br.setting("Salon", "max_volume"), 60)
        self.assertEqual(br.setting("Salon", "start_volume"), 10)
        self.assertIn("8", br.codec["ffmpeg"])
        self.assertFalse(br.offered("Bureau"))
        args = b.parse_args(["--config-file", path, "--codec", "mp3:192"])
        self.assertIn("192k", b.Bridge(args).codec["ffmpeg"])

    def test_mistakes_are_refused_at_startup(self):
        self.rejected("--codec", "ogg")
        self.rejected("--codec", "mp3:999")
        self.rejected("--codec", "flac:9")
        self.rejected("--name", "{nope}")
        self.rejected("--max-volume", "101")
        self.rejected("--bind", "eth0")
        self.rejected("--config-file", "/nonexistent")
        self.rejected("--config-file", self.ini("[common]\ncodek = mp3\n"))
        self.rejected("--config-file", self.ini("[common]\ncodec = ogg\n"))
        self.rejected("--config-file", self.ini("[Cuisine]\ncodec = mp3\n"))
        self.rejected("--config-file", self.ini("[Cuisine]\nmax_volume = 200\n"))

    def test_only_and_exclude(self):
        br = b.Bridge(b.parse_args(["--only", "Cuisine, Bureau", "--exclude", "bureau"]))
        self.assertTrue(br.offered("CUISINE"))
        self.assertFalse(br.offered("Bureau"))
        self.assertFalse(br.offered("Salon"))

    def test_missing_requirements_are_named(self):
        args = b.parse_args(["--shairport", "/nonexistent/shairport-sync", "--nqptp", "", "--ffmpeg", "/nonexistent/ffmpeg"])
        problems = "\n".join(b.missing_requirements(args))
        self.assertIn("shairport-sync not found", problems)
        self.assertIn("ffmpeg not found", problems)
        self.assertEqual(b.parse_args([]).name, "{room}+")

    def test_left_out_room_is_not_offered_or_called(self):
        br = FakeBridge()
        br.args.exclude = {"cuisine"}
        br.add_speaker("1.1.1.1", "RINCON_X", "Cuisine")
        self.assertEqual(br.speakers, {})
        self.assertEqual(br.calls, [])

    def test_saved_config_reads_back(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        path = os.path.join(d, "saved.ini")
        self.addCleanup(setattr, b, "ssdp_search", b.ssdp_search)
        self.addCleanup(setattr, b, "describe", b.describe)
        b.ssdp_search = lambda bind=None: {"1.1.1.1"}
        b.describe = lambda ip: ("RINCON_X", "Salle de bain")
        with contextlib.redirect_stdout(io.StringIO()):
            b.save_config(b.parse_args(["--save-config", path, "--codec", "flac:3", "--only", "a,b", "--mode", "text"]))
        args = b.parse_args(["--config-file", path])
        self.assertEqual((args.codec, args.only, args.mode), ("flac:3", {"a", "b"}, "text"))
        self.assertEqual(args.max_volume, 100)
        self.assertIn("salle de bain", args.rooms)
        with self.assertRaises(SystemExit):
            b.save_config(b.parse_args(["--save-config", path]))

    def test_room_volume_and_source_mode_means_no_reload(self):
        br = FakeBridge(mode="source")
        br.args.rooms = {"a": {"max_volume": 40}}
        self.addCleanup(setattr, b, "local_ip", b.local_ip)
        b.local_ip = lambda peer: "9.9.9.9"
        a = br.add("A", "1.1.1.1")
        now = br.run_for(100, 2)
        br.start_playing(a, now)
        self.assertIsNone(a.title)
        br.on_item(a, "pvol", b"0,0,0,0", now)
        now = br.run_for(now, 15)
        self.assertLessEqual(br.sonos["1.1.1.1"]["volume"], 40)
        loads = br.actions("1.1.1.1").count("SetAVTransportURI")
        br.on_item(a, "minm", b"Next track", now)
        br.run_for(now, 10)
        self.assertEqual(br.actions("1.1.1.1").count("SetAVTransportURI"), loads)


class TrackChanges(unittest.TestCase):
    def setUp(self):
        self.addCleanup(setattr, b, "local_ip", b.local_ip)
        b.local_ip = lambda peer: "9.9.9.9"

    def playing(self, **options):
        br = FakeBridge(**options)
        a = br.add("A", "1.1.1.1")
        now = br.run_for(100, 2)
        br.start_playing(a, now)
        return br, a, br.run_for(now, 15)

    def next_song(self, br, a, now):
        br.on_item(a, "minm", b"Next song", now)
        return br.run_for(now, 6)

    def loads(self, br):
        return br.actions("1.1.1.1").count("SetAVTransportURI")

    def test_default_never_cuts_on_a_track_change(self):
        self.assertEqual(b.parse_args(["--nqptp", ""]).mode, "gapless")

    def test_reload_mode_reloads(self):
        br, a, now = self.playing()
        self.next_song(br, a, now)
        self.assertEqual(self.loads(br), 2)

    def test_shairport_warnings_reach_the_log_and_the_chatter_does_not(self):
        br, a, now = self.playing()
        a.source = None
        lines = [b'warning: lost sync\n', b'Source: "Mac"\n', b'1.234 "rtp.c:12" some debug\n']
        with mock.patch.object(b, "log") as log:
            br.read_log(a, lines)
        self.assertEqual(a.source, "Mac")
        self.assertEqual([c.args[0] for c in log.call_args_list], [f"{a.room}: shairport-sync: warning: lost sync"])

    def test_text_updates_the_stream_and_never_reloads(self):
        br, a, now = self.playing(mode="text")
        self.assertIsNone(a.art)
        serial = br.sessions["phone"].icy_serial
        self.next_song(br, a, now)
        session = br.sessions["phone"]
        self.assertEqual(self.loads(br), 1)
        self.assertGreater(session.icy_serial, serial)
        self.assertIn("Next song", session.icy)

    def test_gapless_chains_without_reloading(self):
        br, a, now = self.playing(mode="gapless")
        self.next_song(br, a, now)
        session = br.sessions["phone"]
        self.assertEqual(self.loads(br), 1)
        self.assertEqual(br.actions("1.1.1.1").count("SetNextAVTransportURI"), 1)
        self.assertEqual(session.cut_for, 1)
        self.assertEqual(session.shown, session.key_of_track())

    def test_gapless_next_track_of_the_session_is_not_another_source(self):
        br, a, now = self.playing(mode="gapless")
        now = self.next_song(br, a, now)
        session = br.sessions["phone"]
        br.sonos["1.1.1.1"]["uri"] = f"http://1.1.1.1:7099/ap2-{session.id}-1.mp3"
        now = br.run_for(now, 15)
        self.assertIs(br.sessions.get("phone"), session)
        br.sonos["1.1.1.1"]["uri"] = "x-sonos-spotify:track"
        br.run_for(now, 15)
        self.assertNotIn("phone", br.sessions)

    def test_gapless_tag_is_ready_when_sonos_is_asked_to_chain(self):
        br, a, now = self.playing(mode="gapless")
        session, seen, soap = br.sessions["phone"], [], br.soap
        def spy(ip, service, action, *rest, **options):
            if action == "SetNextAVTransportURI":
                seen.append(session.tags.get(session.track + 1))
            return soap(ip, service, action, *rest, **options)
        br.soap = spy
        self.next_song(br, a, now)
        self.assertTrue(seen and seen[0].startswith(b"ID3"))

    def test_volume_leaves_at_once_even_when_the_main_loop_is_busy(self):
        br, a, now = self.playing()
        br.volume_wake.clear()
        br.running = True
        thread = threading.Thread(target=br.volume_loop, daemon=True)
        thread.start()
        br.on_item(a, "pvol", b"-15.00,0,0,0", now)
        deadline = time.monotonic() + 2
        while "SetVolume" not in br.actions("1.1.1.1") and time.monotonic() < deadline:
            time.sleep(0.01)
        br.running = False
        br.volume_wake.set()
        self.assertIn("SetVolume", br.actions("1.1.1.1"))

    def test_gapless_keeps_its_head_start(self):
        br = b.Bridge(b.parse_args(["--nqptp", ""]))
        self.assertTrue(br.gapless and br.codec["wait"])

    def test_id3_tag_holds_title_artist_and_cover(self):
        tag = b.id3_tag("Été", "Artiste", b"\xff\xd8cover")
        self.assertEqual(tag[:5], b"ID3\3\0")
        size = sum(byte << shift for byte, shift in zip(tag[6:10], (21, 14, 7, 0)))
        self.assertEqual(size, len(tag) - 10)
        for part in (b"TIT2", "Été".encode("utf-16"), b"TPE1", b"APIC", b"image/jpeg\0\3\0\xff\xd8cover"):
            self.assertIn(part, tag)
        self.assertNotIn(b"APIC", b.id3_tag("a", "b"))

    def test_switching_mode_reloads_once_and_applies(self):
        br, a, now = self.playing()
        self.assertFalse(br.gapless)
        br.wanted_mode = "gapless"
        now = br.run_for(now, 3)
        self.assertEqual((br.mode, br.gapless), ("gapless", True))
        self.assertEqual(self.loads(br), 2)
        self.assertIn("audio/mpeg", br.sonos["1.1.1.1"]["meta"])
        self.assertEqual(br.sonos["1.1.1.1"]["uri"][:7], "http://")
        self.next_song(br, a, now)
        self.assertEqual(self.loads(br), 2)
        now = br.run_for(now + 6, 1)
        br.wanted_mode = "source"
        br.run_for(now, 3)
        self.assertEqual(self.loads(br), 3)
        self.assertIsNone(a.title)
        self.assertIn("AirPlay", br.sonos["1.1.1.1"]["meta"])

    def test_second_bridge_exits_before_touching_anything(self):
        with socket.socket() as taken:
            taken.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            taken.bind(("", 0))
            taken.listen()
            port = str(taken.getsockname()[1])
            br = b.Bridge(b.parse_args(["--nqptp", "", "--http-port", port]))
            with mock.patch.object(b.subprocess, "run") as run, self.assertRaises(SystemExit) as stop:
                br.run()
        self.assertIn(port, str(stop.exception))
        run.assert_not_called()

    def test_stereo_pair_is_offered_through_the_speaker_that_takes_commands(self):
        state = html.escape('<ZoneGroups><ZoneGroup Coordinator="LEFT"><ZoneGroupMember UUID="LEFT" ZoneName="Salon" ChannelMapSet="x"/>'
                            '<ZoneGroupMember UUID="RIGHT" ZoneName="Salon" Invisible="1" ChannelMapSet="x"/></ZoneGroup></ZoneGroups>')
        answer = mock.MagicMock()
        answer.read.return_value = f"<ZoneGroupState>{state}</ZoneGroupState>".encode()
        with mock.patch.object(b.urllib.request, "urlopen", return_value=answer):
            self.assertEqual(b.hidden_speakers("1.1.1.1"), {"RIGHT"})
        for found, offered in (({"ip-right", "ip-left"}, ["ip-left"]), ({"ip-right"}, [])):   # whichever answers first
            br = b.Bridge(b.parse_args(["--nqptp", ""]))
            names = {"ip-right": ("RIGHT", "Salon"), "ip-left": ("LEFT", "Salon")}
            with mock.patch.object(b, "ssdp_search", return_value=found), mock.patch.object(br, "soap", return_value=""), \
                    mock.patch.object(b, "hidden_speakers", return_value={"RIGHT"}), mock.patch.object(b, "describe", side_effect=names.get):
                br.discover()
            self.assertEqual([s.ip for s in br.speakers.values()], offered)

    def test_two_bridges_started_together_cannot_both_pass(self):
        first = b.Bridge(b.parse_args(["--nqptp", "", "--http-port", "0"]))
        first.refuse_a_second_bridge()
        self.addCleanup(first.listener.close)
        port = str(first.listener.getsockname()[1])
        with self.assertRaises(SystemExit):
            b.Bridge(b.parse_args(["--nqptp", "", "--http-port", port])).refuse_a_second_bridge()

    def test_status_gives_what_plays_with_duration_and_position(self):
        br, a, now = self.playing(mode="gapless")
        a.title, a.artist = "Titre", "Artiste"
        br.on_item(a, "astm", (200000).to_bytes(4, "big"), now)
        br.on_item(a, "minm", b"Nouveau", now + 0.5)
        session = br.status(now + 10.5)["sessions"][0]
        self.assertEqual((session["room"], session["title"], session["duration"], session["position"]), (a.room, "Nouveau", 200.0, 10.0))
        br.on_item(a, "prgr", b"44100/88200/4454100", now + 11)
        session = br.status(now + 12)["sessions"][0]
        self.assertEqual((session["duration"], session["position"]), (100.0, 2.0))
        br.on_item(a, "minm", b"Sans duree", now + 20)
        self.assertEqual(br.status(now + 21)["sessions"][0]["duration"], 0.0)

    def test_stop_from_an_application_stops_sonos_and_the_sender(self):
        br, a, now = self.playing()
        br.wanted_stops = {a.room}
        br.run_for(now, 1)
        self.assertNotIn("phone", br.sessions)
        self.assertIn("Stop", br.actions("1.1.1.1"))

    def test_commands_need_this_machine_or_the_token(self):
        args = b.parse_args(["--nqptp", "", "--api-token", "secret"])
        args.bind = "1.2.3.4"
        with mock.patch.object(b, "same_machine", return_value=False):
            self.assertFalse(b.api_allowed("9.9.9.9", None, args))
            self.assertFalse(b.api_allowed("9.9.9.9", "Bearer wrong", args))
            self.assertTrue(b.api_allowed("9.9.9.9", "Bearer secret", args))
            args.api_token = None
            self.assertFalse(b.api_allowed("9.9.9.9", "Bearer ", args))

    def test_status_and_commands_over_http(self):
        br = b.Bridge(b.parse_args(["--nqptp", "", "--http-port", "17092"]))
        br.refuse_a_second_bridge()
        threading.Thread(target=br.serve, daemon=True).start()
        time.sleep(0.3)
        status = json.load(urllib.request.urlopen("http://127.0.0.1:17092/api/status", timeout=3))
        self.assertEqual((status["mode"], status["sessions"]), ("gapless", []))
        post = lambda q: urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:17092{q}", method="POST"), timeout=3).status
        self.assertEqual(post("/api/stop?room=Grand%20Salon"), 204)
        self.assertEqual(br.wanted_stops, {"Grand Salon"})
        self.assertEqual(post("/api/mode?set=text"), 204)
        self.assertEqual(br.wanted_mode, "text")
        with self.assertRaises(urllib.error.HTTPError):
            post("/api/mode?set=nope")

    def test_web_page_log_and_settings(self):
        ini = os.path.join(tempfile.mkdtemp(), "bridge.ini")
        self.addCleanup(shutil.rmtree, os.path.dirname(ini))
        with mock.patch.dict(os.environ, {"BRIDGE_HOME": os.path.dirname(ini)}):
            br = b.Bridge(b.parse_args(["--nqptp", "", "--http-port", "17091", "--api-token", "secret"]))
        self.assertEqual(br.args.config_path, ini)
        br.shutdown = mock.Mock()
        br.refuse_a_second_bridge()
        threading.Thread(target=br.serve, daemon=True).start()
        time.sleep(0.3)
        url = "http://127.0.0.1:17091"
        self.assertIn(b"<title>", urllib.request.urlopen(url + "/", timeout=3).read())
        b.log("hello")
        self.assertIn("hello", json.load(urllib.request.urlopen(url + "/api/log", timeout=3))[-1])
        self.assertIn("[common]", urllib.request.urlopen(url + "/api/config", timeout=3).read().decode())
        save = lambda text, auth=None: urllib.request.urlopen(urllib.request.Request(
            url + "/api/config", data=text.encode(), method="POST", headers={"Authorization": auth} if auth else {}), timeout=3)
        with self.assertRaises(urllib.error.HTTPError) as e:
            save("[common]\nmode = nope\n")
        self.assertIn("nope", e.exception.read().decode())
        self.assertFalse(os.path.exists(ini))
        self.assertEqual(save("[common]\nmode = text\n").status, 204)
        self.assertEqual(b.parse_args(["--config-file", ini]).mode, "text")
        time.sleep(0.7)
        br.shutdown.assert_called_once()
        with mock.patch.object(b, "same_machine", return_value=False):
            for path in ("/api/log", "/api/config"):
                with self.assertRaises(urllib.error.HTTPError):
                    urllib.request.urlopen(url + path, timeout=3)
            with self.assertRaises(urllib.error.HTTPError):
                save("[common]\n")
            self.assertEqual(save("[common]\nmode = reload\n", "Bearer secret").status, 204)

    def test_mode_can_only_be_changed_from_this_machine_and_to_a_real_mode(self):
        args = b.parse_args(["--nqptp", "", "--http-port", "17093"])
        br = b.Bridge(args)
        br.refuse_a_second_bridge()
        threading.Thread(target=br.serve, daemon=True).start()
        time.sleep(0.3)
        get = lambda q: urllib.request.urlopen(f"http://127.0.0.1:17093/mode{q}", timeout=3).read().decode()
        self.assertEqual(get(""), "gapless")
        self.assertEqual(get("?set=text"), "text")
        self.assertEqual(br.wanted_mode, "text")
        with self.assertRaises(urllib.error.HTTPError):
            get("?set=nope")
        self.assertFalse(b.same_machine("192.168.1.20", None))
        self.assertTrue(b.same_machine("192.168.1.20", "192.168.1.20"))

    def test_gapless_reloads_when_sonos_refuses(self):
        br, a, now = self.playing(mode="gapless")
        soap = br.soap
        br.soap = lambda ip, service, action, args="", timeout=3: (
            None if action == "SetNextAVTransportURI" else soap(ip, service, action, args, timeout))
        self.next_song(br, a, now)
        self.assertEqual(self.loads(br), 2)


class Sessions(unittest.TestCase):
    def setUp(self):
        self.bridge = FakeBridge()
        self.a = self.bridge.add("A", "1.1.1.1")
        self.c = self.bridge.add("C", "1.1.1.3")
        self.ip_patch = b.local_ip
        b.local_ip = lambda peer: "9.9.9.9"
        self.addCleanup(lambda: setattr(b, "local_ip", self.ip_patch))

    def test_start_waits_for_track_info_then_shows_it_once(self):
        br = self.bridge
        br.start_playing(self.a, 100.0, title=None, art=None)
        br.tick(100.5)
        self.assertEqual(br.actions("1.1.1.1"), [])
        br.on_item(self.a, "minm", b"Tape", 100.8)
        br.on_item(self.a, "asar", b"Parcels", 100.8)
        br.on_item(self.a, "PICT", b"jpg", 100.9)
        br.run_for(101.0, 10)
        self.assertEqual(br.actions("1.1.1.1").count("SetAVTransportURI"), 1)
        self.assertIn("<dc:title>Tape</dc:title>", br.sonos["1.1.1.1"]["meta"])
        self.assertIn("albumArtURI", br.sonos["1.1.1.1"]["meta"])

    def test_no_info_shows_the_source_after_the_wait(self):
        self.a.source = "iPhone"
        self.bridge.start_playing(self.a, 100.0, title=None, art=None)
        self.bridge.run_for(100.0, 4)
        self.assertIn("AirPlay - iPhone", self.bridge.sonos["1.1.1.1"]["meta"])

    def test_track_change_restarts_once_after_settling(self):
        br = self.bridge
        br.start_playing(self.a, 100.0)
        now = br.run_for(100.0, 3)
        br.calls.clear()
        for i in range(3):      # zapping
            br.on_item(self.a, "minm", f"Song {i}".encode(), now)
            now = br.run_for(now, 1)
        br.run_for(now, 5)
        self.assertEqual(br.actions("1.1.1.1").count("SetAVTransportURI"), 1)
        self.assertIn("Song 2", br.sonos["1.1.1.1"]["meta"])

    def test_takes_over_from_another_source(self):
        br = self.bridge
        br.sonos["1.1.1.1"].update(uri="x-sonos-vli:spotify", state="PLAYING")
        br.start_playing(self.a, 100.0)
        br.run_for(100.0, 2)
        self.assertIn("/ap2-", br.sonos["1.1.1.1"]["uri"])

    def test_takes_over_a_speaker_in_someone_elses_group(self):
        br = self.bridge
        br.sonos["1.1.1.1"].update(uri="x-rincon:RINCON_OTHER")
        br.start_playing(self.a, 100.0)
        br.run_for(100.0, 2)
        actions = br.actions("1.1.1.1")
        self.assertLess(actions.index("BecomeCoordinatorOfStandaloneGroup"), actions.index("SetAVTransportURI"))

    def test_other_source_disconnects_the_sender_and_leaves_sonos_alone(self):
        br = self.bridge
        br.start_playing(self.a, 100.0)
        now = br.run_for(100.0, 15)
        br.sonos["1.1.1.1"]["uri"] = "x-sonos-vli:spotify"
        br.calls.clear()
        proc = self.a.proc
        br.run_for(now, 8)
        self.assertEqual(br.sessions, {})
        self.assertEqual(proc.code, 0)
        self.assertNotIn("Stop", br.actions("1.1.1.1"))
        self.assertEqual(br.sonos["1.1.1.1"]["uri"], "x-sonos-vli:spotify")
        self.assertIn("A", br.spawned)

    def test_a_short_glitch_is_not_another_source(self):
        br = self.bridge
        br.start_playing(self.a, 100.0)
        now = br.run_for(100.0, 15)
        uri = br.sonos["1.1.1.1"]["uri"]
        br.sonos["1.1.1.1"]["uri"] = ""
        now = br.run_for(now, 3)
        br.sonos["1.1.1.1"]["uri"] = uri
        br.run_for(now, 10)
        self.assertEqual(len(br.sessions), 1)

    def test_stop_from_the_sonos_app_disconnects_the_sender(self):
        br = self.bridge
        br.start_playing(self.a, 100.0)
        now = br.run_for(100.0, 15)
        br.sonos["1.1.1.1"]["state"] = "STOPPED"
        br.run_for(now, 8)
        self.assertEqual(br.sessions, {})

    def test_sonos_error_reloads_then_gives_up(self):
        br = self.bridge
        br.start_playing(self.a, 100.0)
        now = br.run_for(100.0, 15)
        br.calls.clear()
        br.sonos["1.1.1.1"]["status"] = "ERROR_LOST_CONNECTION"
        br.run_for(now, 120)
        self.assertGreaterEqual(br.actions("1.1.1.1").count("SetAVTransportURI"), 2)
        self.assertEqual(br.sessions, {})

    def test_pause_on_the_sender_stops_then_resume_restarts(self):
        br = self.bridge
        br.start_playing(self.a, 100.0)
        now = br.run_for(100.0, 5)
        br.on_item(self.a, "paus", b"", now)
        now = br.run_for(now, 5)
        self.assertEqual(br.sonos["1.1.1.1"]["state"], "STOPPED")
        self.assertEqual(br.sessions, {})
        br.on_item(self.a, "prsm", b"", now)
        br.run_for(now, 1)
        self.assertEqual(br.sonos["1.1.1.1"]["state"], "PLAYING")

    def test_track_change_gap_keeps_the_session(self):
        br = self.bridge
        br.start_playing(self.a, 100.0)
        now = br.run_for(100.0, 5)
        session = next(iter(br.sessions.values()))
        br.on_item(self.a, "pend", b"", now)
        now = br.run_for(now, 1)
        br.on_item(self.a, "prsm", b"", now)
        br.run_for(now, 3)
        self.assertIs(next(iter(br.sessions.values())), session)

    def test_second_speaker_joins_and_leaves(self):
        br = self.bridge
        br.start_playing(self.a, 100.0)
        now = br.run_for(100.0, 3)
        br.start_playing(self.c, now)
        now = br.run_for(now, 3)
        self.assertEqual(br.sonos["1.1.1.3"]["uri"], "x-rincon:RINCON_A")
        self.assertEqual(len(br.sessions), 1)
        br.on_item(self.c, "pend", b"", now)
        br.run_for(now, 5)
        self.assertIn("BecomeCoordinatorOfStandaloneGroup", br.actions("1.1.1.3"))
        self.assertEqual(len(br.sessions), 1)

    def test_member_taken_elsewhere_is_disconnected_alone(self):
        br = self.bridge
        br.start_playing(self.a, 100.0)
        br.start_playing(self.c, 100.0)
        now = br.run_for(100.0, 15)
        primary_proc, member_proc = self.a.proc, self.c.proc
        br.sonos["1.1.1.3"]["uri"] = "x-sonos-vli:spotify"
        br.run_for(now, 8)
        self.assertEqual(member_proc.code, 0)
        self.assertIsNone(primary_proc.code)
        self.assertEqual(len(br.sessions), 1)

    def test_primary_unticked_moves_the_stream(self):
        br = self.bridge
        br.start_playing(self.a, 100.0)
        br.start_playing(self.c, 100.0)
        now = br.run_for(100.0, 5)
        br.on_item(self.a, "pend", b"", now)
        br.run_for(now, 6)
        self.assertIs(next(iter(br.sessions.values())).primary, self.c)
        self.assertIn("/ap2-", br.sonos["1.1.1.3"]["uri"])

    def test_two_senders_get_two_sessions(self):
        br = self.bridge
        br.start_playing(self.a, 100.0, client="phone")
        br.start_playing(self.c, 100.0, client="laptop")
        br.run_for(100.0, 3)
        self.assertEqual(len(br.sessions), 2)
        self.assertIn("/ap2-", br.sonos["1.1.1.1"]["uri"])
        self.assertIn("/ap2-", br.sonos["1.1.1.3"]["uri"])
        self.assertNotEqual(br.sonos["1.1.1.1"]["uri"], br.sonos["1.1.1.3"]["uri"])

    def test_sonos_unreachable_retries_then_releases(self):
        br = self.bridge
        br.start_playing(self.a, 100.0)
        now = br.run_for(100.0, 15)
        br.reachable = False
        now = br.run_for(now, 5)
        self.assertEqual(len(br.sessions), 1)
        self.assertTrue(br.discover_now.is_set())
        br.run_for(now, 15)
        self.assertEqual(br.sessions, {})

    def test_a_start_that_fails_is_retried(self):
        br = self.bridge
        br.reachable = False
        br.start_playing(self.a, 100.0)
        now = br.run_for(100.0, 6)
        br.reachable = True
        br.run_for(now, 3)
        self.assertEqual(br.sonos["1.1.1.1"]["state"], "PLAYING")


class Resilience(unittest.TestCase):
    def setUp(self):
        self.bridge = FakeBridge()
        self.a = self.bridge.add("A", "1.1.1.1")
        self.ip_patch = b.local_ip
        b.local_ip = lambda peer: "9.9.9.9"
        self.addCleanup(lambda: setattr(b, "local_ip", self.ip_patch))

    def test_crash_loop_backs_off(self):
        br = self.bridge
        now = 1000.0
        times = []
        for _ in range(240):
            br.supervise(now)
            if br.spawned:
                times.append(now)
                br.spawned.clear()
                self.a.proc.code = 1    # dies at once
            now += 0.25
        gaps = [b - a for a, b in zip(times, times[1:])]
        self.assertGreater(gaps[-1], gaps[0])

    def test_crash_during_playback_stops_sonos_and_comes_back(self):
        br = self.bridge
        br.supervise(0.0)
        br.spawned.clear()
        br.start_playing(self.a, 100.0)
        now = br.run_for(100.0, 5)
        self.a.proc.code = -11
        br.run_for(now, 10)
        self.assertEqual(br.sessions, {})
        self.assertEqual(br.sonos["1.1.1.1"]["state"], "STOPPED")
        self.assertEqual(br.spawned, ["A"])

    def test_stuck_instance_is_restarted(self):
        br = self.bridge
        br.start_playing(self.a, 100.0)
        now = br.run_for(100.0, 5)
        proc = self.a.proc
        self.a.last_audio = now
        for t in range(int(b.STALL_TIMEOUT) + 5):
            br.tick(now + t)        # no audio any more
        self.assertEqual(proc.code, 0)
        self.assertIn("A", br.spawned)

    def test_encoder_crash_reloads_the_stream(self):
        br = self.bridge
        br.start_playing(self.a, 100.0)
        now = br.run_for(100.0, 3)
        session = next(iter(br.sessions.values()))
        br.calls.clear()
        session.encoder.code = 1
        br.run_for(now, 3)
        self.assertEqual(br.actions("1.1.1.1").count("SetAVTransportURI"), 1)
        self.assertIsNone(session.encoder.code)

    def test_idle_restart_happens_once_after_a_session(self):
        br = self.bridge
        br.args.idle_restart = 1
        br.tick(0.0)
        br.spawned.clear()
        br.run_for(2.0, 120)
        self.assertEqual(br.spawned, [], "nothing to clean without a session")
        br.start_playing(self.a, 200.0)
        now = br.run_for(200.0, 3)
        br.on_item(self.a, "pend", b"", now)
        now = br.run_for(now, 5)
        br.spawned.clear()
        br.run_for(now, 200)
        self.assertEqual(br.spawned, ["A"])

    def test_volume_keeps_the_last_of_a_burst_and_limits_the_start(self):
        br = self.bridge
        br.start_playing(self.a, 100.0)
        br.on_item(self.a, "pvol", b"0.00,0,0,0", 100.0)
        br.send_volumes()
        self.assertEqual(br.sonos["1.1.1.1"]["volume"], 50)
        br.calls.clear()
        for db in (b"-3.00,0,0,0", b"-2.00,0,0,0", b"-1.00,0,0,0"):
            br.on_item(self.a, "pvol", db, 101.0)
        br.send_volumes()
        self.assertEqual(br.actions("1.1.1.1"), ["SetVolume"])
        self.assertEqual(br.sonos["1.1.1.1"]["volume"], 97)

    def test_address_change_is_followed(self):
        br = self.bridge
        br.add_speaker("1.1.1.9", "RINCON_A", "A")
        self.assertEqual(self.a.ip, "1.1.1.9")
        self.assertEqual(len(br.speakers), 1)

    def test_stereo_pair_is_offered_once(self):
        br = self.bridge
        br.add_speaker("1.1.1.9", "RINCON_A2", "A")
        self.assertEqual(len(br.speakers), 1)


@unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
class RealStream(unittest.TestCase):
    """The real encoder and HTTP server, fed with noise."""

    def setUp(self):
        # feed() runs faster than real time, the backlog is counted in wall-clock time
        self.prebuffer = ["--prebuffer", "0.2"]

    def stream(self, codec, port=None):
        self.port = port or (17099 if codec == "mp3" else 17098)
        args = b.parse_args(["--codec", codec, "--mode", "reload", "--nqptp", "", "--http-port", str(self.port), *self.prebuffer])
        br = b.Bridge(args)
        br.running = True
        sp = b.Speaker("R", "127.0.0.1", "R", "R", 1, "/nonexistent")
        session = b.Session("k", sp)
        br.sessions["k"] = session
        br.start_encoder(session)
        session.icy, session.icy_serial = "Parcels", 1
        return br, session

    def feed(self, session, seconds=3):
        noise = os.urandom(48000 * 8)
        for _ in range(seconds * 10):
            session.encoder.stdin.write(noise[:38400])
            time.sleep(0.02)

    def get(self, br, session, ext, headers, feeder, size=40000):
        import threading
        br.refuse_a_second_bridge()
        threading.Thread(target=br.serve, daemon=True).start()
        time.sleep(0.3)
        threading.Thread(target=feeder, daemon=True).start()
        request = urllib.request.Request(f"http://127.0.0.1:{self.port}/ap2-{session.id}.{ext}", headers=headers)
        with urllib.request.urlopen(request, timeout=10) as r:
            return r.headers, r.read(size)

    def test_mp3_with_icy(self):
        br, session = self.stream("mp3")
        self.addCleanup(br.stop_encoder, session)
        headers, data = self.get(br, session, "mp3", {"Icy-MetaData": "1"}, lambda: self.feed(session))
        self.assertEqual(headers["icy-metaint"], str(b.ICY_INTERVAL))
        self.assertEqual(data[b.ICY_INTERVAL:b.ICY_INTERVAL + 1 + 32], b.icy_block("Parcels"))

    def test_flac_connection_starts_with_the_backlog(self):
        br, session = self.stream("flac", port=17097)
        self.addCleanup(br.stop_encoder, session)
        self.feed(session, 4)
        # nothing is fed any more: only the backlog can answer this
        _, data = self.get(br, session, "flac", {}, lambda: None, size=40000)
        self.assertTrue(data.startswith(b"fLaC"))
        self.assertEqual(len(data), 40000)

    def test_mp3_reconnection_gets_a_head_start_without_waiting(self):
        br, session = self.stream("mp3", port=17095)
        self.addCleanup(br.stop_encoder, session)
        self.feed(session, 2)
        time.sleep(0.2)
        # nothing is fed any more: only the backlog can answer this
        _, data = self.get(br, session, "mp3", {}, lambda: None, size=4000)
        self.assertEqual(len(data), 4000)

    def test_gapless_next_track_continues_where_the_last_one_stopped(self):
        self.port = 17094
        args = b.parse_args(["--mode", "gapless", "--nqptp", "", "--http-port", "17094", *self.prebuffer])
        br = b.Bridge(args)
        sp = b.Speaker("R", "127.0.0.1", "R", "R", 1, "/nonexistent")
        session = b.Session("k", sp)
        br.sessions["k"] = session
        br.start_encoder(session)
        self.addCleanup(br.stop_encoder, session)
        br.refuse_a_second_bridge()
        threading.Thread(target=br.serve, daemon=True).start()

        def feed():     # never the same twice: the check below compares frames
            for _ in range(80):
                session.encoder.stdin.write(os.urandom(38400))
                time.sleep(0.02)
        threading.Thread(target=feed, daemon=True).start()
        time.sleep(0.5)
        first = urllib.request.urlopen(f"http://127.0.0.1:17094/ap2-{session.id}.mp3", timeout=10)
        part = first.read(4000)
        session.track, session.cut_for = 1, 1
        rest = first.read()     # ends by itself: the track was cut
        second = urllib.request.urlopen(f"http://127.0.0.1:17094/ap2-{session.id}-1.mp3", timeout=10).read(4000)
        self.assertTrue(second.startswith(b.MP3_SYNC))
        self.assertNotIn(second[:400], part + rest)     # nothing is heard twice
        head = urllib.request.Request(f"http://127.0.0.1:17094/ap2-{session.id}-1.mp3", method="HEAD")
        self.assertEqual(urllib.request.urlopen(head, timeout=5).status, 200)

    def test_flac_encoder_restart_clears_the_backlog(self):
        br, session = self.stream("flac", port=17096)
        self.addCleanup(lambda: br.stop_encoder(session))
        self.feed(session, 1)
        time.sleep(0.2)
        self.assertTrue(session.backlog)
        br.stop_encoder(session)
        br.start_encoder(session)
        self.assertFalse(session.backlog)

    def test_flac_decodes_when_joining_mid_stream(self):
        br, session = self.stream("flac")
        self.addCleanup(br.stop_encoder, session)
        # let the stream run first, as when Sonos reconnects on a track change
        self.feed(session, 1)
        # the read cuts the last frame, so the decoder below stops well before it
        headers, data = self.get(br, session, "flac", {}, lambda: self.feed(session), size=400000)
        self.assertEqual(headers["Content-Type"], "audio/flac")
        self.assertTrue(data.startswith(b"fLaC"))
        with tempfile.NamedTemporaryFile(suffix=".flac") as f:
            f.write(data)
            f.flush()
            out = subprocess.run(["ffmpeg", "-v", "error", "-xerror", "-i", f.name, "-t", "0.3", "-f", "null", "-"],
                                 capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)


if __name__ == "__main__":
    unittest.main()
