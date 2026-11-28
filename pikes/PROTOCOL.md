# Pikes wire protocol, version 1

Enough to write another Pikes client or Room in any language with libsodium.

## Identities
- An identity is an Ed25519 key pair.
- Pike ID = base32 (RFC 4648, no padding) of `blake2b(pub, digest_size=10)`,
  shown in groups of 4: `TZ5Z-TP2U-YEAQ-5RQJ`.
- Clients should accept lower case, spaces, and a `pike:` prefix.

## Frames and pipes
- On TCP, every frame is a 4-byte big-endian length followed by the payload.
  The maximum is 1 MiB.
- A *pipe* is anything that carries frames in order: a TCP connection, or a
  relayed channel through a Room (below).

## Link handshake
Each side first sends one plaintext JSON frame:

```json
{"pikes": 1, "role": "node", "pub": "<b64 ed25519>", "eph": "<b64 x25519>",
 "sig": "<b64 sign('pikes-hs-1' || eph)>", "name": "Bob", "port": 14115, "v": "1.0"}
```

`role` is `node` or `room`. The receiver checks:
- the signature
- that `pike_id(pub)` is the ID it expected (if it dialled a known ID)
- that it isn't talking to itself

Then:

```
shared = X25519(my_eph_secret, their_eph)
k_lo = blake2b(shared || "lo", 32);  k_hi = blake2b(shared || "hi", 32)
```

The side whose `eph` sorts lower (bytewise) sends with `k_lo` and receives with
`k_hi`; the other side does the opposite.

## Encrypted frames
- Every frame after the handshake is `nonce(24) || secretbox(plain, nonce, key)`
  (XSalsa20-Poly1305).
- The nonce is a big-endian counter starting at 0 in each direction. A frame
  with an unexpected nonce ends the link.
- The first byte of `plain` is the type: `0x01` JSON object, `0x02` voice.

## Node messages (JSON, field `t`)
| t | fields | meaning |
|---|---|---|
| `pres` | status (online/away/busy/offline), msg, name | presence; sent on connect and on change |
| `msg` | mid, text, ts, name | a text; answer with `ack` |
| `ack` | mid | delivered |
| `typing` | | typing indicator |
| `nudge` | | buzz |
| `call` | cid (16 hex), key (b64 32 bytes), codec `ulaw16`, udp (port) | ring |
| `call-ok` | cid, udp | answered |
| `call-no` | cid, reason | declined / busy |
| `call-end` | cid | hang up |
| `call-tcp` | cid | "I'm not getting your UDP; send voice inside the link" |
| `upd-q` | | "do you have a release?" |
| `upd` | m (manifest) | the release I can hand out |
| `upd-get` | v | send me that release |
| `upd-blob` | m, d (b64 zip) | the release |

Duplicate links between the same two nodes are resolved the same way on both
sides. Each side ranks a link by (direct over relayed, then initiated by the
smaller Pike ID), keeps the best link, and closes the rest.

## Voice
- Audio is 16 kHz mono in 20 ms frames, G.711 µ-law, 320 bytes per frame.
- Each frame is sealed as `secretbox(frame, nonce, call_key)` with
  `nonce = dir(1) || seq(8, BE) || 0(15)`, where `dir` is 0 for the caller and
  1 for the callee.
- Packet: `cid(8) || seq(4, BE) || ciphertext`.
- Over UDP, packets are prefixed with `PK` and sent to the peer's link IP at
  the port from `call`/`call-ok`.
- Inside a link (relayed calls, or after `call-tcp`), the packet is sent as
  frame type `0x02`.

## Groups
A group is `gid` (16 hex), a name, and a member list of Pike IDs, plus `gv`, a
version (milliseconds since the epoch). Every member keeps a copy. A UI
addresses a group as `G-<gid>`.

| t | fields | meaning |
|---|---|---|
| `gmsg` | gid, mid, text, ts, name (sender), gname, members, gv | a group text, sent to each member over its own link (or as sealed mail). Answer with `gack`. |
| `gack` | gid, mid | delivered |
| `ginfo` | gid, name, members, gv, hints {id: {name, pub, addrs}} | created / renamed / members changed. Leaving = sending it without yourself. |
| `gcall-roster` | gcid, ids | people already in this group call; call each one you aren't connected to |
| `gcall-state` | gid, gcid, ids, by | who is in a group's call, sent to members who aren't in it (for "Join") |

Rules:
- Accept a `ginfo` (or the group fields of a `gmsg`) only from someone who is
  already a member, and only if its `gv` is higher than the one you have.
- A group you don't know yet is created only if both you and the sender
  are in its member list.
- `hints` lets members who aren't buddies reach each other: use the
  addresses directly, and the Rooms by Pike ID.

A **group call** (`gcid`, 16 hex) is a full mesh of ordinary call legs. A leg
is a normal `call` with these extra fields: `gid, gcid, by, gname, members, gv`.
- A leg for a `gcid` you are already in is answered automatically.
- Otherwise it rings.
- When a leg connects, both ends send `gcall-roster` naming the others in the
  call, and the newcomer calls each of them.
- If two members call each other at the same moment, the leg dialled by the
  smaller Pike ID wins, and the other is refused with reason `dup`.
- Each leg has its own key. Audio from all legs is mixed for playback, and
  the microphone goes to every leg.

## Updates
The hello may carry `rel`, the version of the release that node can hand out.
A node whose own version is older sends `upd-q`. Manifest:

```json
{"pikes_update": 1, "version": "1.2", "file": "pikes-1.2.zip", "size": 123456,
 "sha256": "<hex>", "date": 1763200000, "notes": "", "sig": "<b64>"}
```

`sig` is an Ed25519 signature over the manifest without `sig`, serialized as JSON
with sorted keys and separators `,` and `:`. A node accepts a release only if:
- a release key it trusts made the signature
- the zip matches `size` and `sha256`
- the version is newer than its own
- every path is under `Pikes/` and inside the allowed set

Releases are at most 640 KB, so one fits in one frame. A Room that has a
release puts its manifest in `reg-ok` as `upd` and answers `upd-q` and
`upd-get` the same way a node does.

## Offline mail
`mail = sealedbox(recipient_x25519, sender_pub(32) || ed25519_sign(json))`.
The JSON is the same object as a `msg`. Only the recipient can open it, and
it proves the sender.

## Rooms
A client opens a link to the Room (role `room`), then sends:

| t | fields | reply |
|---|---|---|
| `reg` | name, status, msg, addrs[], key (password), listed | `reg-ok` {name, motd, users, you, channels} or `reg-no` {why}. Stored mail is delivered right after. |
| `set` | same as reg | presence update |
| `watch` | ids[] | Room pushes `pres` {id, online, pub, name, status, msg} |
| `look` | q (Pike ID) | `look-r` {q, online, pub, name, status, msg, addrs} |
| `relay` | to, ch, d (b64 frame) or end:1 | delivered as `relay` {from, ch, d / end} |
| `mail` | to, d (b64) | stored up to 14 days, 300 per person |
| `join`/`part` | ch | channel membership; backlog arrives with `backlog: 1` |
| `say` | ch, text | broadcast as `chan` {ch, from, name, text, kind, ts} |
| `chans` / `who` | | `chans-r` / `who-r` |
| `ping` | | keepalive |

A relayed channel `(peer, ch)` is a pipe: the two nodes run the link
handshake over it, so the Room sees only ciphertext.

## LAN beacon
A UDP broadcast to port 14117 every 5 s:
`{"pikes":1,"id":"...","name":"...","port":14115,"status":"online"}`.
Nodes don't send it while Invisible.
