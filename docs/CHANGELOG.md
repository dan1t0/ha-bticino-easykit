# Changelog

## 0.1.1 - 2026-12-12

Focused maintenance after the first real-device checks. No change to device
identities, config-entry format or stored history is intended; no new login
should be required for an existing working installation.

### Fixes

- Preserve live viewing when the ring-preview cleanup runs.
- Retry temporary token-service outages rather than treating them as revoked
  credentials; report only safe authentication error identifiers.
- Prevent maintenance work from restarting a closed hub after a reload.
- Restore the hourly maintenance backstop and avoid holding the video dial
  lock while waiting for a photo.

### Tools and documentation

- Add the optional standard-library CLI login helper, placeholder credential
  file, usage guide and offline tests. Match the HA dialog's state; never
  publish a populated `.env` or callback containing a code.
- Run tool tests and lint in CI, alongside integration tests.
- Document original-project credits, architectural differences, native HA
  debug-log controls and the owner's initial hardware checks.
- Keep scratch installation ZIPs and credentials out of version control.

Validation: 297 integration tests and 17 offline CLI tests pass on the local
HA 2026.12.2 environment; Ruff lint/format pass. Anthropic Opus 5.5 accepted
the five main fixes on re-review. The subsequent small `UpdateFailed` logging
classification has its own hourly-outage regression test. The candidate has
not yet been verified on the owner's hardware.
