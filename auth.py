"""
Signed-in users (phase 18). The web app signs people in with Supabase Auth (GitHub only for
now); every request then carries the Supabase access token as `Authorization: Bearer <token>`.

The token is checked here, on our server, on every request:
  - signature: ES256 only, against the project's public signing keys (the JWKS address),
    fetched once and cached (re-fetched when a token names a key id we do not have yet);
    the legacy shared JWT secret is never used, so an HS256 token is refused;
  - expiry (`exp`, 30 s leeway), audience `authenticated`, issuer `<project>/auth/v1`;
  - role `authenticated`, not anonymous, and the sign-in provider is on ALLOWED_PROVIDERS
    (default `github`), so a provider switched on by mistake in Supabase still cannot get in.

Nothing about the user is stored by this module and the token is never logged.
"""

import os
import threading
import uuid
from urllib.parse import urlparse

import jwt

ALGORITHM   = "ES256"
AUDIENCE    = "authenticated"
LEEWAY_S    = 30
JWKS_TTL_S  = 3600


class AuthError(Exception):
    """The token is missing or not acceptable. The message is safe to return to the client."""


def project_url():
    """https://<ref>.supabase.co: SUPABASE_URL if set, else derived from the pooler user name
    in DATABASE_URL (`postgres.<ref>`). Neither is a secret; only the host is used."""
    url = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
    if url:
        return url
    user = urlparse(os.environ.get("DATABASE_URL", "")).username or ""
    ref = user.split(".", 1)[1] if "." in user else ""
    return f"https://{ref}.supabase.co" if ref else ""


def allowed_providers():
    return {p.strip() for p in os.environ.get("ALLOWED_PROVIDERS", "github").split(",") if p.strip()}


_jwks_lock   = threading.Lock()
_jwks_client = None


def _client():
    global _jwks_client
    with _jwks_lock:
        if _jwks_client is None:
            base = project_url()
            if not base:
                raise AuthError("Sign-in is not configured on this server.")
            _jwks_client = jwt.PyJWKClient(f"{base}/auth/v1/.well-known/jwks.json",
                                           cache_jwk_set=True, lifespan=JWKS_TTL_S, timeout=10)
        return _jwks_client


def signing_key(token):
    """The public key named by the token's `kid` (tests replace this function)."""
    try:
        return _client().get_signing_key_from_jwt(token).key
    except jwt.PyJWKClientError as e:
        raise AuthError("Unknown signing key.") from e


class User:
    __slots__ = ("id", "provider")

    def __init__(self, id, provider):
        self.id, self.provider = id, provider


def verify(token):
    """User for a valid access token; AuthError otherwise."""
    if not token or token.count(".") != 2 or len(token) > 8192:
        raise AuthError("Missing or malformed token.")
    try:
        header = jwt.get_unverified_header(token)
    except jwt.InvalidTokenError as e:
        raise AuthError("Malformed token.") from e
    if header.get("alg") != ALGORITHM:          # no HS256 (legacy secret), no "none"
        raise AuthError("Unsupported token type.")
    key = signing_key(token)
    base = project_url()
    try:
        claims = jwt.decode(token, key, algorithms=[ALGORITHM], audience=AUDIENCE, issuer=f"{base}/auth/v1",
                            leeway=LEEWAY_S, options={"require": ["exp", "iat", "sub", "aud", "iss"]})
    except jwt.ExpiredSignatureError as e:
        raise AuthError("Session expired. Sign in again.") from e
    except jwt.InvalidTokenError as e:
        raise AuthError("Invalid token.") from e
    if claims.get("role") != "authenticated" or claims.get("is_anonymous"):
        raise AuthError("Not a signed-in user.")
    provider = (claims.get("app_metadata") or {}).get("provider")
    if provider not in allowed_providers():
        raise AuthError("This sign-in method is not accepted.")
    try:
        user_id = str(uuid.UUID(str(claims["sub"])))
    except ValueError as e:
        raise AuthError("Invalid token.") from e
    return User(user_id, provider)


def from_header(authorization):
    """User from an `Authorization: Bearer <token>` header value; AuthError otherwise."""
    if not authorization or not authorization.startswith("Bearer "):
        raise AuthError("Sign in first.")
    return verify(authorization[len("Bearer "):].strip())
