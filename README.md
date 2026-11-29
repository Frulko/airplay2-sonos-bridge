# airplay2-sonos-bridge

Play to older Sonos speakers from the AirPlay menu of an iPhone or a Mac, with
AirPlay 2 multi-room selection: tick several rooms, and they play together.

Sonos S1 speakers such as the Play:1 and Play:3 have no AirPlay at all. This bridge
runs on a small always-on machine on the same network and makes each room appear as
an AirPlay 2 speaker.

> **Status:** early. Tested with an iPhone, on a Mac running the bridge, with a Play:1
> and a Play:3 on S1 firmware 11.16.1. See [What has been tested](#what-has-been-tested).

## How it works

```mermaid
flowchart LR
    S[iPhone or Mac] -- "AirPlay 2" --> A & B
    subgraph bridge
        A[shairport-sync<br>Kitchen] -- PCM --> E[ffmpeg]
        B[shairport-sync<br>Office] -. "PCM, discarded" .-> X[ ]
        E --> H[HTTP stream]
    end
    H --> K[Sonos Kitchen]
    K -- "Sonos group" --> O[Sonos Office]
    style X fill:none,stroke:none
```

[shairport-sync](https://github.com/mikebrady/shairport-sync) does the real AirPlay 2
work: pairing, encryption, timing and decoding. One instance runs per room.

The bridge does not keep those instances in sync, and does not need to. Rooms selected
together by a sender form a session: the first one receives the stream, the others are
put in its Sonos group, and their audio is read and thrown away. Sonos handles the
synchronisation between rooms as it always does.

Each sender gets its own session, so two people can play to different rooms.

## What it does

| Situation | Behaviour |
|---|---|
| A room is ticked | The stream starts as soon as title and cover arrive (2 s at most) |
| Another room is ticked | It joins the Sonos group of the first |
| The first room is unticked | The stream restarts on a remaining room, with a short cut |
| The track changes | Title, artist and cover update, with a cut of about 4 s (see [Limitations](#limitations)) |
| The sender gives no track information | Sonos shows `AirPlay - <device name>` |
| A volume slider moves | That room's Sonos volume follows |

### When something else happens

| Event | Behaviour | Detected within |
|---|---|---|
| Sonos already plays another source, or belongs to a group, when AirPlay starts | AirPlay takes over | Immediately |
| Spotify Connect, the Sonos app or line-in takes over during AirPlay | The other source keeps playing and the sender is disconnected | 3 s, up to 9 s just after a track change |
| Playback is stopped from the Sonos app | The sender is disconnected | 5 s |
| A room is taken out of the group | Only that room's sender connection is closed | 3 s |
| Sonos reports a playback error | The stream is reloaded three times, then the sender is disconnected | Seconds |
| Sonos is unreachable | Retried, its address looked up again, and the session ended within a minute | 3 s |
| A Sonos changes IP address | Followed through discovery | At the next failed call, or 60 s |
| A speaker is added to the network | Offered in the AirPlay menu | 60 s |
| A sender stays connected without sending audio | Its instance is restarted | 20 s |
| `shairport-sync` crashes | Restarted, waiting up to 30 s if it keeps crashing | 250 ms |
| `nqptp` crashes | Restarted, along with every instance | 250 ms |
| The encoder crashes | Restarted and the stream reloaded, up to five times per session | 250 ms |
| The bridge crashes or hangs | Restarted by systemd, which also cleans up what is left | 60 s at most |
| Nothing has played for 30 minutes after a session | Instances restart to start clean | |

A sender cannot be told to reconnect: after a crash or a disconnection, select the
speaker again in the AirPlay menu.

## Requirements

- macOS, or Debian and its derivatives
- Python 3.9 or later, with no extra packages
- Sonos speakers and the machine on the same network, with multicast allowed
- UDP ports 319 and 320 free, as `nqptp` needs them for itself. This rules out running
  next to another AirPlay 2 receiver using PTP on the same machine

Expect around 5% of a low-end CPU (Atom x5-Z8350) and under 100 MB of memory. These are
estimates from measuring each stage on that CPU and the whole bridge on a Mac.

## Install

Download the file for your machine from the
[latest release](https://github.com/Frulko/airplay2-sonos-bridge/releases/latest), and run it:

```sh
curl -LO https://github.com/Frulko/airplay2-sonos-bridge/releases/latest/download/airplay2-sonos-bridge-linux-x86_64
chmod +x airplay2-sonos-bridge-linux-x86_64
sudo ./airplay2-sonos-bridge-linux-x86_64
```

There are files for `linux-x86_64`, `linux-aarch64` and `macos-arm64`. Each holds
`shairport-sync`, `nqptp`, a small FFmpeg and their libraries, and needs on the machine:

| Needs | Why | Where |
|---|---|---|
| Python 3.9 or later | The bridge is written in it | Debian has it. On macOS, it comes with `xcode-select --install` |
| The Avahi daemon | `shairport-sync` announces speakers with it | Linux only: `sudo apt install avahi-daemon` |
| `sudo` | `nqptp` listens on UDP ports 319 and 320 | Linux only, and not with the service below |

A file downloaded with a browser on macOS first needs `xattr -d com.apple.quarantine <file>`.

Speakers are discovered automatically and appear as `<room>+`. If discovery is blocked on
your network, give their addresses: `./airplay2-sonos-bridge-linux-x86_64 192.168.1.20 192.168.1.21`.

On macOS, the AirPlay Receiver setting can stay on, as the bridge uses other ports.

### As a Linux service

```sh
sudo ./airplay2-sonos-bridge-linux-x86_64 --install-service
journalctl -fu airplay2-sonos-bridge
```

It installs what is missing, starts at boot and restarts after a crash or a hang. To
update, download the new file and run the same command.

### With Docker

On a Linux host, a NAS included, with [`compose.yaml`](compose.yaml):

```sh
mkdir airplay2-sonos-bridge && cd airplay2-sonos-bridge
curl -LO https://raw.githubusercontent.com/Frulko/airplay2-sonos-bridge/main/compose.yaml
docker compose up -d
docker compose logs -f
```

The image is `ghcr.io/frulko/airplay2-sonos-bridge`, for `amd64` and `arm64`. It needs the
host's network, for AirPlay, Sonos discovery and `nqptp`, so it does not work with Docker
Desktop on macOS or Windows. Settings go in `config/bridge.ini`, which this writes from the
rooms found: `docker compose run --rm bridge --save-config /config/bridge.ini`.

The container runs its own Avahi. If the rooms don't show up in AirPlay, or the host's own
Bonjour services stop working, use the host's Avahi instead, as shown in `compose.yaml`.

On a Synology, in Container Manager: create a project from `compose.yaml` in a shared folder.

### From source

```sh
git clone https://github.com/Frulko/airplay2-sonos-bridge.git
cd airplay2-sonos-bridge
./install.sh      # builds the pinned shairport-sync and nqptp into .deps/, asks for sudo on Linux
./bridge.py
```

`--install-service` only works from a release file. From source, adapt `ExecStart` in
`systemd/airplay2-sonos-bridge.service`.

### Options

Each option can be given on the command line or in a file. The command line wins.

| Option | Default | Purpose |
|---|---|---|
| `--mode` | `gapless` | What happens on a track change, see [Modes](#modes) |
| `--codec` | `mp3` | `mp3[:32..320]` in kbit/s, or `flac[:0..8]` for the compression level. See [Audio quality](#audio-quality) |
| `--prebuffer` | `2` MP3, `3` FLAC | Seconds of audio Sonos holds ahead, sent at once on connection. More resists a poor network, and delays the sound and the title. The default for MP3 matches the 2000 ms AirConnect recommends for Sonos |
| `--name` | `{room}+` | Name in the AirPlay menu |
| `--max-volume` | `100` | Sonos volume with the slider at full |
| `--start-volume` | `50` | Highest volume applied when a session starts |
| `--artwork` | `yes` | Cover |
| `--enabled` | `yes` | Offer rooms in the AirPlay menu. Mostly useful per room |
| `--only`, `--exclude` | | Comma-separated rooms to offer or to leave out |
| `--start-wait` | `1` | Seconds to wait for title and cover before starting |
| `--track-settle` | `2` | Seconds for track information to settle before updating Sonos |
| `--stop-grace` | `2.5` | Seconds a stop can last and still count as a track change |
| `--stall-timeout` | `20` | Seconds without audio before restarting an instance |
| `--idle-restart` | `30` | Minutes before the clean restart, `0` to disable |
| `--bind` | | IPv4 address for discovery and audio, on a machine with several networks |
| `--http-port` | `7099` | Port of the audio stream |
| `--first-port` | `7021` | AirPlay port of the first speaker |
| `--shairport-config` | `shairport-sync.conf` | Settings of the instances, for what the bridge doesn't expose |

`--bind` doesn't reach the instances: to restrict AirPlay itself to one network, set
`interface` in `shairport-sync.conf`.

### Web page

`http://<the bridge's machine>:7099/` shows what plays, with the cover, and the rooms. It
changes the mode and stops a room. With the API token (`api_token`), it also shows the log
and edits the settings file; saving checks it, then restarts the bridge, which Docker or
systemd start again. From the bridge's own machine, no token is needed.

### Home app

The speakers can be added to the Home app, as `shairport-sync` supports it: in Home settings,
set *Allow Speaker & TV Access* to *Anyone On the Same Network*, without a password, then
*Add Accessory*, *More options…*. While AirPlay plays, the Home app then controls the volume,
play and pause, and the next and previous track.

If the speakers show as *Not Responding*, turn IPv6 off on the bridge's machine, at least in
Avahi (`use-ipv6=no` in `/etc/avahi/avahi-daemon.conf`), then remove and add them again
([shairport-sync #1869](https://github.com/mikebrady/shairport-sync/issues/1869)). The Docker
image does it for its own Avahi.

The Home app can't show the title and cover, nor change the volume when AirPlay isn't
playing: for that, Apple uses a protocol that `shairport-sync` doesn't implement.

### Configuration file

The bridge reads `bridge.ini` next to its file, `/etc/airplay2-sonos-bridge/bridge.ini`
as a service, or the file given to `--config-file`. To start from your current settings
and rooms, add `--save-config bridge.ini`.

`[common]` holds any option, and a section named after a room overrides `enabled`, `name`,
`max_volume`, `start_volume` and `artwork` for that room:

```ini
[common]
codec = mp3:320
max_volume = 60

[Cuisine]
name = Kitchen
max_volume = 40

[Garage]
enabled = no
```

A mistake in the file stops the bridge at startup with a message saying where it is.
Changes apply at the next start.

### Modes

| Mode | Sonos shows | On a track change |
|---|---|---|
| `gapless` | Title, artist, cover | Tracks are chained without reloading the stream. The title follows about 3.5 s later (MP3; other codecs reload) |
| `reload` | Title, artist, cover | A cut of about 4 s |
| `text` | `AirPlay - <device>`, then artist and title | No cut, no cover (MP3) |
| `source` | `AirPlay - <device>` | No cut |

`--mode` or `mode =` in the file sets the mode at start. To change it while the bridge runs,
with one short cut and until it restarts:

```sh
airplay2-sonos-bridge --switch-mode text
airplay2-sonos-bridge --switch-mode status
```

## Audio quality

The sender chooses what it sends. In testing it was always AAC at 48 kHz.
`shairport-sync` also advertises ALAC, so a lossless source may arrive lossless.

| | `mp3` | `flac` |
|---|---|---|
| Compression added by the bridge | Lossy, 320 kbit/s | None, reduced to 16 bits with dither |
| Network | 320 kbit/s | About 1 Mbit/s, varies with the music |
| CPU on an Atom x5-Z8350 | 6 to 9% of a core | About 2% of a core |
| Second line on Sonos | Updated inside the stream | Depends on what Sonos shows from the track information |
| Delay added on connection | None | `--prebuffer`, 3 s |
| Tested on real speakers | Yes | Yes, for a few minutes |

Volume is applied by Sonos and never to the audio itself, so nothing is lost to it.

## Limitations

- **In `reload` mode, and with FLAC, track changes cut the sound for about 4 s.** Sonos only
  reads the title and cover when told what to play, which restarts its stream. A sender that
  crossfades announces the next track in the middle of the music, so the cut lands there.
  `gapless`, the default, avoids this with MP3. See [Modes](#modes).
- **Video is out of sync.** Sonos buffers several seconds, and this is not compensated.
- **Changing the volume from the Sonos app does not move the slider** on the sender.
- **The two sides of a stereo pair** are offered as one room, but this has not been
  tested with a real pair.
- **A machine with several network interfaces** may not discover speakers on all of
  them. Pass their addresses in that case.

## What has been tested

On real hardware (iPhone, Mac, Play:1, Play:3 on S1):

- Playing to one room and to a group, ticking and unticking rooms
- Track changes, title, artist and cover, and per-room volume

By the test suite, against a simulated Sonos:

- Source changes, Sonos errors and unreachable speakers, crashes and restarts
- The real encoder and HTTP server, for both formats

On a Mac, by killing processes: restarts of `shairport-sync` and `nqptp`.

**Not tested yet:** a real switch to Spotify Connect, and running
on Linux, including the install script and the systemd service.

```sh
python3 -m unittest discover tests
```

## Releasing

```sh
make release              # tests, next version from the commits, tag, push, follows the workflow
make release BUMP=minor   # patch, minor, major or X.Y.Z
make release-dry          # shows what would happen
make release-undo TAG=v0.1.2
```

The tag starts `.github/workflows/ci.yml`: tests, then a file per platform, built on Debian 12
on Linux and checked on a clean machine, then a GitHub release with checksums.

## Credits

- [shairport-sync](https://github.com/mikebrady/shairport-sync) and
  [nqptp](https://github.com/mikebrady/nqptp) by Mike Brady and contributors do all of
  the AirPlay 2 work. This project would not exist without them. They keep their own
  licenses, including GPL v2 for `nqptp`, which release files carry in `licenses/`.
  `patches/` holds a one-line fix that `install.sh` applies to `shairport-sync`.
- [AirConnect](https://github.com/philippe44/AirConnect) by philippe44 showed that
  AirPlay to Sonos could work, and much of what is known here about how Sonos handles
  streams and ICY metadata was learned from running and reading it. It is a good choice
  if you only need AirPlay 1, or more than Sonos. No code is shared with it.
- [FFmpeg](https://ffmpeg.org) encodes the audio.

Not affiliated with Apple or Sonos. AirPlay and Sonos are trademarks of their owners.

## Built with AI

Most of this code, its tests and this README were written by
[Claude Code](https://claude.com/claude-code), an AI coding tool, directed by a human
who set the goals, made the choices and tried it on real speakers. Please review it as
you would any code from a stranger, and read
[What has been tested](#what-has-been-tested) before relying on it.

## License

[MIT](LICENSE), for the code in this repository.
