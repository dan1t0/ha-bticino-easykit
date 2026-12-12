# Installation and troubleshooting

How to install the integration, set it up, and what to do when something does
not work. The short version is in the
[README](../README.md); this page goes into the details.

## Requirements

| What | Why |
| --- | --- |
| A **BTicino EASY KIT Connected** door entry system, working with the *Door Entry EASYKIT* app | The integration talks to the cloud of that app. |
| The account of that app | It logs in with it, and it needs the account that owns the door entry system. |
| Home Assistant 2026.12.0 or later | The version the integration is tested against. Older ones are not offered the install. |
| Internet access from Home Assistant | HTTPS to the BTicino API, SIP over TLS to port 5228, and UDP for the video. |

Not supported: systems that use the *Home + Security* app (Classe 100X, 300X).
If your app asks for a different account than *Door Entry EASYKIT*, this is not
the integration for your system.

## Install

### From the Marketplace (Home Assistant 2026.11 or later)

The button in the [README](../README.md#installation) opens this repository in
your Home Assistant and offers to add it as a custom repository. Choose
*Integration* if it asks for a category, then select the repository and install.

### From HACS (older Home Assistant)

The same button works in HACS: choose *Integration* as the category, then
install.

### By hand

Copy `custom_components/bticino_easykit` of this repository into
`custom_components/` in the configuration folder of Home Assistant, and restart.
On Home Assistant Container the configuration folder is the one mounted at
`/config`.

## Set up

1. **Settings > Devices & services > Add integration > BTicino EASYKIT.**
2. Choose how to reach the BTicino login page:

   **Log in on the BTicino page (recommended).** You get a link to the official
   login page. Open it in a new tab, log in with the account of the app (*Sign
   in*, not *Sign up*). When the login is done, the browser cannot open the
   Door Entry app and shows an error page: that is expected. Copy the whole
   address from the address bar — it starts with `com.legrandgroup.diy://` —
   and paste it in the dialog.

   If the browser does not expose the final app-scheme URL (notably on mobile),
   use the optional [CLI helper](../tools/README.md) with the link from the
   **same still-open HA dialog**. Do not use `--diagnose` for a code you intend
   to paste: diagnosis consumes it. Neither the authorize link nor its decoded
   `redirect_uri` value is the final callback containing `code=`.

   **Guided login.** Home Assistant serves the same login page on your network
   for ten minutes, and catches the result by itself. Open the link from a
   device on your home network, log in, and the dialog continues on its own.
   Two things to know:

   - The page is not encrypted. Your BTicino password crosses your home
     network as plain text. Use it only on a network you trust.
   - The port (8099 by default) must be reachable from the device you log in
     on. On Home Assistant OS, Supervised and Core it is. On Home Assistant
     Container the link shows the address the container sees: it works when
     your devices can reach it (over a VPN, or with host networking), otherwise
     use the manual login.

3. If the account has more than one door entry system, choose the one to use.
4. Home Assistant registers itself. A device named after your door entry system
   appears, with its entities.

### What the set-up does on the BTicino side

The same as the app, and nothing more:

- a device named **Home Assistant** on the gateway of your door entry system,
  with its own SIP address and password;
- a client certificate for that device, signed by BTicino.

If you set the integration up again, it reuses both. There is no way to remove
them from this integration; the app shows the device among its own.

## The settings

**Settings > Devices & services > BTicino EASYKIT**, then the settings of the
integration.

| Setting | Default | What it changes |
| --- | --- | --- |
| Camera channel | 1 | Which camera of the entrance panel the video and the photos use. Only change it if your system has a second camera. |
| Photo when somebody rings | on | A photo is taken at every ring and kept with the call. |
| Video preview while ringing | on | The video is asked for while the panel is still ringing, like the app. Experimental. |
| Extra CA certificate | empty | Only if BTicino changes the certificate authority of its SIP service. Paste the new root certificate there. |

Changes apply from the next ring.

## Troubleshooting

First, look at **Settings > System > Logs** for the lines of `bticino_easykit`.
Second, the *Download diagnostics* of the integration entry shows what it sees
(and nothing it should not: see [SECURITY.md](../SECURITY.md)).

### Set-up

| What it says | What it means | What to do |
| --- | --- | --- |
| `invalid_redirect_url` | What was pasted is not the address after the login. | Copy the whole address from the address bar, starting with `com.legrandgroup.diy://`. |
| `state_mismatch` | The address belongs to another login attempt. | Start again, and use the link of *this* dialog. |
| `login_rejected` | BTicino refused the login, or you used *Sign up* instead of *Sign in*. | Log in with the account of the *Door Entry EASYKIT* app. |
| `invalid_auth` | BTicino rejected the token exchange (for example, an expired or used code). | Use a fresh code from the same flow. If it repeats, inspect the safe `BTicino token exchange failed` log identifier; do not keep guessing or share the callback URL. |
| `port_in_use` | Another program uses the port of the guided page. | Enter another port in the dialog. |
| `cannot_connect` | Home Assistant cannot reach BTicino. | Check the Internet connection of Home Assistant. |
| `no_plants` | The account has no door entry system. | Pair the system with the *Door Entry EASYKIT* app first. |
| `plant_not_accessible` (reauthentication) | The login used does not own this door entry system. | Log in with the account that set it up. |
| `registration_failed` | BTicino did not let the registration finish. | Read the error in the dialog: it usually names the service being unreachable. Wait and try again. |
| The entry stays in *retry*, with `CERTIFICATE_VERIFY_FAILED` | The SIP server presented a certificate the integration does not trust. | Real if BTicino changed its root: get the new root certificate from BTicino and paste it in *Extra CA certificate*. |

### Runtime

| What happens | Why | What to do |
| --- | --- | --- |
| No ring is detected | The connection to the BTicino service is gone. | The `Connected to BTicino` sensor shows it; after ten minutes a repair appears too. The integration reconnects by itself. |
| A repair asks to log in again | The login expired beyond repair (the refresh token was refused). | Follow the repair: the same two ways to log in are offered, the devices and the history are kept. |
| A repair says the video is not available | Home Assistant could not load PyAV (`av`), which decodes the video. | It comes with Home Assistant; a restart or a reinstallation of the `stream` integration's requirements fixes it. Rings, history and opening keep working. |
| The live video stays empty | The panel answers *busy* while somebody talks on the indoor monitor. | It retries on its own; the video comes when the panel is free. |
| `snapshot_failed` | The panel was busy or unreachable at that moment. | Try again in a few seconds. |
| `no_camera` | This door entry system has no camera module. | The photo and video entities do not exist on it. |

### Removing

**Settings > Devices & services > BTicino EASYKIT > the three dots > Delete.**
This removes the entities, the history with its photos, and the storage of the
integration. The device "Home Assistant" stays registered on the BTicino
system, and so does its certificate. To also remove those, remove the device
from the BTicino app if it offers that, or change the account password to
invalidate the login.
