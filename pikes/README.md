# Pikes

Peer-to-peer calling and texting, 2004-style. No central server, no
accounts. You run a little program, it's a node, and it finds your buddies by
itself:

1. **On your network.** Nodes broadcast a beacon, so people nearby just show up.
2. **On your Tailscale tailnet.** Pikes reads `tailscale status` and knocks on
   each machine.
3. **By address.** Add someone by `host:port`.
4. **Through a Pikes Room.** A Room is a tiny server *anyone* can run. It helps
   people find each other, relays connections when a direct one can't be made,
   and holds messages for people who are offline. You can host one with one
   click.

Everything between two people is end-to-end encrypted, so a Room only ever
carries sealed bytes. (Channels inside a Room, like `#general`, are the
exception: the Room host can read those, and the app says so.)

## Texts, group chats and calls

- **Texting:** double-click a buddy. Messages show ✓ when sent and ✓✓ when
  delivered. If they're offline, the message waits with a Room (✉) or in your
  outbox (⌛) and arrives when they're back.
- **Group chats:** click **+ Group** (or right-click a buddy → *Start a group
  with...*), pick people, and optionally give it a name. Everyone in the
  group keeps a copy of the member list, and each message goes to each member
  separately, end-to-end encrypted, so there's still no server. Anyone in
  the group can add people or rename it. Members don't need to be buddies
  with each other.
- **Group calls:** press **☎ Group call** in a group. Everyone online rings.
  If you miss it, the group shows *call on* and the button changes to **Join
  call**. Up to 8 people, as a mesh: you send your voice to each person
  directly (about 128 kbit/s each), so it's best on a LAN or tailnet, or with
  a good upload speed.

In the terminal version: `/group new Crew bob carol`, then `/to Crew` and type,
or `/call Crew`.

## Your Pike ID

Your identity is a key pair made the first time you run Pikes. Your Pike ID
is a fingerprint of the public key, for example `TZ5Z-TP2U-YEAQ-5RQJ`. Nobody
hands out IDs and nobody can take yours. Give it to people so they can add you.
`identity.json` in your profile *is* you, so back it up and keep it private.

## Run it

You need Python 3.9+ with `pip install pynacl numpy` (see `requirements.txt`).

| | |
|---|---|
| Desktop app (Windows, Linux, macOS) | `python3 pikes.py` |
| Terminal version | `python3 pikes.py --cli` (`/help` for commands) |
| Host a Room | `python3 pikes-room.py --name "Pikes Peak"`, or in the app: ☰ → Host a Room |
| Print your Pike ID | `python3 pikes.py id` |
| Start hidden (what login autostart runs) | `python3 pikes.py --background` |
| Tests | `python3 -m unittest discover -s tests -v` |

Options: `--profile DIR` (default `~/.pikes`), `--name`, `--port` (default 14115).
Run two profiles on one computer and they get different ports automatically.

**Calls** on Linux use PulseAudio/PipeWire (`parec`/`pacat`) or ALSA
(`arecord`/`aplay`), which are already installed on most desktops. On Windows
and macOS run `pip install sounddevice`. Voice is 16 kHz G.711 µ-law, about
128 kbit/s, deliberately old-school so no codec library is needed. It's
great on a LAN or tailnet and fine on most home internet.

## Getting calls with the window closed

The first time you open Pikes, it asks whether to **start when you log in**.
Say yes, and Pikes waits hidden in the background from then on. A call pops
up the call window, and a message pops up a chat window (plus a desktop
notification on Linux). You can turn it on or off any time in **☰ → Start
Pikes when I log in**. It adds:

| OS | autostart entry |
|---|---|
| Linux | `~/.config/autostart/pikes.desktop` |
| Windows | `Pikes.vbs` in your Startup folder (runs with `pythonw`, so no console) |
| macOS | `~/Library/LaunchAgents/net.pikes.node.plist` |

Closing the buddy list just hides it (turn that off with **☰ → Keep running
when I close the window**). Opening Pikes again brings back the running copy
instead of starting a second one. **☰ → Sign out and quit Pikes** really
quits.

## Updates

Pikes updates itself, peer to peer. A release is a zip plus a manifest
signed with the *release key*. Pikes only installs releases signed by a key
listed in `RELEASE_KEYS` in `pikes/update.py`, and only versions newer than
the one it has. It doesn't matter who passes a release along:

- **buddies.** When two nodes connect and one has a newer release, the
  other fetches it. Every node that installs a release passes it on.
- **Rooms.** `pikes-room.py --updates DIR` hands out the release in `DIR`
  to everyone who joins. Point it at `dist/release` on the box that runs
  your Room.
- **web addresses.** Add `"update_urls": ["http://host:8000/dist/release/"]`
  to `config.json`. Pikes checks them every 6 hours.

When an update arrives, Pikes saves the files it replaces in
`.pikes-update/backup/`, installs the new version, and restarts itself after
about 8 seconds (or when your call ends). Turn this off with **☰ → Install
updates automatically**. The COS app is updated by installing a new `.cip`.

**Publishing a release** (only the person holding the release key):

```sh
python3 tools/release.py 1.2 --notes "what changed"
```

This bumps the version, builds `dist/release/` (zip + signed
`manifest.json`), `dist/pikes.zip` for fresh installs, and `dist/Pikes.cip`,
and puts the release in your own profile so your Pikes starts handing it out.
The key is `~/.pikes-release/release_key.json`. **Back it up somewhere
offline and never share it.** Whoever has it can push code to every Pikes
install, and if you lose it you can't publish updates (you'd have to ship a
new key by hand).

## COS Aurora and COS Neptune

`dist/Pikes.cip` is one package for both (rebuild it with `python3 tools/build_cos.py`).
Install it from **APPS → Install Package...** or by opening the file in Explorer.
It puts **Pikes.nepapp** in `home/.neptune/apps/` and the engine in
`home/.neptune/packages/Pikes/files/`.

The app runs on the CEAP frame:
- the Directory tree holds you and your buddy groups
- the Exploring Space holds Pikes Home or the conversation
- Overview and Metadata on the right show the buddy's details
- the call bar docks along the bottom where Code.Exe.Explore goes

Pikes keeps running after you close the window, so you stay online and
messages arrive as balloons. Your profile is `home/.neptune/pikes/`.

**Aurora Mobile:** copy `cos/mobile/pikes-mobile.js` into
`~/cos/codename_aurora/mobile/web/` (or Neptune's) and add this line under the `apps.js` one in
`index.html`:

```html
<script src="pikes-mobile.js"></script>
```

On the computer, open **Phone Link** in Pikes (desktop: ☰ → Phone link; COS:
Pikes Home → Phone Link). Then, in the Mobile Pikes app, tap ⚙ and enter the
computer's address and the pairing code. Any phone browser can also open the
Phone Link address directly. The phone is a remote for your computer's node,
so your keys stay on the computer. Calls ring on the phone but are answered
on the computer for now.

## Your own always-on Room (via Tailscale)

On a box that's always on (the one in your tailnet):

```sh
python3 pikes-room.py --name "Pikes Peak" --host 0.0.0.0
```

It prints addresses like `100.x.y.z:14116#ROOMID`. Anyone on your tailnet adds
that in **Rooms**. The `#ROOMID` part pins the Room's key, so nothing else can
pretend to be it. To let people *outside* your tailnet in, either forward TCP
14116 on your router, or try Tailscale Funnel's TCP forwarding (check
`tailscale funnel --help` on your version: Funnel only uses certain public
ports). Add `--password` to make it private.

A systemd unit, if you want it to start on boot (`~/.config/systemd/user/pikes-room.service`):

```ini
[Unit]
Description=Pikes Room
After=network-online.target

[Service]
ExecStart=/usr/bin/python3 %h/pikes/pikes-room.py --name "Pikes Peak"
Restart=always

[Install]
WantedBy=default.target
```

Then `systemctl --user enable --now pikes-room` (and `loginctl enable-linger $USER`
so it runs without you logged in).

## Ports

| Port | What |
|---|---|
| TCP + UDP 14115 | a node (texts on TCP, voice on UDP) |
| TCP 14116 | a Pikes Room |
| UDP 14117 | LAN beacons |
| TCP 14118 | Phone Link (only while it's turned on) |

## Layout

```
pikes.py, pikes-room.py   launchers
pikes/ids.py              identities, Pike IDs, sealed mail
pikes/wire.py             frames, pipes, the encrypted Link
pikes/node.py             the node: buddies, presence, texts, Rooms client, calls
pikes/room.py             the Pikes Room server
pikes/audio.py            mu-law codec, jitter buffer, mic/speaker backends
pikes/discovery.py        LAN beacons, Tailscale
pikes/desktop.py          the Tk desktop app
pikes/cli.py              the terminal client
pikes/gateway.py, web/    Phone Link
pikes/groups.py           group chats and mesh group calls
pikes/update.py           signed peer-to-peer updates
pikes/service.py          start at login, one copy per profile
cos/Pikes.nepapp          the COS app (CEAP)
cos/mobile/               the Aurora Mobile app
tools/build_cos.py        builds dist/Pikes.cip
tools/release.py          publishes an update (needs the release key)
PROTOCOL.md               the wire protocol, for anyone writing another client
```

## Not done yet

- Voice from the phone (browsers only allow the microphone on HTTPS pages;
  `tailscale serve` can provide that).
- File transfer.
- Phone-side group calls. The phone can text groups, but calls are answered on the computer.
- A modern codec (Opus) as an option next to µ-law.
- A tray icon. While Pikes is hidden, opening Pikes again is how you bring it back.
- Rooms don't update themselves. Restart `pikes-room.py` from a fresh copy.
- NAT hole punching. Today, two nodes that can't reach each other directly
  talk *through* a Room, still end-to-end encrypted.
