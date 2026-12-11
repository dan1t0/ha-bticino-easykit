# Security

This is a custom integration: it runs inside your Home Assistant, with the
access of the user that runs it. This page says what it does with your BTicino
credentials, what it protects and what it does not.

## Report a problem

A vulnerability in this integration: use
[private vulnerability reporting](https://github.com/dan1t0/ha-bticino-easykit/security/advisories/new)
on GitHub, and do not open an issue. A weakness in the BTicino cloud or the
protocol itself is better reported to BTicino/Legrand as well.

## What the integration holds, and where

| What | Where | Who can read it |
| --- | --- | --- |
| Your BTicino password | Nowhere. It is typed on the official login page only, which belongs to Microsoft. | Not this integration. |
| Login tokens | The config entry, in `.storage/` of the configuration folder. | The user that runs Home Assistant. |
| SIP address and password | The config entry. | Same. |
| Client certificate and its key | The config entry. | Same. |
| Photos of who rang | The storage of Home Assistant, in a file that keeps the permissions of the Home Assistant user. | Same. |
| History of the calls | Same file. | Same. |

Nothing of this is written to the logs, to the diagnostics file or anywhere
else. The diagnostics file is checked by a test against every one of those
values; a photo is not even included in it.

The tokens cannot be revoked from here: the BTicino app only registers its own
custom address as a redirect, so this integration cannot reach the page that
revokes them. When you remove the integration, the tokens simply expire unused
(the login lasts about an hour, the refresh token longer). If that is not
enough, change the password of the BTicino account.

## The connections

| Connection | Protection |
| --- | --- |
| REST API, login | HTTPS to `api.developer.legrand.com` and `eliotclouduamprd.b2clogin.com`, verified against the certificate authorities of the system. |
| SIP (rings, calls, opening) | TLS to `vdesip.bs.iotleg.com:5228`. The server is verified against the **Legrand root certificate that signed it**, which the integration carries: that root is private, so a normal trust store cannot verify it. |
| The same, client side | A client certificate issued by BTicino for this Home Assistant, plus the SIP password as a digest. |
| Video | SRTP, with the key negotiated in the call. The sender must be the relay named by the BTicino service, and the authentication tag of each packet is checked. One exception, inherited from the real panels: if the first 12 packets of a call all fail the check, the session assumes the panel does not sign its packets (the library never checked them) and stops verifying for that call. There is no replay protection. Video is a picture of who is at the door, not a credential. |

Verification is never turned off. There is no option to make the connection
accept a certificate it cannot verify. If BTicino ever changes its root, the
connection fails closed, and a new release of the integration is needed; the
*Extra CA certificate* option exists for exactly that case, so that a new root
can be trusted before a release carries it.

The original library and add-on disabled the verification of the SIP server
(`secure: false`, `rejectUnauthorized: false`): anyone able to get between
Home Assistant and BTicino could have impersonated the service, and the
password of the SIP account was sent to it. That is the largest single
difference between this integration and its sources.

## The door and the gate

- The open buttons are **disabled after the set-up**. Nothing opens until you
  enable one.
- The integration opens **only the locks it found at the BTicino system during
  the set-up**; any other id is refused, and nothing else can be sent through
  that path: the command is one JSON-RPC call with the id of a lock in it.
- The same open command is not sent twice within three seconds.
- Every command the gateway accepts fires the event `bticino_easykit_lock_opened`,
  so automations can keep a record.
- Home Assistant has no "ask before running" on an entity. The examples ask
  with a confirmation dialog on the dashboard, but a notification button, a
  script or an automation that presses the button opens without asking. Treat
  the lock buttons like you treat a garage door in Home Assistant.

The protocol cannot tell whether a lock really opened: the gateway only
confirms that it accepted the command. That is why the locks are buttons and
not locks.

## The guided login

The guided login serves the official BTicino login pages from your Home
Assistant, on your network, for ten minutes at most. That page is plain HTTP:
**your BTicino password crosses your network unencrypted**, and anyone who can
read that traffic can read the password. That is why the manual login, where
you type the password on Microsoft's HTTPS page, is the default and is called
recommended.

While it runs, the page is closed to everybody else: the first request must
carry the secret of the dialog, the following ones a cookie that only the
browser which opened the link has. Everything else gets a 404. The page passes
on requests only to `eliotclouduamprd.b2clogin.com`, over a verified HTTPS
connection, and only the parts of the page that belong to the login. It closes
when the login is done, when the dialog is closed, and after ten minutes.

## The photos

Photos of whoever rang are personal data. They are stored inside the storage of
Home Assistant, in a file readable by the Home Assistant user only, and they
are served through the camera endpoints, which ask for a signed-in session.
They are never written under `www/`, where Home Assistant serves files without
a login. The add-on did exactly that: its photos were readable by anybody who
could reach the frontend.

The history keeps the last ten calls. *Clear call history* deletes it, and
removing the integration deletes the whole file.

## Logs and diagnostics

- The integration logs errors and state changes, never credentials. The ids of
  the SIP messages are partly cut even in debug logs.
- The diagnostics file (Settings > Devices & services > BTicino EASYKIT > the
  three dots > Download diagnostics) lists versions, options, expiry dates,
  connection state and the history **without** the ids of the calls, with the
  plant and device ids partly hidden, and with no token, password, key,
  address or photo. A test loads the real file and checks it against all of
  those.

## What is not protected

- The path to BTicino is the cloud. If the BTicino service is broken into,
  whoever did it can ring, show a video and open a gate — with the app as much
  as with this integration. There is no local connection to the door entry
  system; it was not designed for one.
- Whoever can use your Home Assistant can open your gate, like they could turn
  off your alarm or unlock a smart lock. Give accounts and permissions
  accordingly, and do not expose the lock buttons to voice assistants if that
  is not what you want.
- The ring photo of the *Door Entry EASYKIT* app itself is not affected by any
  of this: the integration adds nothing on the BTicino side that the app does
  not already have.

## Dependencies

None besides Home Assistant itself: the manifest asks for no requirement of its
own. The video is decoded with PyAV, which Home Assistant already ships for its
`stream` integration; the integration only says that it loads after it.
