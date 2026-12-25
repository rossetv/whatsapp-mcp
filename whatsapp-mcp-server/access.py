"""The server's own check of the Cloudflare Access pass that comes with each HTTP request."""

import asyncio
import logging
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path

import jwt
from jwt import PyJWKClient

logger = logging.getLogger(__name__)

SETTINGS = ("WHATSAPP_ACCESS_TEAM", "WHATSAPP_ACCESS_AUDIENCE", "WHATSAPP_ACCESS_OWNERS_FILE")
KEYS_TTL = 3600
REFETCH_AFTER = 60  # without a limit, every token with a made-up key id would cost a call to Cloudflare


class AccessCheck:
    def __init__(
        self,
        team: str,
        audience: str,
        owners_file: str,
        *,
        certs_url: str | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.issuer = f"https://{team}"
        self.audience = audience
        self.owners_file = Path(owners_file)
        # urllib underneath, so the fetch goes through HTTPS_PROXY.
        self._client = PyJWKClient(
            certs_url or f"{self.issuer}/cdn-cgi/access/certs", cache_keys=False, cache_jwk_set=False, timeout=5
        )
        self._clock = clock
        self._keys: dict[str, object] = {}
        self._fetched: float | None = None
        self._lock = threading.Lock()

    def _key(self, token: str) -> object:
        kid = jwt.get_unverified_header(token).get("kid")
        with self._lock:
            now = self._clock()
            if self._fetched is not None and now - self._fetched >= KEYS_TTL:
                self._keys = {}
            if kid not in self._keys and (self._fetched is None or now - self._fetched >= REFETCH_AFTER):
                # A failed fetch raises here and leaves the keys already held in use.
                self._keys = {key.key_id: key.key for key in self._client.get_signing_keys()}
                self._fetched = now
            if kid not in self._keys:
                raise LookupError("no key for the token's key id")
            return self._keys[kid]

    def _owners(self) -> set[str]:
        lines = self.owners_file.read_text(encoding="utf-8").splitlines()
        return {line.strip().lower() for line in lines if line.strip()}

    def __call__(self, token: str) -> bool:
        """Whether the token is a good pass. Blocks while it fetches keys, and never raises."""
        if not token:
            logger.warning("Access check refused a request: no pass")
            return False
        try:
            claims = jwt.decode(
                token,
                self._key(token),
                algorithms=["RS256"],
                issuer=self.issuer,
                audience=self.audience,
                leeway=60,
                options={"require": ["exp", "iss", "aud"]},
            )
            if str(claims.get("email", "")).lower() not in self._owners():
                logger.warning("Access check refused a request: not an owner")
                return False
        except (jwt.PyJWKClientError, OSError) as error:
            logger.warning("Access check refused a request: %s: %s", type(error).__name__, error)
            return False
        except Exception as error:
            # Only the type: the message can quote what the caller sent.
            logger.warning("Access check refused a request: %s", type(error).__name__)
            return False
        return True


def from_env(env: Mapping[str, str]) -> AccessCheck | None:
    """The check that the settings ask for, or None when none is there.

    Raises ValueError when one is there and not all three hold a value.
    """
    if not any(name in env for name in SETTINGS):
        return None
    values = [env.get(name, "").strip() for name in SETTINGS]
    if missing := [name for name, value in zip(SETTINGS, values) if not value]:
        raise ValueError(
            f"The Access check is half set: {', '.join(missing)} missing or blank. "
            "Give all three a value, or leave all three out."
        )
    if "/" in values[0]:
        raise ValueError(f"Invalid {SETTINGS[0]}={values[0]!r}; it must be a host name, such as team.example.com")
    return AccessCheck(*values)


def guarded(app, check: AccessCheck):
    """Wrap an ASGI app so that only requests with a good pass reach it."""

    async def asgi(scope, receive, send):
        if scope["type"] == "lifespan":
            return await app(scope, receive, send)
        if scope["type"] != "http":
            return await send({"type": "websocket.close"})
        token = dict(scope["headers"]).get(b"cf-access-jwt-assertion", b"").decode("latin-1")
        if not await asyncio.to_thread(check, token):
            body = b"Unauthorized"
            headers = [(b"content-type", b"text/plain"), (b"content-length", str(len(body)).encode())]
            await send({"type": "http.response.start", "status": 401, "headers": headers})
            return await send({"type": "http.response.body", "body": body})
        await app(scope, receive, send)

    return asgi
