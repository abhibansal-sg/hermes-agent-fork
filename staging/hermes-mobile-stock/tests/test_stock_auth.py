"""Behavioral tests using synthetic tokens and temporary homes only."""
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch
from fastapi import Request
from hermes_cli.dashboard_auth import (
    ProviderError, TokenPrincipal, assert_protocol_compliance,
    clear_providers, register_provider,
)
from hermes_cli.dashboard_auth.token_auth import authenticate_token
from hermes_constants import get_hermes_home

package = types.ModuleType("mobile_port_test")
package.__path__ = [str(Path(__file__).resolve().parent.parent / "plugin")]
sys.modules[package.__name__] = package
from mobile_port_test import device_tokens
from mobile_port_test.stock_auth import MobileDeviceProvider, require_device_scope

class MobileAuthTests(unittest.TestCase):
    def setUp(self):
        clear_providers()
        self.addCleanup(clear_providers)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.a = MobileDeviceProvider(Path(self.temp.name) / "a")
        self.b = MobileDeviceProvider(Path(self.temp.name) / "b")
        self.a.home.mkdir()
        self.b.home.mkdir()
        with self.a.home_scope():
            issued = device_tokens.issue("synthetic-test-device")
        self.token, self.device_id = issued["token"], issued["device_id"]

    def test_provider_contract(self):
        assert_protocol_compliance(MobileDeviceProvider)
        self.assertFalse(self.a.supports_session)

    def test_owned_scopes(self):
        principal = self.a.verify_token(token=self.token)
        self.assertEqual(principal.principal, self.device_id)
        self.assertTrue(require_device_scope(principal, provider=self.a, scope="chat"))
        self.assertTrue(require_device_scope(principal, provider=self.a, scope="approve"))
        self.assertFalse(require_device_scope(principal, provider=self.a, scope="admin"))

    def test_foreign_profile(self):
        self.assertIsNone(self.b.verify_token(token=self.token))

    def test_restores_ambient_profile(self):
        before = get_hermes_home()
        with self.b.home_scope():
            self.assertIsNotNone(self.a.verify_token(token=self.token))
            self.assertEqual(get_hermes_home().resolve(), self.b.home)
        self.assertEqual(get_hermes_home(), before)

    def test_revoked_token(self):
        with self.a.home_scope():
            self.assertTrue(device_tokens.revoke(self.device_id))
        self.assertIsNone(self.a.verify_token(token=self.token))

    def test_invalid_input(self):
        for value in ("", "invalid-synthetic-token", "x" * 4097, None):
            self.assertIsNone(self.a.verify_token(token=value))

    def test_no_implicit_owner_scope(self):
        for principal in (None, TokenPrincipal("device", self.a.name),
                          TokenPrincipal("owner", "other", ("approve",))):
            self.assertFalse(require_device_scope(principal, provider=self.a, scope="approve"))

    def test_malformed_scopes(self):
        for scopes in (None, "approve", ["admin"], [None]):
            with patch.object(device_tokens, "match", return_value={
                "device_id": self.device_id, "scopes": scopes
            }):
                self.assertIsNone(self.a.verify_token(token=self.token))

    def test_not_interactive(self):
        self.assertIsNone(self.a.verify_session(access_token=self.token))
        self.assertFalse(self.a.issued_to_native_app(token=self.token))

    def test_private_hashed_storage(self):
        path = self.a.home / "device_tokens.json"
        self.assertNotIn(self.token, path.read_text())
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_foreign_profile_principal_has_no_scope(self):
        principal = self.a.verify_token(token=self.token)
        self.assertNotEqual(self.a.name, self.b.name)
        self.assertFalse(require_device_scope(principal, provider=self.b, scope="chat"))

    def test_same_home_alias_has_same_provider_identity(self):
        alias = Path(self.temp.name) / "alias"
        alias.symlink_to(self.a.home, target_is_directory=True)
        self.assertEqual(MobileDeviceProvider(alias).name, self.a.name)

    def test_explicit_restricted_scopes_are_preserved(self):
        with self.a.home_scope():
            registry = device_tokens._load()
            registry[self.device_id]["scopes"] = ["chat"]
            self.assertTrue(device_tokens._save(registry))
        principal = self.a.verify_token(token=self.token)
        self.assertTrue(require_device_scope(principal, provider=self.a, scope="chat"))
        self.assertFalse(require_device_scope(principal, provider=self.a, scope="approve"))

    def test_missing_scopes_grant_nothing(self):
        with self.a.home_scope():
            registry = device_tokens._load()
            registry[self.device_id].pop("scopes")
            self.assertTrue(device_tokens._save(registry))
        principal = self.a.verify_token(token=self.token)
        self.assertEqual(principal.scopes, ())
        self.assertFalse(require_device_scope(principal, provider=self.a, scope="approve"))

    def test_missing_registry_rejects_token(self):
        (self.a.home / "device_tokens.json").unlink()
        self.assertIsNone(self.a.verify_token(token=self.token))

    def test_corrupt_registry_rejects_token(self):
        (self.a.home / "device_tokens.json").write_text("{invalid")
        self.assertIsNone(self.a.verify_token(token=self.token))

    def test_registry_error_restores_profile_and_has_safe_message(self):
        before = get_hermes_home()
        with patch.object(device_tokens, "match", side_effect=OSError("private detail")):
            with self.assertRaises(ProviderError) as raised:
                self.a.verify_token(token=self.token)
        self.assertEqual(str(raised.exception), "Mobile device registry unavailable")
        self.assertEqual(get_hermes_home(), before)

    def test_failed_revoke_persistence_still_denies_in_process(self):
        with self.a.home_scope(), patch.object(device_tokens, "_save", return_value=False):
            with self.assertRaises(device_tokens.DeviceRegistryError):
                device_tokens.revoke(self.device_id)
        self.assertIsNone(self.a.verify_token(token=self.token))

    def test_stock_authenticator_respects_provider_scope(self):
        register_provider(self.a, scope=str(self.a.home))
        request = Request({
            "type": "http", "method": "GET", "path": "/synthetic-test",
            "headers": [(b"authorization", ("Bearer " + self.token).encode())],
            "query_string": b"",
        })
        with self.a.home_scope():
            principal, unavailable = authenticate_token(request)
        self.assertEqual(principal.principal, self.device_id)
        self.assertIsNone(unavailable)
        with self.b.home_scope():
            self.assertEqual(authenticate_token(request), (None, None))

    def test_stock_authenticator_reports_outage_without_accepting(self):
        register_provider(self.a, scope=str(self.a.home))
        request = Request({
            "type": "http", "method": "GET", "path": "/synthetic-test",
            "headers": [(b"authorization", ("Bearer " + self.token).encode())],
            "query_string": b"",
        })
        with self.a.home_scope(), patch.object(
            device_tokens, "match", side_effect=OSError("private detail")
        ):
            principal, unavailable = authenticate_token(request)
        self.assertIsNone(principal)
        self.assertEqual(unavailable, self.a.name)
