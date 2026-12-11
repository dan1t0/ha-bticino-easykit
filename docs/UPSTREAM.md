# What comes from where

This repository is a fork of
[Gapman1980/ha-bticino-easykit](https://github.com/Gapman1980/ha-bticino-easykit)
(the add-on) that became a native Home Assistant integration. Two earlier
works are the reason it exists, and both are MIT:

1. **The add-on** `ha-bticino-easykit` v1.1.1, by Gapman1980 — the behaviour
   users care about: what a ring is, the photo, the history, the video preview.
   Its sources are kept, unchanged, in
   [`addon-reference/`](../addon-reference/), and nothing of what this
   repository installs is there.
2. **The library** [BTicinoDoorEntry](https://github.com/s-dimaio/BTicinoDoorEntry)
   v2.1.0 (`bticino-door-entry` on npm), by Simone Di Maio — the BTicino
   protocol, reverse-engineered: the login, the REST API, SIP, SRTP, the video
   and the opening command. The `protocol/` package of this integration is a
   Python port of it.

Everything else — the Home Assistant layer, the login proxy, the tests — was
written for this integration.

## What was ported from the library

| Library (JavaScript) | Integration (Python) | What it is |
| --- | --- | --- |
| `lib/auth/BticinoAuthentication.js` | `protocol/auth.py` | The B2C login: the authorize address, the code exchange, the refresh. |
| `lib/api/BticinoApiClient.js` | `protocol/api.py` | The REST API: plants, modules, SIP accounts, certificates. |
| `lib/auth/BticinoRegisterDevice.js` | `config_flow.py` | The registration: a SIP account named "Home Assistant" and a certificate for it. |
| `lib/auth/BticinoProxy.js` | `login.py` | The local login page (hardened here: see the [architecture](ARCHITECTURE.md#authentication)). |
| `lib/sip/BticinoSipListener.js` | `protocol/listener.py`, `protocol/sip.py`, `protocol/connection.py` | SIP over TLS: framing, digest, the registered connection, rings. |
| `lib/sip/BticinoSipClient.js`, `BticinoControls.js` | `protocol/controls.py` | The `lock.setStatus` command that opens a lock. |
| `lib/video/BticinoVideoStreamer.js` | `protocol/video.py`, `protocol/srtp.py`, `protocol/h264.py` | The video call, SRTP, the depacketizer, the frames. |
| `lib/srtp/*`, `lib/h264/*` | `protocol/srtp.py`, `protocol/h264.py` | The pieces the streamer uses. |

The two build-time patches of the add-on (`app/patch.js`) are part of the port
instead of patches: the real H.264 profile in the SDP offer, and the reuse of an
existing SIP account when the integration is set up a second time.

Differences with the library are listed in the
[architecture](ARCHITECTURE.md#findings-of-the-investigation): the largest is
that the library turned TLS verification off, and this port pins the Legrand
root instead.

## What was ported from the add-on

| Add-on (`app/index.js`) | Integration | What it is |
| --- | --- | --- |
| `squillo` / `chiamata_persa` / `risposta_altrove` → MQTT | `coordinator.py` → `event`, `binary_sensor` | Ring, missed call, answered on the indoor monitor (with the same 25-second rule for the difference). |
| Ring photo, `storicoFoto`, `scattaFoto` | `coordinator.py` | The photo of a ring, kept with the call; the green/uniform frames are thrown away like in 1.1.1. |
| `anteprima*` | `coordinator.py` + `switch` | The video preview while ringing, the switch that turns it off. |
| `storico` (delete one or all, unseen badge) | `button`, `select`, `sensor` | The history and its buttons. |
| `apri`, `aperto` | `button` + `bticino_easykit_lock_opened` | Opening a lock, and the report of it. |
| `occupato` | `binary_sensor` | "Call in progress" while somebody talks on the monitor. |
| The MJPEG server, MQTT discovery, the RTSP loopback, ffmpeg | — | Not ported: entities are native and the video is decoded in process. |

The exact place-by-place mapping is in the docstrings of the files that
inherited the behaviour.

## How to consult the reference

`addon-reference/` is the add-on exactly as it was upstream, with a banner that
says so. It is not maintained and it is not what gets installed: the Marketplace
installs `custom_components/bticino_easykit/`. Nothing in `addon-reference/`
runs, and no test imports it.

To compare a behaviour with the original: the add-on is in `addon-reference/`,
the library in the
[GitHub repository](https://github.com/s-dimaio/BTicinoDoorEntry) (v2.1.0).

## Licence

MIT, with the three copyright notices in [`LICENSE`](../LICENSE): this
integration, the add-on it forked from, and the library that was ported.
