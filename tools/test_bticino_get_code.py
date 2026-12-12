"""Offline CLI regression tests; no account or network required."""

import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import urllib.error
import urllib.parse
import urllib.request

import bticino_get_code as cli


class Response(io.BytesIO):
    def __init__(self, body=b"", status=200, location=None):
        super().__init__(body)
        self.status = status
        self.headers = {"Location": location} if location else {}


class LoginCliTests(unittest.TestCase):
    def invoke(
        self,
        *,
        payload=None,
        callback=None,
        diagnose=None,
        failure=None,
        login_body=None,
        login_status=200,
        page=None,
    ):
        """Exercise the full CLI with only dummy credentials and fake HTTP."""
        callback = callback or f"{cli.REDIRECT}?code=private-code&state=ha-state"
        requests = []
        responses = [
            Response(
                page
                if page is not None
                else (
                    b'var SETTINGS = {"csrf":"private-csrf","transId":"tx/+?",'
                    b'"api":"CombinedSigninAndSignup"};'
                )
            ),
            Response(
                login_body
                if login_body is not None
                else json.dumps(
                    {"status": "200"} if payload is None else payload
                ).encode(),
                status=login_status,
            ),
            Response(status=302, location=callback),
        ]
        if diagnose is not None:
            responses.append(Response(json.dumps(diagnose).encode()))

        def open_request(request, timeout):
            requests.append(request)
            self.assertEqual(timeout, 30)
            if failure:
                raise failure
            return responses.pop(0)

        class Opener:
            open = staticmethod(open_request)

        stdout, stderr = io.StringIO(), io.StringIO()
        argv = ["--url", cli.authorize_url("ha-state")]
        if diagnose is not None:
            argv.append("--diagnose")
        with (
            patch.dict(
                os.environ,
                {
                    "BTICINO_EMAIL": "user@example.test",
                    "BTICINO_PASSWORD": "private-password!=#'\"",
                },
                clear=True,
            ),
            patch.object(cli, "load_dotenv") as dotenv,
            patch.object(
                cli.urllib.request, "build_opener", return_value=Opener()
            ) as build,
            patch("builtins.input", side_effect=AssertionError("unexpected prompt")),
            patch.object(
                cli.getpass, "getpass", side_effect=AssertionError("unexpected prompt")
            ),
            patch("socket.socket", side_effect=AssertionError("network forbidden")),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            result = cli.main(argv)
        dotenv.assert_called_once_with(
            Path(cli.__file__).resolve().parent.parent / ".env"
        )
        self.assertTrue(
            any(
                isinstance(handler, cli.SafeRedirectHandler)
                for handler in build.call_args_list[0].args
            )
        )
        return result, stdout.getvalue(), stderr.getvalue(), requests

    def test_cli_env_credentials_and_successful_callback(self):
        result, stdout, stderr, requests = self.invoke()
        self.assertEqual(result, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(
            stdout.strip(), f"{cli.REDIRECT}?code=private-code&state=ha-state"
        )
        authorize = urllib.parse.urlsplit(requests[0].full_url)
        self.assertEqual(urllib.parse.parse_qs(authorize.query)["state"], ["ha-state"])
        login = urllib.parse.urlsplit(requests[1].full_url)
        self.assertEqual(login.path, f"/{cli.TENANT}/{cli.POLICY}/SelfAsserted")
        self.assertEqual(urllib.parse.parse_qs(login.query)["tx"], ["tx/+?"])
        self.assertEqual(
            urllib.parse.parse_qs(requests[1].data.decode()),
            {
                "request_type": ["RESPONSE"],
                "logonIdentifier": ["user@example.test"],
                "password": ["private-password!=#'\""],
            },
        )
        self.assertEqual(requests[1].get_header("X-csrf-token"), "private-csrf")
        self.assertEqual(
            urllib.parse.urlsplit(requests[2].full_url).path,
            f"/{cli.TENANT}/{cli.POLICY}/api/CombinedSigninAndSignup/confirmed",
        )

    def test_diagnose_consumes_code_without_printing_secrets(self):
        result, stdout, stderr, requests = self.invoke(
            diagnose={
                "access_token": "private-access-token",
                "refresh_token": "private-refresh-token",
            }
        )
        self.assertEqual(result, 0)
        self.assertEqual(len(requests), 4)
        self.assertEqual(
            urllib.parse.urlsplit(requests[3].full_url).path,
            f"/{cli.TENANT}/oauth2/v2.0/token",
        )
        self.assertEqual(
            urllib.parse.parse_qs(requests[3].data.decode())["code"], ["private-code"]
        )
        self.assertIn("consumed", stdout)
        for secret in (
            "private-code",
            "private-access-token",
            "private-refresh-token",
            "private-password",
        ):
            self.assertNotIn(secret, stdout + stderr)

    def test_rejection_output_is_fixed_and_bounded(self):
        for payload in (
            {"status": "400", "message": "private-password\n" * 1000},
            [],
            "secret",
            False,
        ):
            with self.subTest(payload=type(payload).__name__):
                result, stdout, stderr, _ = self.invoke(payload=payload)
                self.assertEqual(result, 1)
                self.assertEqual(stdout, "")
                self.assertLess(len(stderr), 150)
                self.assertNotIn("private-password", stderr)

    def test_bad_callbacks_are_not_printed(self):
        for query in (
            "code=secret&state=wrong",
            "code=secret&code=&state=ha-state",
            "error=secret&code=secret&state=ha-state",
        ):
            with self.subTest(query=query):
                result, stdout, stderr, _ = self.invoke(
                    callback=f"{cli.REDIRECT}?{query}"
                )
                self.assertEqual(result, 1)
                self.assertEqual(stdout, "")
                self.assertNotIn("secret", stderr)

    def test_external_confirmation_redirect_is_not_followed(self):
        result, stdout, stderr, requests = self.invoke(
            callback="https://example.test/private-csrf"
        )
        self.assertEqual(result, 1)
        self.assertEqual(len(requests), 3)
        self.assertEqual(stdout, "")
        self.assertNotIn("private-csrf", stderr)

    def test_malformed_and_http_error_responses_are_safe(self):
        for kwargs in (
            {"login_body": b"private-password: invalid JSON"},
            {"login_body": b"private-password", "login_status": 403},
            {"page": b"private-password: unexpected login page"},
        ):
            with self.subTest(kwargs=list(kwargs)):
                result, stdout, stderr, _ = self.invoke(**kwargs)
                self.assertEqual(result, 1)
                self.assertEqual(stdout, "")
                self.assertNotIn("private-password", stderr)
                self.assertNotIn("Traceback", stderr)

    def test_network_errors_do_not_leak_exception_text(self):
        for error in (
            urllib.error.URLError("private-password"),
            urllib.error.HTTPError(cli.B2C, 500, "private-password", {}, None),
        ):
            with self.subTest(error=type(error).__name__):
                result, stdout, stderr, _ = self.invoke(failure=error)
                self.assertEqual(result, 1)
                self.assertEqual(stdout, "")
                self.assertNotIn("private-password", stderr)
                self.assertNotIn("Traceback", stderr)

    def test_diagnose_errors_are_bounded_and_allowlisted(self):
        result, stdout, stderr, _ = self.invoke(
            diagnose={
                "error_description": "private-code\n"
                + " ".join(f"AADB2C{i}" for i in range(1000)),
            }
        )
        self.assertEqual(result, 1)
        self.assertEqual(stdout, "")
        self.assertLess(len(stderr), 150)
        self.assertNotIn("private-code", stderr)

    def test_redirect_handler_rejects_external_targets(self):
        handler = cli.SafeRedirectHandler()
        request = cli.upstream_request(cli.B2C + "/login", data=b"private-password")
        for target in (
            "https://example.test/",
            cli.B2C.replace("https:", "http:") + "/",
            "https://eliotclouduamprd.b2clogin.com@example.test/",
            "file:///secret",
        ):
            with self.subTest(target=target), self.assertRaises(cli.LoginError):
                handler.redirect_request(request, None, 302, "Found", {}, target)
        redirect = handler.redirect_request(
            request, None, 302, "Found", {}, cli.B2C + "/next"
        )
        self.assertEqual(redirect.full_url, cli.B2C + "/next")

    def test_settings_validate_values_and_api_path(self):
        for data in (
            {"csrf": [], "transId": "tx"},
            {"csrf": "csrf", "transId": None},
            {"csrf": "csrf", "transId": "tx", "api": "../../evil"},
        ):
            with self.subTest(data=data), self.assertRaises(cli.LoginError):
                cli.extract_settings("var SETTINGS = " + json.dumps(data) + ";")

    def test_url_is_not_used_as_password(self):
        args = cli.parse_arguments(["--url", cli.authorize_url("ha-state")])
        self.assertEqual(args.state, "ha-state")
        self.assertIsNone(args.email)
        self.assertIsNone(args.password)

    def test_options_and_positionals(self):
        args = cli.parse_arguments(["user@example.test", "--state", "ha-state"])
        self.assertEqual(args.email, "user@example.test")
        self.assertIsNone(args.password)
        self.assertEqual(args.state, "ha-state")

    def test_shell_escaped_url(self):
        url = cli.authorize_url("ha-state")
        escaped = url.replace("?", r"\?").replace("=", r"\=").replace("&", r"\&")
        args = cli.parse_arguments(["--url", escaped])
        self.assertEqual(args.state, "ha-state")
        self.assertEqual(args.url, url)

    def test_state_is_required(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cli.parse_arguments([])

    def test_bad_url_fails_before_login(self):
        for url in ("https://example.test/?state=x", cli.authorize_url("")):
            with (
                contextlib.redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit),
            ):
                cli.parse_arguments(["--url", url])

    def test_env_preserves_special_characters(self):
        for value in (
            "abc!",
            "abc'!",
            'abc"!',
            "a=b#c!",
            "'abc!'",
            '"abc!"',
            r"a\b$HOME!#=",
            "\"'abc!'\"",
            "' padded value '",
        ):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / ".env"
                path.write_text(f"BTICINO_PASSWORD={value}\n")
                with patch.dict(os.environ, {}, clear=True):
                    cli.load_dotenv(path)
                    expected = (
                        value[1:-1]
                        if value[0] == value[-1] and value[0] in "\"'"
                        else value
                    )
                    self.assertEqual(os.environ["BTICINO_PASSWORD"], expected)

    def test_env_does_not_override_existing_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            path.write_text("export BTICINO_PASSWORD=file-password\n")
            with patch.dict(
                os.environ, {"BTICINO_PASSWORD": "environment-password"}, clear=True
            ):
                cli.load_dotenv(path)
                self.assertEqual(os.environ["BTICINO_PASSWORD"], "environment-password")


if __name__ == "__main__":
    unittest.main()
