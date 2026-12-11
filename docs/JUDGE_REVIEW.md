# Independent review

Before the first release the integration was handed, with its docs and tests,
to a reviewer that had not written any of it, with one brief: judge it as a
maintainer deciding whether it is safe to release, security first. The reviewer
read the whole integration and protocol layer, the docs, the tests, the
original Node.js library, and checked the claims about Home Assistant 2026.12
against its installed source. This page is its report, and what was done with
it.

## Verdict

> Yes — I would release this as a pre-release custom integration. The security
> posture is genuinely better than both upstreams, the protocol port is
> faithful where it should be and fixed where it should be, and the test suite
> is the strongest part of the repo. But fix these five first.

All five are fixed (below). Nothing critical was found; the reviewer
explicitly confirmed the four points it was told to worry about most:

- TLS verification is never disabled; a wrong certificate is refused on every
  SIP path, and the tests prove it.
- No token, password, key, or authorization code is ever logged, stored outside
  the config entry, or returned by the diagnostics.
- The open command cannot name anything but the locks found at set-up; the
  lock id is validated before it is serialized; headers are sanitized.
- The guided login page is gated and short-lived; it is not an open relay.

## Findings and what changed

| # | Severity | Finding | Done |
| --- | --- | --- | --- |
| 1 | major | After one outage the periodic re-REGISTER was gone for good: the keepalive task was created only once per listener. Rings would stop while "Connected" stayed on. | A new keepalive task per session (`protocol/listener.py`). Test: `test_keeps_reregistering_after_a_reconnect`. |
| 2 | major | "Never the same open command twice in three seconds" was checked before the command was sent, so two concurrent presses sent two commands. | The slot is claimed before the command leaves, released if it fails (`coordinator.py`). Tests: `test_concurrent_presses_send_one_open_command`, `test_a_failed_open_command_frees_the_lock_for_a_retry`. |
| 3 | minor | The `state` of the guided link stayed valid for the whole ten minutes, although the docs said the cookie of the page was the only key after the first visit. | Once a browser holds the cookie, the state is spent (`login.py`). Test extended: a copy of the link gets 404. |
| 4 | minor | The "only the tenant's paths are relayed" check could be bypassed with `%2F..%2F`. | Encoded slashes and dots, empty segments and `..` are refused before the prefix check (`login.py`). Test extended with five such paths. |
| 5 | minor | SECURITY.md said every SRTP packet is authenticated; the code gives up verifying after 12 failed packets at the start of a call (a compatibility fallback for panels that do not sign). | The docs now say exactly that, and that there is no replay protection. The fallback is kept: without it an unsigned panel shows no video. |
| 6 | minor | Two fire-and-forget tasks in `protocol/video.py` were not referenced and could be collected by the loop. | Kept in a set until done. |
| 7 | minor | EC key generation and certificate parsing run on the event loop (single-digit milliseconds). | Not changed for this release; noted for the next. |
| 8-10 | nit | Status codes matched as substrings in `_is_transient`; the SIP request line is not CRLF-sanitized (all its inputs are already constrained); a bogus giant `Content-Length` clears the frame buffer instead of reconnecting. | Not changed for this release; noted. |
| 11 | nit | Three tests were missing, matching findings 1-3. | Added. |

Categories with nothing to report, in the reviewer's words: Home Assistant
practices for 2026.12 (no core-only API, `HassKey`, `runtime_data`, private
`Store`, repairs, translation keys, manifest order), credential storage, and
the SIP framing (Content-Length based, which the library did not do).

## On the tests

> The suite runs the protocol, not mocks of it: real TLS loopback servers that
> verify the client's digest themselves, an independent RFC 3711 reference
> encryptor, real libx264-encoded H.264, byte-for-byte CSR comparison with the
> Node.js library, untrusted-certificate tests in all three SIP paths.

After the fixes: 266 tests, about 60 seconds.
