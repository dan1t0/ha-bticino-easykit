# Test report

What was tested, how, and what was not. This integration has **not run on a real
door entry system**: there was no BTicino account and no hardware available
while it was written. Everything below is a simulation, except where "real" is
written.

## The automated test suite

Run with `python -m pytest tests` in a virtual environment with
`requirements_test.txt`. 266 tests, about 60 seconds, on each of the three
versions above (each in its own virtual environment with the matching
`pytest-homeassistant`).

| File | What it covers |
| --- | --- |
| `tests/protocol/*` | The protocol layer against a fake SIP server over real TLS on the loopback interface, real SRTP encrypted by an independent reference encryptor, real H.264 encoded during the test, and the CSR byte-for-byte like the Node.js library. 138 tests. |
| `tests/test_init.py` | Set-up, unload, removal, the token and certificate maintenance, the connectivity repair, and the repair for a missing PyAV. |
| `tests/test_config_flow.py` | The login (both ways, every wrong answer), the plants, the registration, the reauthentication, the options, and the texts of every dialog. |
| `tests/test_login.py` | The guided login page over real HTTP: who may use it, what reaches BTicino, the end of the login, its lifetime. |
| `tests/test_entities.py` | Rings, missed calls, "answered elsewhere" (with the 25-second rule of the add-on), the timers, the history, the lock buttons and their guards, the sensors. |
| `tests/test_camera.py` | Who gets a photo, the live video with one and two viewers, the video of a ring and its photo, a plant without camera, the photo cameras as streams. |
| `tests/test_diagnostics.py` | The downloaded file against every value only the config entry may know. |
| `tests/test_examples.py` | The examples: every automation accepted by Home Assistant's own validation, every entity named really exists, one automation runs end to end. |
| `tests/test_manifest.py` | The manifest, `hacs.json`, and the translations: the same checks hassfest makes, in the suite. |

The fake servers speak the real protocol: the SIP server presents a real
certificate and asks for digest authentication, the media relay latches on UDP
and sends real SRTP, and the HTTP service of BTicino answers at the addresses
the integration expects. A test that opens sockets says so in its signature;
nothing ever leaves the loopback interface.

### On which versions of Home Assistant

| Version | Result |
| --- | --- |
| 2026.11.0 | All 266 tests pass. The code runs on it, but it is not offered the install (see below). |
| 2026.12.0 | All 266 tests pass. The minimum in `hacs.json`. |
| 2026.12.2 | All 266 tests pass. The version the suite is developed against. |

2026.11 was not chosen as the minimum although the code runs on it: Home
Assistant 2026.11 pins `av==19.0.0` for its video, a version that was **yanked
from PyPI for a memory-correction problem** ("Use 19.0.2 or later"). 2026.12.0
is the first release with the fixed `av==19.0.2`.

2026.10 and older cannot work: the config flow uses `probatio`, the schema
library Home Assistant only ships from 2026.10, and the official test package
`pytest-homeassistant` only exists from 2026.11.

### The original add-on

No automated test of the add-on was ported: it had none. Its behaviour is the
reference, not its code quality; see
[FEATURE_PARITY.md](FEATURE_PARITY.md).

## The real Home Assistant container

An isolated **Home Assistant Container 2026.12.2** (the image
`ghcr.io/home-assistant/home-assistant:2026.12.2`) with a fresh configuration
and nothing else in it. Through its real HTTP API, with a fresh onboarding:

| Check | Result |
| --- | --- |
| The integration loads and is offered by Home Assistant | yes |
| The config flow opens, with the menu of the two ways to log in | yes |
| The manual way shows the official BTicino login link | yes |
| The guided way serves its page on port 8099 | yes |
| The page answers a request with a wrong state | 404 |
| The page answers the request with the right state | 200, the real 82 KB login page of BTicino |
| The dialog reports "login not completed" until the login happens | yes |
| The flow is aborted, nothing is left behind | yes |
| Errors in the log of the container | none |

The request with the right state went through the proxy to the real
`eliotclouduamprd.b2clogin.com`: the login page was really fetched once, as a
browser would. **No account was used, no credentials were typed, no login was
completed.**

What the container also showed: the guided link carries the address the
container sees (`http://192.168.215.x:8099`), which devices on the home network
cannot reach. That is now written in
[INSTALLATION.md](INSTALLATION.md#set-up): on Container, use the manual login or
host networking.

## The real checks of the Marketplace and the catalog

Run where they will run: on GitHub, with the workflows of the repository.

| Check | Result |
| --- | --- |
| **hassfest** (the same image the workflow uses) | Passes. It found two real problems on the way, both fixed: the `http` component was not declared, and one error text was an object. The manifest keys must be `domain`, `name`, then alphabetical — my rewrite had broken that too. |
| **The HACS action** (`hacs/action`, `category: integration`) | 9 of 10 checks pass. The only failure is the licence, which GitHub reads from the default branch `main`: the fixed licence is on `feature/native-ha-integration` and becomes valid with the release. |
| **The tests** on GitHub's Linux runner | Pass, including the installation of `libturbojpeg` the camera platform needs. |
| GitHub's licence detection (licensee) | The MIT text must be the licence and nothing else: the note that ended the file, inherited from the add-on, is removed. To be confirmed on `main`. |

## The checks against the real BTicino service

Everything was kept to what a browser does on the public login page. No account,
no password, no hardware.

| What | When |
| --- | --- |
| The authorize page, fetched once unauthenticated (the page is JavaScript, the API base is relative, the login ends with a redirect to the app scheme — which the page can catch) | 2026-12-11, in the container test |
| The cookies the login site sets, for the translation of the proxy | 2026-12-11 |
| The redirect URIs registered for the app: `http://localhost` and `my.home-assistant.io` are refused with `AADB2C90006` | 2026-12-10 |
| The certificate of the SIP service, signed by the private Legrand root | 2026-12-10 |

## What is NOT tested

- **No real ring, no real video, no real opening.** The behaviour is ported
  from the add-on and the library and verified against fakes that speak their
  protocol; a physical door entry system may still differ.
- **No real login.** The exchange of the authorization code for tokens is
  tested against a fake of the service; no BTicino account was ever logged in.
- The guided login was never finished by a real browser against the real site
  (the flow stops at the page).
- The behaviour on a second camera (`camera_index` 2 to 4): the option exists,
  the re-INVITE is tested against the fake, no real panel with two cameras was
  available.
- Long-run behaviour: the renewal of the certificate after a year, the
  reconnection after days. The timers are tested with the clock of the tests,
  not waited for.

## The first experimental release

Until a door entry system says otherwise, this project is a port verified by
simulation. The release notes should say so, and the first release should be
marked as a **pre-release**.
