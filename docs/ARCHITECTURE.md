# Architecture

This document records what the investigation of the original add-on found, and the
architecture chosen for the native integration. It describes the code in
`custom_components/bticino_easykit/`.

- [Summary](#summary)
- [What the original add-on does](#what-the-original-add-on-does)
- [Findings of the investigation](#findings-of-the-investigation)
- [Requirements and what they mean here](#requirements-and-what-they-mean-here)
- [Selected architecture](#selected-architecture)
- [Authentication](#authentication)
- [Device registration and certificates](#device-registration-and-certificates)
- [Call signalling: the SIP listener](#call-signalling-the-sip-listener)
- [Video, snapshots and door opening](#video-snapshots-and-door-opening)
- [Entity model](#entity-model)
- [Storage and lifecycle](#storage-and-lifecycle)
- [Deliberate differences from the add-on](#deliberate-differences-from-the-add-on)
- [Rejected alternatives](#rejected-alternatives)

## Summary

The add-on is a Node.js bridge: it talks to the BTicino cloud, then republishes
everything over MQTT and serves video over a loopback RTSP/MJPEG server. The native
integration replaces the Node.js side with an asyncio Python implementation of the
same protocol, inside Home Assistant Core. Nothing else is needed: no Supervisor,
no add-on, no MQTT broker, no extra container.

```
            add-on (before)                         native integration (after)
┌───────────────────────────────────┐    ┌──────────────────────────────────────────┐
│ HA OS ── Supervisor ── add-on     │    │ Home Assistant Core (OS / Container /     │
│   Node.js + ffmpeg container      │    │ Supervised / Core)                       │
│     bticino-door-entry (npm)      │    │   custom_components/bticino_easykit       │
│        │ MQTT discovery           │    │     protocol/  (BTicino wire protocol)   │
│        ▼                          │    │        │ native platforms                │
│   Mosquitto broker add-on         │    │        ▼                                 │
│        │ MQTT integration         │    │   entities (event, camera, button, ...)   │
│        ▼                          │    │                                          │
│   entities + auto-created MJPEG   │    │   BTicino cloud  (HTTPS, SIP over TLS,   │
│   camera                          │    │                   SRTP over UDP)         │
└───────────────────────────────────┘    └──────────────────────────────────────────┘
```

## What the original add-on does

Source: [Gapman1980/ha-bticino-easykit](https://github.com/Gapman1980/ha-bticino-easykit)
v1.1.1, kept in [`addon-reference/`](../addon-reference/). It has two Node.js programs:

| File | Role | Depends on |
| --- | --- | --- |
| `app/setup.js` | First-run login, plant discovery, SIP device registration, certificate provisioning | Supervisor Ingress, `SUPERVISOR_TOKEN`, Supervisor restart API |
| `app/index.js` | Runtime bridge: SIP listener, video, snapshots, lock control, MQTT discovery, MJPEG/HTTP servers, HA REST calls | Supervisor MQTT service API, HA Core API, Mosquitto, ffmpeg |
| `app/patch.js` | Two patches applied at build time to the `bticino-door-entry` npm package | npm |
| `Dockerfile` | Alpine image with `nodejs`, `npm`, `ffmpeg` | HA base image |

`config.yaml` declares `host_network: true`, `ingress: true`, `hassio_api: true`,
`homeassistant_api: true`, `services: mqtt:need` and a read-write map of the Home
Assistant config directory. Every one of those is a Supervisor-only feature, which is
why the add-on cannot run on Home Assistant Container.

The protocol itself comes from the MIT library
[BTicinoDoorEntry](https://github.com/s-dimaio/BTicinoDoorEntry) v2.1.0 by Simone Di
Maio (`bticino-door-entry` on npm). The add-on adds behaviour on top of it: video
preview while ringing, frame validation, the call history, the MJPEG server and the
MQTT layer.

## Findings of the investigation

### The protocol stack (from the library source, v2.1.0)

1. **Authentication** is an Azure AD B2C OAuth 2.0 authorization-code flow, policy
   `B2C_1_DoorEliot-DIY-SignUporSignIn`, public client `032e1c93-…`, scope
   `…/security/access.full offline_access openid`. No PKCE and no client secret.
   Access tokens are refreshed with the refresh-token grant.
2. **REST API** at `https://api.developer.legrand.com`, authenticated with the B2C
   access token (`Authorization`, `UserToken`) plus the mobile app's subscription key
   (`Ocp-Apim-Subscription-Key`, a constant published in the library). Endpoints used:
   `servicecatalog/api/v3.0/plants`, `…/plants/{id}`, `…/modules`,
   `vde/sip/v1.0/devices/{gateway}/sipaccounts` (list and register),
   `certificate/api/v1.0/ca/information/clientCerts` (sign a CSR).
3. **SIP over TLS** to `vdesip.bs.iotleg.com:5228` with a per-device client
   certificate (mutual TLS) and SIP digest authentication. A persistent connection is
   registered and receives the `INVITE` when someone rings, then `CANCEL` (with a
   `Reason` header) or `BYE` when the call ends.
4. **Video** is a SIP `INVITE` to `sip:diy@<gateway>.bs.iotleg.com` with an SDP offer
   carrying a custom attribute `a=DEVADDR:<camera module id>`. Media is SDES-SRTP
   (AES_CM_128_HMAC_SHA1_80 / _32) over UDP from a cloud relay. The gateway ends each
   video call after about 30 seconds, so the caller re-dials transparently.
5. **Snapshots** are IDR keyframes of that same video stream, decoded to JPEG.
6. **Door opening** is a SIP `MESSAGE` with a JSON-RPC 2.0 body (`lock.setStatus`,
   `status: "open"`) on an ephemeral TLS connection. There is no way to read the state
   of a lock, so opening is fire-and-forget.

### Python libraries

[`pybticino`](https://github.com/k-the-hidden-hero/pybticino) (MIT, maintained) is the
only maintained Python library for BTicino intercoms. It targets a different cloud:
the Netatmo-based API (`app.netatmo.net`) used by Classe 100X/300X with the *Home +
Security* app, with WebSocket events and WebRTC. The EASY KIT uses the *Door Entry
EASYKIT* app on the Eliot cloud (B2C + SIP), which `pybticino` does not implement; the
upstream add-on lists those systems as not supported and vice versa. No Python
implementation of the EASY KIT protocol was found, so the protocol is ported here.

### Things the original code does that the integration does differently

| Finding | Where | Consequence |
| --- | --- | --- |
| TLS verification disabled everywhere (`rejectUnauthorized: false`, `secure: false`) | library `BticinoSipListener`, `BticinoSipClient`, `BticinoVideoStreamer`, `BticinoProxy` | Any attacker able to intercept the connection could impersonate the SIP server. |
| SIP server certificate is issued by a **private Legrand CA** ("Legrand Non-Public - PROD"), not a public CA | observed on `vdesip.bs.iotleg.com:5228`, 2026-12-10 | System trust stores cannot verify it, which is why the library turned verification off. The integration pins the Legrand root instead (see below). |
| Only `com.legrandgroup.diy://oauth2redirect` is a registered redirect URI; `http://localhost` and `https://my.home-assistant.io/…` are rejected by B2C (`AADB2C90006`) | observed on the authorize endpoint, 2026-12-10 | Home Assistant's built-in OAuth redirect cannot be used as-is. |
| Login proxy accepts any request under the tenant path, binds `0.0.0.0`, runs for as long as the setup page is up | library `BticinoProxy`, add-on `setup.js` | Open relay to the login backend for the whole LAN; login page served over plain HTTP. |
| SIP listener parses each TCP chunk as one message | library `BticinoSipListener._handleData` | Fragmented messages are mis-parsed; the add-on works around it by tapping the raw socket. |
| Ring photos saved under `/config/www/`, served unauthenticated from `/local/` | add-on `index.js` | Photos of visitors readable by anyone who can reach the HA frontend. |
| Access tokens and passwords written with `console.log`/`JSON.stringify` in debug paths | library (`setInitialTokens`, `sendAuthenticatedMessage` HA1, proxy debug) | Secrets in logs. |
| Camera entity created through the Supervisor Core API with `verify_ssl: false` | add-on `creaTelecamera` | Supervisor-only. |
| The library applies two build-time patches to the npm package | add-on `app/patch.js` | Both are incorporated in the Python port (real H.264 profile in SDP; reuse of an existing SIP account on second login). |

## Requirements and what they mean here

| Requirement | How it is met |
| --- | --- |
| No HA OS / Supervisor | No Supervisor API, no Ingress, no `SUPERVISOR_TOKEN`. |
| No add-on, no extra container | Everything runs inside Home Assistant Core. |
| No MQTT | Entities are native platforms. |
| No Node.js | The protocol is implemented in Python. |
| No firmware changes | Unchanged cloud protocol. |
| One component to install | One custom component, one optional Python wheel already shipped by Home Assistant for its `stream` integration (see below). |

The only non-stdlib runtime dependency is PyAV (`av`), used to decode H.264 frames to
JPEG. It is not listed in `requirements`: Home Assistant already pins it for its own
`stream` integration, and a second pin would fight that one on upgrade. The manifest
lists `stream` in `after_dependencies`, which makes Home Assistant install its
requirements without setting the integration up. If `av` cannot be imported, the
integration still loads and ring events, history and door opening keep working; video
and snapshots report unavailable and a repair explains it.

## Selected architecture

```
custom_components/bticino_easykit/
├── manifest.json
├── __init__.py            config entry set-up, tear-down, removal
├── config_flow.py         login, plant selection, registration, reauthentication, options
├── login.py               the temporary login page of the guided login
├── coordinator.py         runtime hub: listener, video, snapshots, history, maintenance
├── const.py  entity.py  diagnostics.py
├── camera.py  event.py  binary_sensor.py  sensor.py
├── button.py  select.py  switch.py
├── translations/en.json es.json it.json
├── brand/icon.png logo.png
└── protocol/              BTicino wire protocol, no Home Assistant imports
    ├── auth.py            OAuth 2.0 token exchange and refresh
    ├── api.py             REST client (plants, modules, SIP accounts, certificates)
    ├── certificates.py    EC P-256 key, CSR, certificate provisioning
    ├── tls.py             the pinned Legrand root and the TLS context
    ├── sip.py             SIP message parsing, framing, digest authentication
    ├── connection.py      one SIP over TLS connection
    ├── listener.py        persistent registered connection: ring and call events
    ├── controls.py        door opening (SIP MESSAGE + JSON-RPC)
    ├── srtp.py            RFC 3711 SRTP decryption and authentication
    ├── h264.py            RFC 6184 RTP depacketizer
    ├── net.py             local address of this machine
    └── video.py           video call, early media, frame decode
```

`protocol/` is asyncio-only and independent of Home Assistant, so it can be unit
tested on its own and compared against the original library. The Home Assistant
layer (`__init__.py`, `coordinator.py`, the platforms) owns configuration, entities,
storage and repairs. The only listening port of the whole integration is the one
`login.py` opens for at most ten minutes, and only when the user starts a guided
login.

Home Assistant's own `aiohttp` session is used for all HTTPS calls (`async_get_clientsession`), with
certificate verification on.

## Authentication

### Why the flow cannot be the standard Home Assistant OAuth flow

The BTicino app is a public native client. Its registered redirect URI is the custom
scheme `com.legrandgroup.diy://oauth2redirect`, which only the app can receive. Home
Assistant's OAuth machinery needs an `https://` redirect that it can catch, and the B2C
application has none registered. There is no supported way around that, so the
integration offers two ways to complete the official BTicino login:

1. **Manual (default, works on every installation type).** Home Assistant shows a link
   to the official login page on `eliotclouduamprd.b2clogin.com`. The user logs in
   there; the browser then fails to open the custom scheme and shows the address it
   tried. The user pastes that address into the dialog. The integration extracts the
   authorization code from it, checks the `state` value it issued, and exchanges the
   code for tokens. The password is typed only on Microsoft's HTTPS page.
2. **Guided (optional).** For a time window of at most ten minutes, the integration
   serves the same login pages on a temporary local port, the way the add-on and the
   library do, and catches the redirect itself. After the login it redirects the
   browser back to Home Assistant and closes the listener. The port must be reachable
   from the device the user logs in on, on the local network.

The guided mode is not the default because it serves a login page over plain HTTP on
the local network: the BTicino password crosses that network unencrypted. The dialog
says so. When it is used, it is locked down compared with the original:

- it only runs while a login is in progress, and closes when the flow ends (also
  when the dialog is closed, or after ten minutes);
- the first request must carry the random `state` of the flow; later requests must
  carry a session cookie issued after that check, so unrelated clients get a 404;
- the upstream is fixed (`eliotclouduamprd.b2clogin.com`), its certificate is verified,
  and only the tenant path prefix is proxied;
- the browser asks the site only for compressions the proxy can undo itself, the
  session cookie of the page is not sent to BTicino, and the security rules of the
  HTTPS site (`Strict-Transport-Security`) are not passed to the browser.

How the login page works was checked against the real site on 2026-12-11 (the
public authorize page, without logging in): B2C answers the authorize request with
an HTML page whose JavaScript calls the login API through a **relative** path
(`/EliotClouduamprd.onmicrosoft.com/B2C_1_…/api/…`), which is why these calls go
through the proxy. After a successful login the page navigates to
`…/api/CombinedSigninAndSignup/confirmed?…`, and the library intercepts the 302 to
`com.legrandgroup.diy://oauth2redirect` that the site returns there. The integration
catches that same redirect. The last step was not reproduced with a real account
(see the test report): no BTicino account was available.

### Tokens

Tokens are stored in the config entry `data` (the place Home Assistant reserves for
credentials), never in logs or diagnostics. A refresh is scheduled for 60 seconds
before expiry, as in the library. If the refresh token is rejected, the integration
raises `ConfigEntryAuthFailed`, which starts a reauthentication flow and creates a
repair. The user's BTicino password is never seen by the integration.

Only `com.legrandgroup.diy://oauth2redirect` can be registered, so the integration
cannot revoke its refresh token server-side. On removal it deletes everything it
stored; the refresh token then simply expires unused.

## Device registration and certificates

After login the integration lists the plants and keeps those with a `gateway` module
and an `audioVideoTerminal` module. If there is more than one, the user chooses.

Registration follows the library step by step:

1. A numeric SIP client id (21 to 23 digits) is generated once per config entry and
   stored. If an account with that id (or the name "Home Assistant") already exists on
   the gateway it is reused, otherwise a new SIP account is registered.
2. A new EC P-256 key pair and a certificate signing request are generated, with the
   same subject and `sip:` URI SAN as the app, and sent to the certificate endpoint.
   The returned certificate is the client certificate for SIP over TLS.

The CSR is built by hand (DER) rather than with a general-purpose X.509 builder, so
that it is encoded exactly like the library's: every attribute is a `PrintableString`
in its own RDN, including the e-mail address. A test compares the two encodings.

Certificates last about a year. The integration schedules a renewal 30 days before
expiry (weekly check, like the library), stores the new certificate and restarts the
listener with it.

### Trust of the SIP server

The SIP server presents a certificate signed by Legrand's private root
`CN = Legrand Non-Public - PROD`. The integration embeds that root certificate and
verifies the server against it with Python's `ssl` module: chain, validity and host
name (`*.bs.iotleg.com`). TLS verification stays on. If Legrand ever rotates that root
the connection fails closed with a clear error, and a new release with the new root is
needed.

## Call signalling: the SIP listener

`protocol/listener.py` keeps one TLS connection registered:

- `REGISTER`, answered by `407`, resent with digest `Proxy-Authorization`, `200 OK`;
- re-registered every two minutes, with an idle timeout of ten minutes;
- reconnects with a delay when the connection drops.

Incoming requests:

| Request | Response | Event |
| --- | --- | --- |
| `INVITE` | `180 Ringing`, then `183 Session Progress` when the video preview is enabled | ring |
| `CANCEL` | `200 OK` and `487 Request Terminated` | answered elsewhere if `Reason` says so (`cause=200`, "…elsewhere"), otherwise missed call |
| `BYE` | `200 OK` | call ended |
| `OPTIONS` | `200 OK` | none |

Messages are reassembled by `Content-Length`, so a message split over several TCP
segments is handled correctly. The listener reports events through a small callback
interface; the coordinator maps them onto entities.

## Video, snapshots and door opening

### Video session

`protocol/video.py` opens a video call the way the library's `BticinoVideoStreamer`
does: `INVITE` with the SDP offer, digest authentication, `ACK`, UDP hole punching and
RTCP PLI, SRTP decryption, depacketizing, and re-dial when the gateway ends the call
after about 30 seconds. When the last viewer goes away the call is hung up after one
second, so the entrance panel is not kept busy.

Instead of an RTSP loopback server plus ffmpeg, frames are decoded in-process and the
live camera serves them as an MJPEG stream through Home Assistant's camera API. MJPEG is
what the add-on exposes to dashboards as well, and needs no browser plugins. Only the
live camera does this: the two photo cameras are plain still cameras, so a dashboard
that asks to "stream" them gets the still repeated by Home Assistant and the entrance
panel is never called.

### Snapshots

A snapshot is the first valid IDR frame of a short video call, decoded to JPEG in a
worker thread. Frames are rejected the same way as add-on 1.1.1: a frame that is mostly
green or uniform is a corrupted frame and is never stored.

### Preview while ringing

With the preview switch on, the listener answers the incoming `INVITE` with `183
Session Progress` and an SDP answer, which makes the relay send video while the panel
is still ringing. The snapshot on ring is then taken from that stream, as in the
add-on. This is marked experimental, as upstream does.

### Door opening

`protocol/controls.py` sends the library's `lock.setStatus` JSON-RPC over a SIP
`MESSAGE`, with digest authentication, on a short-lived TLS connection. One operation
runs at a time. Because the protocol cannot confirm the state of a lock, each lock is
a `button`, disabled until the user enables it on purpose.

Home Assistant has no "ask before running" setting on an entity: a confirmation dialog
is a dashboard option (`tap_action: confirmation: true`), which the examples use. What
the integration itself enforces, for every caller (dashboard, automation, script):

- only the locks found at set-up can be opened: the hub refuses any other id;
- the same open command is not sent twice within three seconds, so a double tap or a
  repeated automation does not reach the bus twice;
- every command that the gateway accepted is reported as the event
  `bticino_easykit_lock_opened`, so automations can record who opened what.

## Entity model

One device per plant. All entities belong to it and have device-based names.

| Platform | Entities | Notes |
| --- | --- | --- |
| `event` | Call | `ring`, `missed_call`, `answered_elsewhere` |
| `binary_sensor` | Ringing, Call in progress, Connected to BTicino | last one has device class `connectivity`, diagnostic |
| `sensor` | Last call, Last snapshot, Call history, Token expires, Certificate expires | timestamps; the last two are diagnostic and disabled by default |
| `camera` | Snapshot, Live video, Call history photo | live video is MJPEG; the photo cameras never start a call |
| `button` | Take snapshot, Clear call history, Open `<lock>` (one per lock) | lock buttons are disabled by default; the guards on opening are listed under "Door opening" |
| `select` | Call history entry | chooses the photo shown by the history camera |
| `switch` | Video preview while ringing | config category, experimental |

## Storage and lifecycle

| Data | Where | Removed on uninstall |
| --- | --- | --- |
| Tokens, SIP account, client certificate and key, plant and module ids | config entry `data` | yes, with the entry |
| Call history with photos (last 10 calls, photos as base64 JPEG) | `Store` file readable by the Home Assistant user only, included in backups; written half a second after a change and when the entry is unloaded | yes |
| Runtime state (listener, video call, timers) | memory | yes |

Photos are only served through authenticated camera endpoints, never from `www/`.

## Deliberate differences from the add-on

| Topic | Add-on | Integration | Why |
| --- | --- | --- | --- |
| TLS | verification disabled | Legrand root pinned, verification on | security |
| SRTP | tag stripped, not checked | tag verified (HMAC-SHA1-80/32), unless the first 12 packets of a call all fail: then the call is taken as unsigned | rejects forged packets on a signed call |
| Photos | `/config/www/…` under `/local/` | private storage, authenticated endpoints | privacy |
| Locks | MQTT `button` | `button`, disabled by default; only its own locks, never the same command twice in a row | safety |
| Login | local proxy over HTTP, always | manual HTTPS flow by default; hardened proxy optional | security |
| Secrets in logs | possible in debug paths | never logged; ids partially redacted | security |
| History commands | MQTT topics | buttons and a select entity | no MQTT |
| Video | RTSP loopback + ffmpeg + MJPEG server | in-process MJPEG | no ffmpeg, no Node.js |
| SIP framing | per TCP chunk, plus a raw socket tap | `Content-Length` framing | correctness |
| `strings.json` | n/a | not used; `translations/en.json` is the source | current Home Assistant rule for custom integrations |

## Rejected alternatives

| Alternative | Why not |
| --- | --- |
| Reuse `pybticino` | Implements the Netatmo-based cloud, not the EASY KIT one. |
| Run the add-on's Node.js code in a sidecar | Needs Node.js and another container. |
| Keep MQTT and document Mosquitto | Needs a broker; the brief rules it out. |
| Serve the login proxy through Home Assistant's own HTTP server | Third-party login scripts would run on the Home Assistant origin, with access to the user's Home Assistant session. |
| Use the standard Home Assistant OAuth redirect | No `https://` redirect URI is registered for the BTicino app. |
| RTSP loopback server feeding Home Assistant's `stream` integration | About 500 lines more protocol for the same picture, with higher latency than MJPEG. |
| Turn TLS verification off, like the library | Not acceptable; the private root can be pinned instead. |
