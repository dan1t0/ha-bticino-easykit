#!/usr/bin/env python3
"""Get the BTicino EASYKIT login redirect URL from the command line.

Prints the final redirect URL:
  com.legrandgroup.diy://oauth2redirect?code=...&state=...

Paste that whole URL into the Home Assistant manual login field
("Paste the full address of the page after the login").

The password is used only for this login request and is not stored.
Run on a machine you trust. This scripts the B2C web login page; if
Microsoft/BTicino change that page, it may stop working.
"""

from __future__ import annotations

import argparse
import getpass
from http.client import HTTPException
from http.cookiejar import CookieJar
import json
import os
from pathlib import Path
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

B2C = "https://eliotclouduamprd.b2clogin.com"
TENANT = "EliotClouduamprd.onmicrosoft.com"
POLICY = "B2C_1_DoorEliot-DIY-SignUporSignIn"
CLIENT_ID = "032e1c93-4c8f-4618-9a9c-0355059678cf"
REDIRECT = "com.legrandgroup.diy://oauth2redirect"
SCOPE = (
    "https://EliotClouduamprd.onmicrosoft.com/security/access.full "
    "offline_access openid"
)
UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)


class LoginError(Exception):
    """A fixed, safe-to-display local error message."""


def is_upstream(url: str) -> bool:
    target = urllib.parse.urlsplit(url)
    return (
        target.scheme == "https" and target.netloc == urllib.parse.urlsplit(B2C).netloc
    )


class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Never forward passwords, CSRF headers, or codes to another origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not is_upstream(newurl):
            raise LoginError("refused redirect outside the BTicino login service")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def upstream_request(url: str, **kwargs) -> urllib.request.Request:
    if not is_upstream(url):
        raise LoginError("refused request outside the BTicino login service")
    return urllib.request.Request(url, **kwargs)  # noqa: S310 - fixed HTTPS origin checked above


def authorize_url(state: str) -> str:
    query = urllib.parse.urlencode(
        {
            "client_id": CLIENT_ID,
            "redirect_uri": REDIRECT,
            "response_type": "code",
            "scope": SCOPE,
            "p": POLICY,
            "state": state,
        }
    )
    return f"{B2C}/{TENANT}/oauth2/v2.0/authorize?{query}"


def extract_settings(page: str) -> dict[str, str]:
    match = re.search(r"var SETTINGS\s*=\s*(\{.*?\});", page, re.S)
    if not match:
        raise LoginError("could not find SETTINGS in the login page (page changed?)")
    raw = match.group(1)
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:

        def grab(name: str, default: str | None = None) -> str:
            found = re.search(rf'"{re.escape(name)}"\s*:\s*"([^"]*)"', raw)
            if found:
                return found.group(1)
            if default is not None:
                return default
            raise LoginError(f"missing {name} in SETTINGS")

        data = {
            "csrf": grab("csrf"),
            "transId": grab("transId"),
            "api": grab("api", "CombinedSigninAndSignup"),
        }
    if not isinstance(data, dict):
        raise LoginError("unexpected login SETTINGS shape")
    settings = {key: data.get(key) for key in ("csrf", "transId", "api")}
    settings["api"] = settings["api"] or "CombinedSigninAndSignup"
    if any(not isinstance(value, str) or not value for value in settings.values()):
        raise LoginError("unexpected login SETTINGS values")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", settings["api"]):
        raise LoginError("unexpected login API name")
    return settings


def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("email", nargs="?")
    parser.add_argument("password", nargs="?", help="Prefer .env or the hidden prompt")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--url", help="Login link from the currently open HA dialog")
    source.add_argument("--state", help="State from the currently open HA dialog")
    parser.add_argument(
        "--diagnose",
        action="store_true",
        help="Test the token exchange locally; consumes the code, prints no tokens",
    )
    args = parser.parse_args(argv)
    if args.url:
        # Shell completion may escape URL punctuation even inside pasted quotes.
        args.url = re.sub(r"\\([?=&])", r"\1", args.url)
        url = urllib.parse.urlsplit(args.url)
        query = urllib.parse.parse_qs(url.query)
        if (
            url.scheme != "https"
            or url.netloc != urllib.parse.urlsplit(B2C).netloc
            or url.path != f"/{TENANT}/oauth2/v2.0/authorize"
        ):
            parser.error("--url must be the official BTicino authorize link from HA")
        states = query.get("state", [])
        if len(states) != 1 or not states[0]:
            parser.error("--url must contain exactly one nonempty state")
        args.state = states[0]
    if not args.state or not args.state.strip():
        parser.error("state cannot be empty")
    return args


def diagnose_code(opener, callback: str) -> int:
    """Consume a code to check B2C directly without printing credentials."""
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(callback).query)
    body = urllib.parse.urlencode(
        {
            "grant_type": "authorization_code",
            "client_id": CLIENT_ID,
            "code": query["code"][0],
            "redirect_uri": REDIRECT,
            "scope": SCOPE,
        }
    ).encode()
    request = upstream_request(
        f"{B2C}/{TENANT}/oauth2/v2.0/token?p={POLICY}",
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        response = opener.open(request, timeout=30)
    except urllib.error.HTTPError as error:
        response = error
    with response:
        status = response.status
        try:
            payload = json.loads(response.read())
        except ValueError:
            payload = {}
    if status == 200 and isinstance(payload, dict) and payload.get("access_token"):
        print("OK: BTicino accepted the token exchange. No tokens saved or printed.")
        print("This code was consumed. Generate a NEW code without --diagnose for HA.")
        return 0
    # Allowlist identifiers only: descriptions can contain private account data.
    description = (
        str(payload.get("error_description", "")) if isinstance(payload, dict) else ""
    )
    identifiers = sorted(set(re.findall(r"\bAADB2C[0-9]{1,10}\b", description[:8192])))[
        :5
    ]
    print(
        f"ERROR: token exchange HTTP {status}; "
        f"B2C codes: {', '.join(identifiers) or 'none'}",
        file=sys.stderr,
    )
    return 1


def run(argv: list[str] | None = None) -> int:
    args = parse_arguments(argv)
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    env_email = os.environ.get("BTICINO_EMAIL", "").strip()
    env_password = os.environ.get("BTICINO_PASSWORD", "")

    email = args.email or env_email or input("BTicino email: ").strip()
    password = args.password or env_password or getpass.getpass("BTicino password: ")

    if not email or not password:
        print(
            "ERROR: set BTICINO_EMAIL and BTICINO_PASSWORD in .env "
            "(or pass them as arguments)",
            file=sys.stderr,
        )
        return 2

    state = args.state

    jar = CookieJar()
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(jar), SafeRedirectHandler()
    )
    opener.addheaders = [("User-Agent", UA)]

    # 1) Load authorize page (cookies + csrf/transId).
    with opener.open(upstream_request(authorize_url(state)), timeout=30) as resp:
        page = resp.read().decode("utf-8", "replace")
    settings = extract_settings(page)
    csrf = settings["csrf"]
    trans_id = settings["transId"]
    api = settings["api"]

    # 2) Post credentials.
    # `tenant` from SETTINGS already includes the policy; this is the working endpoint.
    base = f"{B2C}/{TENANT}/{POLICY}"
    self_asserted = (
        f"{base}/SelfAsserted?tx={urllib.parse.quote(trans_id, safe='')}&p={POLICY}"
    )
    form = urllib.parse.urlencode(
        {"request_type": "RESPONSE", "logonIdentifier": email, "password": password}
    ).encode()
    post = upstream_request(
        self_asserted,
        data=form,
        headers={
            "X-CSRF-TOKEN": csrf,
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "X-Requested-With": "XMLHttpRequest",
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "User-Agent": UA,
        },
        method="POST",
    )
    try:
        with opener.open(post, timeout=30) as resp:
            body = resp.read().decode("utf-8", "replace")
            status = resp.status
    except urllib.error.HTTPError as err:
        with err:
            status = err.code
        body = ""
    if status != 200:
        print(f"ERROR: login request failed (HTTP {status})", file=sys.stderr)
        return 1
    try:
        payload = json.loads(body)
        if not isinstance(payload, dict) or str(payload.get("status")) != "200":
            print(
                "ERROR: login rejected or returned an unexpected response",
                file=sys.stderr,
            )
            return 1
    except json.JSONDecodeError:
        print("ERROR: login returned an unexpected response", file=sys.stderr)
        return 1

    # 3) Confirm and capture the redirect to com.legrandgroup.diy://...
    confirm = (
        f"{base}/api/{api}/confirmed"
        f"?csrf_token={urllib.parse.quote(csrf, safe='')}"
        f"&tx={urllib.parse.quote(trans_id, safe='')}&p={POLICY}"
    )

    class NoRedir(urllib.request.HTTPErrorProcessor):
        def http_response(self, request, response):
            return response

        https_response = http_response

    noredir = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(jar), NoRedir()
    )
    noredir.addheaders = [("User-Agent", UA)]
    current_url = confirm
    for _ in range(10):
        with noredir.open(upstream_request(current_url), timeout=30) as resp:
            location = resp.headers.get("Location", "")
            status = resp.status
        if status not in (301, 302, 303, 307, 308) or not location:
            break
        next_url = urllib.parse.urljoin(current_url, location)
        target = urllib.parse.urlsplit(next_url)
        if (
            target.scheme == "com.legrandgroup.diy"
            and target.netloc == "oauth2redirect"
            and not target.path
            and not target.fragment
        ):
            result = urllib.parse.parse_qs(target.query, keep_blank_values=True)
            codes = result.get("code", [])
            if (
                result.get("state") != [state]
                or len(codes) != 1
                or not codes[0]
                or "error" in result
            ):
                print(
                    "ERROR: callback has no code or has a different state",
                    file=sys.stderr,
                )
                return 1
            if args.diagnose:
                return diagnose_code(opener, next_url)
            print(next_url)
            return 0
        if not is_upstream(next_url):
            print(
                "ERROR: refused redirect outside the BTicino login service",
                file=sys.stderr,
            )
            return 1
        current_url = next_url

    print(
        f"ERROR: login did not produce the redirect URL. Last status={status}",
        file=sys.stderr,
    )
    return 1


def main(argv: list[str] | None = None) -> int:
    try:
        return run(argv)
    except LoginError as error:
        print(f"ERROR: {error}", file=sys.stderr)
    except (OSError, ValueError, EOFError, HTTPException):
        # Exception text may include URLs, credentials, or server response bodies.
        print(
            "ERROR: could not complete login; "
            "check connectivity and local configuration",
            file=sys.stderr,
        )
    except KeyboardInterrupt:
        print("ERROR: login cancelled", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
