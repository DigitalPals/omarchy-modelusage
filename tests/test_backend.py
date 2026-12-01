from __future__ import annotations

import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures"
BACKEND = ROOT / "scripts" / "usage-fetch.py"
sys.path.insert(0, str(BACKEND.parent))
SPEC = importlib.util.spec_from_file_location("model_usage_backend", BACKEND)
assert SPEC and SPEC.loader
usage = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = usage
SPEC.loader.exec_module(usage)


def fixture(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class NormalizationTests(unittest.TestCase):
    def test_claude_flat_scoped_limits_and_credits(self):
        windows, credits = usage.parse_claude_usage(fixture("claude-usage.json"))
        self.assertEqual([row["id"] for row in windows], ["session", "weekly", "fable-1m-an-intentionally-long-model-label-weekly"])
        self.assertEqual(windows[0]["used"], 42.5)
        self.assertEqual(windows[0]["remaining"], 57.5)
        self.assertEqual(windows[2]["used"], 91)
        self.assertIn("intentionally long", windows[2]["label"])
        self.assertEqual(credits["used"], 12.5)
        self.assertEqual(credits["limit"], 50)
        self.assertEqual(credits["remaining"], 37.5)
        self.assertEqual(credits["currency"], "USD")

    def test_claude_fable_week_names_its_model(self):
        windows, _ = usage.parse_claude_usage(fixture("claude-usage.json"))
        self.assertEqual([row.get("model") for row in windows], [None, None, "fable"])
        live = {
            "seven_day": {"utilization": 25, "resets_at": "2030-01-08T00:00:00Z"},
            "seven_day_sonnet": {"utilization": 5},
            "seven_day_overage_included": {"utilization": 40, "resets_at": "2030-01-08T00:00:00Z"},
            "limits": [
                {"kind": "weekly_all", "group": "weekly", "percent": 25, "scope": None, "is_active": True},
                {"kind": "weekly_scoped", "group": "weekly", "percent": 61, "resets_at": "2030-01-08T00:00:00Z",
                 "scope": {"model": {"id": None, "display_name": "Fable"}, "surface": None}, "is_active": False},
            ],
        }
        windows, _ = usage.parse_claude_usage(live)
        self.assertEqual([(row["label"], row["used"], row.get("model")) for row in windows],
                         [("Weekly limit", 25, None), ("Sonnet weekly", 5, "sonnet"), ("Fable weekly", 61, "fable")],
                         "the inactive typed Fable entry still counts, and wins over the flat field")
        del live["limits"]
        windows, _ = usage.parse_claude_usage(live)
        fable = windows[-1]
        self.assertEqual((fable["id"], fable["label"], fable["used"], fable["model"], fable["windowSeconds"]),
                         ("fable-weekly", "Fable weekly", 40, "fable", usage.SEVEN_DAYS),
                         "without the typed entry, seven_day_overage_included is the Fable week")
        surface = {"limits": [{"kind": "weekly_scoped", "group": "weekly", "percent": 3,
                               "scope": {"surface": {"display_name": "Claude Design"}}}]}
        self.assertNotIn("model", usage.parse_claude_usage(surface)[0][0], "a surface scope names no model")

    def test_claude_low_percentages_are_not_misread_as_fractions(self):
        windows, _ = usage.parse_claude_usage({
            "five_hour": {"utilization": 0.5},
            "seven_day": {"utilization": 1},
        })
        self.assertEqual([row["used"] for row in windows], [0.5, 1])

    def test_codex_multi_bucket_spend_and_reset_credits(self):
        windows, credits, plan, reached = usage.parse_codex_rate_limits(
            fixture("codex-rate-limits.json")
        )
        self.assertEqual(plan, "ChatGPT Pro")
        self.assertEqual(reached, "")
        self.assertEqual(len(windows), 4)
        self.assertEqual(windows[0]["label"], "5 hour limit")
        self.assertEqual(windows[1]["label"], "Weekly limit")
        self.assertIn("Extra Long Context Preview", windows[2]["label"])
        self.assertEqual(windows[3]["detail"], "$12.00 used of $50.00")
        self.assertEqual(credits["remaining"], 17.5)
        self.assertEqual(credits["resetCreditsAvailable"], 2)

    def test_codex_legacy_single_bucket(self):
        raw = fixture("codex-rate-limits.json")
        raw["rateLimitsByLimitId"] = None
        windows, _, plan, _ = usage.parse_codex_rate_limits(raw)
        self.assertEqual(len(windows), 2)
        self.assertEqual(plan, "ChatGPT Pro")

    def test_kimi_current_payload_profile_and_wallet_units(self):
        windows, credits, fallback_plan = usage.parse_kimi_usage(fixture("kimi-usage.json"))
        plan, account = usage.parse_kimi_profile(fixture("kimi-profile.json"))
        self.assertEqual(len(windows), 3)
        self.assertEqual(windows[0]["used"], 4)
        self.assertEqual(windows[1]["windowSeconds"], 5 * 60 * 60)
        self.assertEqual(windows[2]["used"], 0)
        self.assertGreater(windows[2]["resetsAt"], int(time.time()))
        self.assertEqual(fallback_plan, "Kimi Ultra")
        self.assertEqual(plan, "Kimi Vivace")
        self.assertEqual(account, "fixture@example.invalid")
        self.assertEqual(credits["remaining"], 100)
        self.assertEqual(credits["total"], 200)
        self.assertEqual(credits["used"], 50)
        self.assertEqual(credits["limit"], 200)

    def test_malformed_payloads_are_provider_failures(self):
        malformed = fixture("malformed.json")
        for parser in (usage.parse_claude_usage, usage.parse_codex_rate_limits, usage.parse_kimi_usage):
            with self.subTest(parser=parser.__name__):
                with self.assertRaises(usage.ProviderFailure) as raised:
                    parser(malformed)
                self.assertEqual(raised.exception.kind, "malformed")

    def test_window_clamps_and_normalizes_epoch_milliseconds(self):
        row = usage.make_window("critical", "Critical", 130, 1_893_474_000_000, 300)
        self.assertEqual(row["used"], 100)
        self.assertEqual(row["remaining"], 0)
        self.assertEqual(row["resetsAt"], 1_893_474_000)


class FailureAndIsolationTests(unittest.TestCase):
    def test_optional_claude_metadata_cannot_discard_valid_quota(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {"accessToken": "synthetic"}}))
            for metadata in (b" " * (usage.MAX_LOCAL_JSON_BYTES + 1), b"\xff", b"[" * 2000 + b"0" + b"]" * 2000):
                with self.subTest(size=len(metadata)), mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": directory, "CLAUDE_CODE_OAUTH_TOKEN": ""}), \
                        mock.patch.object(usage.Path, "home", return_value=root), \
                        mock.patch.object(usage, "http_json", return_value=fixture("claude-usage.json")):
                    (root / ".claude.json").write_bytes(metadata)
                    result = usage.safe_fetch("claude", 1)
                    self.assertEqual(result["status"], "ok")
                    self.assertTrue(result["windows"])

    def test_unexpected_collector_errors_do_not_echo_private_input(self):
        with mock.patch.dict(usage.FETCHERS, {"claude": mock.Mock(side_effect=ValueError("synthetic-private-content"))}):
            result = usage.safe_fetch("claude", 1)
        self.assertEqual(result["status"], "error")
        self.assertNotIn("synthetic-private-content", json.dumps(result))

    def test_missing_and_expired_credentials(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            claude_dir = root / "claude"
            kimi_dir = root / "kimi"
            with mock.patch.dict(os.environ, {
                "CLAUDE_CONFIG_DIR": str(claude_dir),
                "CLAUDE_CODE_OAUTH_TOKEN": "",
                "KIMI_CODE_HOME": str(kimi_dir),
            }), mock.patch.object(usage.shutil, "which", return_value=None):
                self.assertEqual(usage.fetch_claude(1)["errorKind"], "no_credentials")
                self.assertEqual(usage.fetch_kimi(1)["errorKind"], "no_credentials")

                claude_dir.mkdir()
                (claude_dir / ".credentials.json").write_text(json.dumps({
                    "claudeAiOauth": {"accessToken": "secret", "expiresAt": 1}
                }))
                (kimi_dir / "credentials").mkdir(parents=True)
                (kimi_dir / "credentials" / "kimi-code.json").write_text(json.dumps({
                    "access_token": "secret", "expires_at": 1
                }))
                self.assertEqual(usage.fetch_claude(1)["errorKind"], "expired")
                self.assertEqual(usage.fetch_kimi(1)["errorKind"], "expired")

    def test_kimi_scoped_credentials_file_is_discovered(self):
        # Newer Kimi Code CLI revisions store one credentials file per OAuth
        # environment (kimi-code-env-<hash>.json) instead of kimi-code.json.
        with tempfile.TemporaryDirectory() as temporary:
            kimi_dir = Path(temporary)
            credentials_dir = kimi_dir / "credentials"
            credentials_dir.mkdir(parents=True)
            self.assertIsNone(usage.kimi_credentials_path(kimi_dir))
            scoped = credentials_dir / "kimi-code-env-abc123.json"
            scoped.write_text(json.dumps({"access_token": "secret", "expires_at": 1}))
            self.assertEqual(usage.kimi_credentials_path(kimi_dir), scoped)
            legacy = credentials_dir / "kimi-code.json"
            legacy.write_text(json.dumps({"access_token": "secret", "expires_at": 1}))
            self.assertEqual(usage.kimi_credentials_path(kimi_dir), legacy)

    def test_kimi_refresh_rotates_and_persists_tokens(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "kimi-code-env-abc123.json"
            path.write_text(json.dumps({
                "access_token": "old-access", "refresh_token": "old-refresh", "expires_at": 1
            }))
            body = json.dumps({
                "access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 900
            }).encode()

            class FakeResponse:
                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def read(self, *args):
                    return body

            requests = []

            def fake_urlopen(request, timeout=0):
                requests.append(request)
                return FakeResponse()

            with mock.patch.object(usage.urllib.request, "urlopen", fake_urlopen):
                updated = usage.kimi_refresh(
                    path, json.loads(path.read_text()), "https://auth.kimi.test", 1)

            self.assertIsNotNone(updated)
            self.assertEqual(updated["access_token"], "new-access")
            persisted = json.loads(path.read_text())
            self.assertEqual(persisted["refresh_token"], "new-refresh")
            self.assertGreater(persisted["expires_at"], int(time.time()))
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(len(requests), 1)
            request = requests[0]
            self.assertEqual(request.full_url, "https://auth.kimi.test/api/oauth/token")
            fields = urllib.parse.parse_qs(request.data.decode())
            self.assertEqual(fields["grant_type"], ["refresh_token"])
            self.assertEqual(fields["refresh_token"], ["old-refresh"])
            self.assertEqual(fields["client_id"], [usage.KIMI_CLIENT_ID])

    def test_kimi_refresh_failure_keeps_expired_state(self):
        with tempfile.TemporaryDirectory() as temporary:
            kimi_dir = Path(temporary)
            credentials_dir = kimi_dir / "credentials"
            credentials_dir.mkdir(parents=True)
            (credentials_dir / "kimi-code-env-abc123.json").write_text(json.dumps({
                "access_token": "old-access", "refresh_token": "old-refresh", "expires_at": 1
            }))

            def failing_urlopen(request, timeout=0):
                raise urllib.error.URLError("offline")

            with mock.patch.dict(os.environ, {"KIMI_CODE_HOME": str(kimi_dir)}), \
                    mock.patch.object(usage.urllib.request, "urlopen", failing_urlopen):
                self.assertEqual(usage.fetch_kimi(1)["errorKind"], "expired")


    def test_codex_cli_missing(self):
        with mock.patch.object(usage.shutil, "which", return_value=None):
            result = usage.fetch_codex(1)
        self.assertEqual(result["errorKind"], "cli_unavailable")
        self.assertEqual(result["authCommand"], "codex login")

    def codex_probe(self, responses, env=None):
        with mock.patch.object(usage, "runtime_environment", return_value=env or {}), \
                mock.patch.object(usage.shutil, "which", return_value="/fixture/codex"), \
                mock.patch.object(usage.subprocess, "Popen") as start, \
                mock.patch.object(usage, "CodexRpcStream"), \
                mock.patch.object(usage, "rpc_request", side_effect=responses) as rpc:
            result = usage.fetch_codex(1)
        return result, rpc, start

    def test_codex_checks_sign_in_before_requesting_subscription_limits(self):
        result, rpc, _ = self.codex_probe([{}, {"result": {"account": None}}])
        self.assertEqual(result["errorKind"], "no_credentials")
        self.assertEqual([call.args[2] for call in rpc.call_args_list], ["initialize", "account/read"])

    def test_codex_api_key_has_no_subscription_quota_and_is_not_an_rpc_error(self):
        result, rpc, _ = self.codex_probe([{}, {"result": {"account": {"type": "apiKey"}}}])
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["plan"], "API key")
        self.assertIn("ChatGPT", result["notice"])
        self.assertEqual(rpc.call_count, 2)

    def test_codex_probe_uses_saved_account_without_changing_parent_api_key(self):
        env = {"OPENAI_API_KEY": "fixture-api-key", "CODEX_HOME": "/fixture/codex-home", "PATH": "/fixture"}
        account = {"result": {"account": {"type": "chatgpt", "planType": "pro"}}}
        result, _, start = self.codex_probe([{}, account, {"result": fixture("codex-rate-limits.json")}], env.copy())
        self.assertEqual(result["status"], "ok")
        self.assertTrue(result["windows"])
        child_env = start.call_args.kwargs["env"]
        self.assertNotIn("OPENAI_API_KEY", child_env)
        self.assertEqual(child_env["CODEX_HOME"], "/fixture/codex-home")
        self.assertEqual(env["OPENAI_API_KEY"], "fixture-api-key")

    def test_codex_managed_sign_in_refreshes_once_after_authentication_failure(self):
        account = {"result": {"account": {"type": "chatgpt", "planType": "pro"}}}
        failure = usage.ProviderFailure("expired", "Saved sign-in expired")
        result, rpc, _ = self.codex_probe([{}, account, failure, account, {"result": fixture("codex-rate-limits.json")}])
        self.assertEqual(result["status"], "ok")
        self.assertEqual(rpc.call_args_list[3].args[2], "account/read")
        self.assertEqual(rpc.call_args_list[3].args[4], {"refreshToken": True})
        result, rpc, _ = self.codex_probe([{}, account, failure, account, failure])
        self.assertEqual(result["errorKind"], "expired")
        self.assertEqual(rpc.call_count, 5)

    def test_claude_oauth_environment_sign_in_needs_no_credentials_file(self):
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": directory, "CLAUDE_CODE_OAUTH_TOKEN": "fixture-oauth"}), \
                mock.patch.object(usage, "http_json", return_value=fixture("claude-usage.json")) as fetch:
            result = usage.fetch_claude(1)
        self.assertEqual(result["status"], "ok")
        self.assertTrue(result["windows"])
        self.assertEqual(fetch.call_args.args[1]["Authorization"], "Bearer fixture-oauth")
        self.assertNotIn("fixture-oauth", json.dumps(result))

    def test_claude_reads_tokens_refreshed_by_its_cli_status(self):
        with tempfile.TemporaryDirectory() as directory:
            credentials = Path(directory) / ".credentials.json"
            credentials.write_text(json.dumps({"claudeAiOauth": {"accessToken": "expired-fixture", "expiresAt": 1}}))
            def refreshed(*args, **kwargs):
                credentials.write_text(json.dumps({"claudeAiOauth": {"accessToken": "fresh-fixture", "expiresAt": int(time.time()) + 600}}))
            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": directory, "CLAUDE_CODE_OAUTH_TOKEN": ""}), \
                    mock.patch.object(usage.shutil, "which", return_value="/fixture/claude"), \
                    mock.patch.object(usage.subprocess, "run", side_effect=refreshed) as run, \
                    mock.patch.object(usage, "http_json", return_value=fixture("claude-usage.json")) as fetch:
                result = usage.fetch_claude(1)
            self.assertEqual(result["status"], "ok")
            self.assertEqual(run.call_args.args[0], ["/fixture/claude", "auth", "status"])
            self.assertEqual(fetch.call_args.args[1]["Authorization"], "Bearer fresh-fixture")

    def test_codex_rpc_sign_in_errors_name_the_fix(self):
        stream = usage.CodexRpcStream.__new__(usage.CodexRpcStream)
        for message, kind in (("Authentication required", "no_credentials"),
                              ("Request failed: 401 Unauthorized", "expired"),
                              ("Provider exploded", "rpc")):
            with self.subTest(message=message), \
                    mock.patch.object(stream, "read_line", return_value=json.dumps(
                        {"id": 3, "error": {"message": message}}).encode(), create=True):
                with self.assertRaises(usage.ProviderFailure) as raised:
                    stream.receive(3, "account/rateLimits/read", 1)
                self.assertEqual(raised.exception.kind, kind)

    def test_http_expiry_rate_limit_timeout_and_malformed(self):
        cases = [
            (urllib.error.HTTPError("https://example", 401, "unauthorized", {}, None), "expired"),
            (urllib.error.HTTPError("https://example", 429, "limited", {}, None), "rate_limited"),
            (TimeoutError("timed out"), "timeout"),
        ]
        for exception, kind in cases:
            try:
                with self.subTest(kind=kind), mock.patch.object(
                    usage.urllib.request.OpenerDirector, "open", side_effect=exception
                ):
                    with self.assertRaises(usage.ProviderFailure) as raised:
                        usage.http_json("https://example", {}, 1)
                    self.assertEqual(raised.exception.kind, kind)
            finally:
                close = getattr(exception, "close", None)
                if close is not None:
                    close()

        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = b"not-json"
        with mock.patch.object(usage.urllib.request.OpenerDirector, "open", return_value=response):
            with self.assertRaises(usage.ProviderFailure) as raised:
                usage.http_json("https://example", {}, 1)
        self.assertEqual(raised.exception.kind, "malformed")

    def test_http_response_body_is_bounded_before_json_parsing(self):
        response = mock.MagicMock()
        reader = response.__enter__.return_value.read
        reader.return_value = b"x" * (usage.MAX_HTTP_RESPONSE_BYTES + 1)
        with mock.patch.object(usage.urllib.request.OpenerDirector, "open", return_value=response):
            with self.assertRaises(usage.ProviderFailure) as raised:
                usage.http_json("https://example", {}, 1)
        self.assertEqual(raised.exception.kind, "malformed")
        reader.assert_called_once_with(usage.MAX_HTTP_RESPONSE_BYTES + 1)

    def test_codex_rpc_rejects_an_oversized_unterminated_line(self):
        read_fd, write_fd = os.pipe()
        os.write(write_fd, b"x" * 33)
        os.close(write_fd)

        class PipeProcess:
            stdin = io.BytesIO()
            stdout = os.fdopen(read_fd, "rb", buffering=0)

            @staticmethod
            def poll():
                return None

        process = PipeProcess()
        try:
            stream = usage.CodexRpcStream(process, max_line_bytes=32)
            with self.assertRaises(usage.ProviderFailure) as raised:
                stream.receive(1, "test/read", 1)
        finally:
            process.stdout.close()
        self.assertEqual(raised.exception.kind, "malformed")

    def test_codex_rpc_skips_notifications_and_returns_bounded_response(self):
        read_fd, write_fd = os.pipe()
        os.write(
            write_fd,
            b'{"method":"account/updated"}\n'
            b'{"id":7,"result":{"ok":true}}\n',
        )
        os.close(write_fd)

        class PipeProcess:
            stdin = io.BytesIO()
            stdout = os.fdopen(read_fd, "rb", buffering=0)

            @staticmethod
            def poll():
                return None

        process = PipeProcess()
        try:
            stream = usage.CodexRpcStream(process, max_line_bytes=128)
            response = stream.receive(7, "test/read", 1)
        finally:
            process.stdout.close()
        self.assertTrue(response["result"]["ok"])

    def test_local_json_input_is_bounded(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "oversized.json"
            path.write_bytes(b"{}" + b" " * 31)
            with self.assertRaises(ValueError):
                usage.read_json(path, max_bytes=32)

    def test_one_provider_failure_does_not_suppress_others(self):
        def failed(_timeout):
            raise RuntimeError("collector exploded")

        def valid(provider_id):
            return lambda _timeout: usage.base_provider(provider_id)

        replacements = {
            "claude": valid("claude"),
            "codex": failed,
            "kimi": valid("kimi"),
        }
        with mock.patch.dict(usage.FETCHERS, replacements, clear=True):
            providers = usage.collect_providers(["claude", "codex", "kimi"], 1)
        self.assertEqual([row["id"] for row in providers], ["claude", "codex", "kimi"])
        self.assertEqual([row["status"] for row in providers], ["ok", "error", "ok"])
        self.assertEqual(providers[1]["errorKind"], "internal")

    def test_single_available_provider_is_a_complete_result(self):
        with mock.patch.dict(
            usage.FETCHERS, {"kimi": lambda _timeout: usage.base_provider("kimi")}, clear=False
        ):
            providers = usage.collect_providers(["kimi"], 1)
        self.assertEqual(len(providers), 1)
        self.assertEqual(providers[0]["id"], "kimi")
        self.assertEqual(providers[0]["status"], "ok")

    def test_invalid_normalized_result_is_isolated(self):
        with mock.patch.dict(usage.FETCHERS, {"claude": lambda _timeout: []}, clear=False):
            result = usage.safe_fetch("claude", 1)
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["errorKind"], "internal")

    def test_error_scrubbing_never_echoes_tokens(self):
        message = usage.clean_message(
            'Authorization: Bearer abc.def.ghi access_token=supersecret '
            'refresh_token: alsosecret {"apiKey": "json-secret"}'
        )
        self.assertNotIn("abc.def.ghi", message)
        self.assertNotIn("supersecret", message)
        self.assertNotIn("alsosecret", message)
        self.assertNotIn("json-secret", message)

    def test_error_scrubbing_covers_generic_credential_names(self):
        samples = {
            "password=hunter2": "hunter2",
            "token=abc123": "abc123",
            "client_secret=shh-1": "shh-1",
            "secret: shh-2": "shh-2",
            "X-Api-Key: header-key": "header-key",
            '{"session_id": "sess-1"}': "sess-1",
            "Authorization: Basic dXNlcjpwYXNz": "dXNlcjpwYXNz",
            "GET https://bob:url-pass@example.com/v0": "url-pass",
            "clientSecret: camel-1": "camel-1",
            '{"refreshToken": "camel-2"}': "camel-2",
            "upstream said sk-ant-api03-abcdefghijklmnopqrstuv": "abcdefghijklmnopqrstuv",
            "bad token ghp_abcdefghijklmnopqrstuvwxyz0123": "ghp_abcdefghijklmnopqrstuvwxyz0123",
            "jwt eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2Q": "SflKxwRJSMeKKF2Q",
        }
        for raw, secret in samples.items():
            with self.subTest(raw=raw):
                self.assertNotIn(secret, usage.clean_message(raw))
        # Ordinary wording is left readable.
        self.assertEqual(usage.clean_message("Proxy key file must be private; monkey: 5"),
                         "Proxy key file must be private; monkey: 5")


class HistoryAndContractTests(unittest.TestCase):
    def test_history_tracks_the_binding_window_instead_of_an_idle_shorter_scope(self):
        provider = usage.base_provider("codex")
        provider["windows"] = [
            usage.make_window("codex-primary", "Weekly limit", 40, None, 604_800),
            usage.make_window("spark-primary", "Spark · 5 hour limit", 0, None, 18_000),
            usage.make_window("spark-secondary", "Spark · Weekly limit", 0, None, 604_800),
        ]
        self.assertEqual(usage.dynamic_window_used(provider), 40)

    def test_history_persists_is_bounded_and_survives_bad_rows(self):
        with tempfile.TemporaryDirectory() as temporary:
            state_dir = Path(temporary)
            state_dir.chmod(0o755)
            now = 2_000_000_000
            provider = usage.base_provider("claude")
            provider["windows"] = [usage.make_window("session", "5 hour limit", 30, now + 300, 18_000)]
            usage.update_and_attach_history([provider], state_dir, now - 3600)
            provider["windows"][0] = usage.make_window("session", "5 hour limit", 95, now + 300, 18_000)
            usage.update_and_attach_history([provider], state_dir, now)

            history_file = state_dir / "history.json"
            self.assertTrue(history_file.is_file())
            self.assertEqual(state_dir.stat().st_mode & 0o777, 0o700)
            self.assertEqual(history_file.stat().st_mode & 0o777, 0o600)
            saved = json.loads(history_file.read_text())
            self.assertEqual(len(saved["providers"]["claude"]), 2)
            self.assertEqual(len(provider["history"]["h24"]), 24)
            self.assertEqual(len(provider["history"]["d7"]), 7)
            self.assertEqual(provider["history"]["h24"][-1], 95)

            history_file.write_text('{"schemaVersion":1,"providers":{"claude":[null,["bad",20],[1,999]]}}')
            recovered = usage.load_history(history_file)
            self.assertEqual(recovered["providers"]["claude"], [[1, 100]])

    def test_no_successful_sample_means_no_history_chart(self):
        provider = usage.error_provider("kimi", "timeout", "timed out")
        with tempfile.TemporaryDirectory() as temporary:
            usage.update_and_attach_history([provider], Path(temporary), 2_000_000_000)
        self.assertEqual(provider["history"], {"h24": [], "d7": []})

    def test_provider_filter_order_and_empty_selection(self):
        self.assertEqual(usage.parse_provider_ids("kimi,claude,unknown"), ["claude", "kimi"])
        self.assertEqual(usage.parse_provider_ids(""), [])

    def test_cli_emits_versioned_provider_neutral_contract(self):
        with tempfile.TemporaryDirectory() as temporary:
            result = subprocess.run(
                [sys.executable, str(BACKEND), "--providers", "", "--state-dir", temporary],
                check=True,
                text=True,
                capture_output=True,
                timeout=10,
            )
        payload = json.loads(result.stdout)
        self.assertEqual(payload["schemaVersion"], 1)
        self.assertEqual(payload["providers"], [])
        self.assertEqual(result.stderr, "")


if __name__ == "__main__":
    unittest.main()
