# BTicino login helper

Standard-library-only helper for the Home Assistant manual login flow. Run it
on a trusted machine with Python 3.10 or later. It does not change the integration.

1. Copy `tools/.env.example` to `.env` in the repository root, then fill in your
   account credentials. Do not commit or share the populated file. Existing
   environment variables take precedence over `.env`.
2. Start the Home Assistant login flow and copy its current authorize link.
3. Run from the repository root:

   ```sh
   python3 tools/bticino_get_code.py --url 'PASTE_CURRENT_HA_AUTHORIZE_LINK'
   ```

4. Paste the printed `com.legrandgroup.diy://oauth2redirect?...` URL into the
   same Home Assistant dialog. Treat this URL as a secret; do not share logs or
   screenshots containing it.

Alternatively use `--state 'STATE_FROM_CURRENT_HA_DIALOG'`. Without configured
credentials the helper prompts for an email and a hidden password. Positional
email/password arguments remain supported, but passwords on the command line
can appear in process listings and shell history.

## Credential file syntax

The helper reads only the root `.env`, regardless of the current directory.
Use one `KEY=value` assignment per line; optional `export ` is supported.
Matching outer single or double quotes are removed. Interior punctuation,
including `#`, `=`, quotes, `!`, `$`, and backslashes, is preserved literally:
there is no shell expansion, escape decoding, or inline comment processing.
Unquoted surrounding whitespace is stripped; quote values to retain it.
To retain literal matching quotes at both ends of a password, wrap the whole
value in the other quote style. Do not append comments to credential lines.

## Optional diagnosis

```sh
python3 tools/bticino_get_code.py --url 'PASTE_CURRENT_HA_AUTHORIZE_LINK' --diagnose
```

This exchanges and **consumes** the authorization code. It prints no callback
URL or tokens and does not save tokens. Generate a fresh code without
`--diagnose` before continuing in Home Assistant. Errors show only fixed local
messages, HTTP status values, and a bounded allowlist of B2C error identifiers,
not raw server messages. Redirects stay on the fixed HTTPS login origin; only
the final validated app callback is accepted. If the upstream login page
changes, the helper may need updating.

## Offline tests

```sh
python3 -m unittest discover -s tools
```

Tests mock the login, token exchange, prompts, and root `.env` loading. They
use dummy credentials and do not require a real account or network connection.
