"""Profile-bound token verification; never grants interactive owner authority."""
from contextlib import contextmanager
import hashlib
from pathlib import Path
from hermes_cli.dashboard_auth import DashboardAuthProvider, ProviderError, TokenPrincipal
from hermes_constants import reset_hermes_home_override, set_hermes_home_override
from . import device_tokens

class MobileDeviceProvider(DashboardAuthProvider):
    name = "hermes-mobile-device"
    display_name = "Hermes Mobile device"
    supports_token = True
    supports_session = False
    interactive_login = False
    single_account = True

    def __init__(self, home):
        self.home = Path(home).resolve()
        self.name = "hermes-mobile-device-" + hashlib.sha256(
            str(self.home).encode()
        ).hexdigest()[:16]

    @contextmanager
    def home_scope(self):
        token = set_hermes_home_override(str(self.home))
        try:
            yield
        finally:
            reset_hermes_home_override(token)

    def verify_token(self, *, token):
        if not isinstance(token, str) or not token or len(token) > 512:
            return None
        try:
            with self.home_scope():
                identity = device_tokens.match(token)
        except (OSError, device_tokens.DeviceRegistryError):
            raise ProviderError("Mobile device registry unavailable") from None
        if not isinstance(identity, dict):
            return None
        device_id, scopes = identity.get("device_id"), identity.get("scopes")
        if not isinstance(device_id, str) or not device_id:
            return None
        if not isinstance(scopes, list) or any(
            not isinstance(scope, str) or scope not in {"chat", "approve"}
            for scope in scopes
        ):
            return None
        return TokenPrincipal(device_id, self.name, tuple(sorted(set(scopes))))

    def issued_to_native_app(self, *, token):
        return False

    def start_login(self, *, redirect_uri):
        raise NotImplementedError("Device credentials have no browser login")

    def complete_login(self, **kwargs):
        raise NotImplementedError("Device credentials have no browser login")

    def verify_session(self, *, access_token):
        return None

    def refresh_session(self, *, refresh_token):
        raise NotImplementedError("Device credentials are not refreshable sessions")

    def revoke_session(self, *, refresh_token):
        return None


def require_device_scope(principal, *, provider, scope):
    return (isinstance(principal, TokenPrincipal)
            and isinstance(provider, MobileDeviceProvider)
            and principal.provider == provider.name
            and bool(principal.principal) and scope in principal.scopes)
