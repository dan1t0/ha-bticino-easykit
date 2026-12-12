<p align="center">
  <img src="custom_components/bticino_easykit/brand/logo@2x.png" alt="BTicino EASYKIT for Home Assistant" width="640">
</p>

# BTicino EASYKIT for Home Assistant

A native integration for the **BTicino EASY KIT Connected** door entry system, the one
that works with the *Door Entry EASYKIT* app. It detects rings, shows who is at the
door, keeps the last calls with their photo, and opens the gate or the door.

It replaces the [Home Assistant OS add-on](https://github.com/Gapman1980/ha-bticino-easykit)
with one custom integration that runs inside Home Assistant: no Supervisor, no add-on,
no MQTT broker, no Node.js, no ffmpeg. It works on every installation type.

> [!IMPORTANT]
> **Experimental, with initial real-device verification.** The maintainer has
> confirmed login, snapshots, live video, opening, call history, automatic token
> renewal over eight hours, and reconnection after restarting Home Assistant
> Container. This is one installation, not a compatibility guarantee for every kit.
> Other paths are covered by simulated tests; see the [test report](docs/TEST_REPORT.md).
> Keep the official app or a key available.

## What this fork changes

Based on [Gapman1980's add-on](https://github.com/Gapman1980/ha-bticino-easykit)
and [Simone Di Maio's BTicinoDoorEntry library](https://github.com/s-dimaio/BTicinoDoorEntry),
this fork ports the protocol to Python and replaces the Supervisor/MQTT bridge
with native Home Assistant entities. It adds verified SIP TLS, private photo
storage, automatic credential renewal and guarded opening buttons. It supports
more Home Assistant installation types, **not additional door-entry product families**;
the BTicino cloud is still required. See the [comparison](docs/FEATURE_PARITY.md)
and [source mapping and credits](docs/UPSTREAM.md).

### New in v0.1.1

Live viewing now survives ring-preview cleanup, temporary login-service outages
are retried without forcing another login, and reloading cancels pending
credential maintenance safely. The hourly maintenance backstop is restored,
and waiting for a photo no longer holds the video-control lock.

This release also adds an optional [CLI login helper](tools/README.md), documents
Home Assistant's built-in debug logging controls, and distinguishes owner-reported
hardware checks from simulations. Validation: **297 integration tests and 17
offline CLI tests**, plus an independent Anthropic review. See the
[changelog](docs/CHANGELOG.md). Existing installations should retain their login
and entities; this update is still an experimental pre-release.

## What you get

| | |
| --- | --- |
| Ring | The `Ringing` sensor and a `ring` event, the moment the button is pressed. |
| Who is there | The live video of the entrance panel, a photo button, and a photo taken at every ring. |
| Calls | Events and a history of the last 10 calls: missed, or answered on the indoor monitor, with the photo of each. |
| Opening | One button per lock (gate, door), found automatically. Disabled until you enable it. |
| Video while it rings | Like the app: the video of the entrance panel while it is still ringing. Experimental. |
| Login | Done once from the Home Assistant dialog, on the official BTicino page. Renewed by itself. |
| Languages | English, Spanish, Italian. |

There is no two-way audio, and the protocol cannot tell whether a lock is open: see
[not supported](#not-supported).

## Requirements

- A **BTicino EASY KIT Connected** door entry system, already working with the *Door
  Entry EASYKIT* app, and the account of that app.
- **Home Assistant 2026.12.0 or later.**
- Internet access from Home Assistant: the door entry system is reached through the
  BTicino cloud (HTTPS, SIP over TLS on port 5228, video over UDP).

It does not work with systems that use the *Home + Security* app (Classe 100X, 300X).

<!-- ha-marketplace:exclude-start -->

## Installation

[![Open your Home Assistant instance and open a repository in the Marketplace.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=dan1t0&repository=ha-bticino-easykit&category=integration)

### Home Assistant 2026.11 or later: the Marketplace

1. Press the button above. It opens this repository in the Marketplace of your Home
   Assistant, and offers to add it as a custom repository (choose *Integration* if it
   asks).
2. Select the repository, review the version in the dialog, and install.
3. Continue under [Set up](#set-up).

Until the repository is part of the default catalog, it only appears in the search
once it has been added this way.

### Home Assistant before 2026.11: HACS

The same button opens the repository in HACS. Select *Integration* when HACS asks for
the category, install, and continue under [Set up](#set-up).

### By hand

1. Copy the folder `custom_components/bticino_easykit` of this repository into
   `custom_components/` in the configuration folder of Home Assistant, with whatever
   gives you access to it (a file editor, Samba, `docker cp`, `scp`).
2. Restart Home Assistant.

<!-- ha-marketplace:exclude-end -->

## Set up

[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=bticino_easykit)

1. Press the button above, or go to **Settings > Devices & services > Add
   integration** and search for *BTicino EASYKIT*.
2. Choose how to reach the login page of BTicino. Either way you log in on the
   official page, with the account of the *Door Entry EASYKIT* app (*Sign in*, not
   *Sign up*). Home Assistant never sees your password.
   - **Log in on the BTicino page (recommended).** Open the link in a new tab and log
     in. The browser then cannot open the Door Entry app and shows an error page: copy
      the whole address from the address bar and paste it in the dialog.
      Some mobile browsers do not expose that final address. The optional
      [CLI login helper](tools/README.md) can generate it using the same dialog's
      link; never share its output, which contains a one-use login code.
   - **Guided login.** Home Assistant serves the login page on your home network for
     ten minutes and catches the result by itself. That page is not encrypted: your
     BTicino password crosses your home network as plain text. Use it only on a network
     you trust.
3. If the account has more than one door entry system, choose one.
4. Home Assistant registers itself on it, which takes a few seconds.

A device named after your door entry system appears under *Devices & services*. Its
entities are named after it too: for a door entry system called "Casa", the live video
is `camera.casa_live_video`.

The set-up registers two things on your BTicino system, exactly as the app does: a
device named "Home Assistant" and a client certificate for it. The integration has no
way to remove them. If you set it up again, it reuses them.

## Entities

For a door entry system called "Casa":

| Platform | Entity | What it does |
| --- | --- | --- |
| `event` | Casa Call | `ring`, `missed_call`, `answered_elsewhere`. |
| `binary_sensor` | Casa Ringing | On while the panel rings. |
| `binary_sensor` | Casa Call in progress | On while somebody talks on the indoor monitor. |
| `binary_sensor` | Casa Connected to BTicino | Off when the connection to the BTicino service is lost. |
| `camera` | Casa Live video | The video of the entrance panel, while a dashboard shows it. |
| `camera` | Casa Snapshot | The last photo taken. |
| `camera` | Casa Call history photo | The photo of the call chosen in the list. |
| `sensor` | Casa Last call | When the panel rang the last time. |
| `sensor` | Casa Last snapshot | When the last photo was taken. |
| `sensor` | Casa Call history | How many calls are kept, the calls not looked at yet, and the list of the last 10 calls. |
| `button` | Casa Take snapshot | Takes a photo now. |
| `button` | Casa Mark all calls as seen | Clears the count of calls not looked at. |
| `button` | Casa Clear call history | Deletes the history and its photos. |
| `select` | Casa Call history entry | Picks the call whose photo the history camera shows. |
| `switch` | Casa Video preview while ringing | Asks for the video while the panel rings. On by default, experimental. |
| `button` | Casa Open *Gate*, Casa Open *Door* | One per lock found on the system. **Disabled until you enable them.** |
| `sensor` | Casa Login expires, Casa Certificate expires | When the login and the certificate end. Diagnostic, disabled. |

Fetching a photo never calls the entrance panel. The live video starts a call with the
first viewer and ends one second after the last one.

## Events

| Event | Data | Fired |
| --- | --- | --- |
| `bticino_easykit_call` | `event_type` (`ring`, `missed_call`, `answered_elsewhere`), `time` | At every ring and at the end of every call. |
| `bticino_easykit_lock_opened` | `lock_id`, `lock_name`, `entity_id` | Each time the BTicino gateway accepts an open command. |

## Settings

**Settings > Devices & services > BTicino EASYKIT**, then the settings of the
integration.

| Setting | What it does |
| --- | --- |
| Camera channel | 1 is the main camera of the entrance panel. Change it only if your system has a second camera. |
| Photo when somebody rings | Takes a photo after each ring and keeps it in the history. On by default. |
| Video preview while ringing | Asks for the video while the panel rings. Experimental, as in the add-on. |
| Extra CA certificate | Leave it empty. It is only needed if BTicino changes the certificate authority of its SIP service. |

## Opening the gate or the door

The lock buttons are disabled after the set-up, so that opening a door is never a
side effect of installing an integration. Enable the ones you want on the
page of the integration, where the list of its entities shows the disabled ones.

Home Assistant has no "ask before running" on an entity. A confirmation dialog is a
dashboard option, and the [examples](examples/README.md) use it. What the integration
itself enforces, for every caller:

- only the locks found at set-up can be opened;
- the same open command is never sent twice within three seconds;
- every accepted command fires the event `bticino_easykit_lock_opened`.

A button in a phone notification, a script or an automation opens without asking.

## Examples

A dashboard view with the video and the history, a notification with the photo of who
rang and a button to open, the outside light at night, a popup on a wall tablet, a
record of the openings, an alert when the connection is lost: see
[examples](examples/README.md).

## Security

- The connection to BTicino is verified: the certificate of the SIP server is checked
  against the Legrand root that signed it. TLS verification is never turned off.
- In the browser login, your password is typed on the official page (or its
  guided local proxy). The optional CLI helper reads it locally. Tokens and the SIP
  credentials live in the config entry, which is where Home Assistant keeps them.
- Photos are served only to signed-in users, never from the public `www` folder.
- Logs and diagnostics carry no token, password or key.
- The optional guided login page runs for ten minutes at most, only for the browser
  that started it.

Details and the review of the original code: [SECURITY.md](SECURITY.md).

### Debug logging on/off

Open **Settings > Devices & services > BTicino EASYKIT > three-dot menu >
Enable debug logging**, reproduce the problem, then **Disable debug logging**
and download the log when offered. This uses Home Assistant's existing controls;
the integration does not create a separate, unbounded log archive. Debug logging
is for a short diagnostic session, not permanent recording.

If Home Assistant runs with log files disabled (`HA_DISABLE_LOG_FILE`), the
download may be unavailable; consult the container logs instead. Review any log
before sharing it, and never attach `.env`, a login callback URL or `.storage`.

## Not supported

- Talking to who is at the door: there is no two-way audio.
- Knowing whether a lock is open: the protocol only accepts the command to open.
- Systems that use the *Home + Security* app (Classe 100X, Classe 300X).
- Removing the "Home Assistant" device from the BTicino system.

## Credits

- [ha-bticino-easykit](https://github.com/Gapman1980/ha-bticino-easykit) by
  **Gapman1980**: the add-on this integration replaces, and the reference for what it
  does. MIT. Its sources are kept in [`addon-reference/`](addon-reference/).
- [BTicinoDoorEntry](https://github.com/s-dimaio/BTicinoDoorEntry) by **Simone Di
  Maio**: the library the add-on uses, whose protocol is ported here. MIT.

See [docs/UPSTREAM.md](docs/UPSTREAM.md) for what comes from where, and
[LICENSE](LICENSE).

This is not an official integration. BTicino and Legrand are trademarks of their
owners, who are not affiliated with this project.

## Documentation

- [Installation and troubleshooting](docs/INSTALLATION.md)
- [Architecture: what was found and what was chosen](docs/ARCHITECTURE.md)
- [Security](SECURITY.md)
- [What is tested, and what is not](docs/TEST_REPORT.md)
- [Compared with the add-on](docs/FEATURE_PARITY.md)
- [Release checklist](docs/RELEASE.md) (for the maintainer)
- [The independent review before the release](docs/JUDGE_REVIEW.md)
- [Changes and release notes](docs/CHANGELOG.md)
