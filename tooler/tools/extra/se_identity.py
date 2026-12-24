"""Identity and secret helpers: JWT decoding, UUID/ULID generation and inspection, password strength.

* ``JWT_Decoder_Tool`` decodes a JSON Web Token locally (standard library only). It never sends the token anywhere.
  It verifies HS256/384/512 signatures when given the shared secret; RSA/ECDSA/EdDSA tokens need the issuer's public
  key, which this tool does not fetch. JWE (encrypted) tokens are recognised but not decrypted.
* ``UUID_Tool`` generates UUID versions 1, 3, 4, 5, 6 and 7 (v7 per RFC 9562, monotonic within a call) and ULIDs,
  and inspects UUIDs/ULIDs (version, variant, embedded timestamps). Local only.
* ``Password_Strength_Tool`` estimates password strength locally with a zxcvbn-style pattern matcher (embedded lists of
  common passwords, English words and first names; sequences, repeats, keyboard walks, years, dates, leetspeak). With
  ``check_breaches=True`` it asks Have I Been Pwned's Pwned Passwords range API (no key needed) using k-anonymity:
  only the first 5 hex characters of the password's SHA-1 hash are sent, with response padding on. The password itself
  is never returned (only a masked form).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import math
import re
import secrets
import time
import uuid
from datetime import datetime, timezone
from itertools import product
from typing import Any, Dict, List, Optional, Tuple

from ..base import BaseTool
from ._common import ToolError, clip, error_result, http_get

TOKEN_WARNING = ("Treat tokens as credentials: a live production token pasted into any tool (this one included) can "
                 "leak access. Prefer expired or test tokens, and revoke any live token you have exposed.")


# =========================================================================== #
# Shared helpers
# =========================================================================== #
def _iso(seconds: Optional[float]) -> Optional[str]:
    """A Unix time in seconds as an ISO 8601 UTC string, or None when it is out of range."""
    if seconds is None:
        return None
    try:
        moment = datetime.fromtimestamp(float(seconds), tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    text = moment.isoformat(timespec="milliseconds" if float(seconds) % 1 else "seconds")
    return text.replace("+00:00", "Z")


def _parse_time(value: Any) -> float:
    """``value`` (empty: now; Unix seconds as number or string; ISO 8601) as Unix seconds."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return time.time()
    if isinstance(value, bool):
        raise ValueError("a boolean is not a time")
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    try:
        return float(text)
    except ValueError:
        pass
    if text.lower() == "now":
        return time.time()
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        raise ValueError(f"'{clip(text, 40)}' is not a Unix time or an ISO 8601 date") from None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def _to_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "y", "on")
    return bool(value)


def _to_int(value: Any, default: int, low: int, high: int) -> int:
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    try:
        number = int(float(str(value).strip()))
    except (TypeError, ValueError):
        raise ValueError(f"'{clip(value, 30)}' is not a number") from None
    return max(low, min(number, high))


def _compact(value: Any, max_str: int = 300, max_items: int = 25, depth: int = 0) -> Any:
    """``value`` with long strings clipped and long lists/dicts shortened, for compact results."""
    if isinstance(value, str):
        return clip(value, max_str)
    if depth > 6:
        return clip(json.dumps(value, default=str), max_str)
    if isinstance(value, list):
        items = [_compact(v, max_str, max_items, depth + 1) for v in value[:max_items]]
        if len(value) > max_items:
            items.append(f"… {len(value) - max_items} more")
        return items
    if isinstance(value, dict):
        out: Dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= max_items * 2:
                out["…"] = f"{len(value) - index} more keys"
                break
            out[str(key)[:100]] = _compact(item, max_str, max_items, depth + 1)
        return out
    return value


# =========================================================================== #
# JWT
# =========================================================================== #
MAX_TOKEN_CHARS = 16_000
_B64_SEGMENT = re.compile(r"^[A-Za-z0-9_\-+/]*={0,2}$")
_HMAC_DIGESTS = {"HS256": hashlib.sha256, "HS384": hashlib.sha384, "HS512": hashlib.sha512}
_SHA_BITS = {"256": "SHA-256", "384": "SHA-384", "512": "SHA-512"}

JWE_KEY_ALGS = {
    "RSA1_5": "RSA PKCS#1 v1.5 key encryption (deprecated: vulnerable to padding-oracle attacks).",
    "RSA-OAEP": "RSA-OAEP key encryption (SHA-1).",
    "RSA-OAEP-256": "RSA-OAEP key encryption with SHA-256.",
    "A128KW": "AES-128 key wrap with a shared key.",
    "A192KW": "AES-192 key wrap with a shared key.",
    "A256KW": "AES-256 key wrap with a shared key.",
    "dir": "Direct encryption with a shared symmetric key.",
    "ECDH-ES": "Elliptic-curve Diffie-Hellman ephemeral-static key agreement.",
    "ECDH-ES+A128KW": "ECDH-ES with AES-128 key wrap.",
    "ECDH-ES+A192KW": "ECDH-ES with AES-192 key wrap.",
    "ECDH-ES+A256KW": "ECDH-ES with AES-256 key wrap.",
    "A128GCMKW": "AES-128-GCM key wrap.",
    "A192GCMKW": "AES-192-GCM key wrap.",
    "A256GCMKW": "AES-256-GCM key wrap.",
    "PBES2-HS256+A128KW": "Password-based key wrap (PBES2, HMAC-SHA-256, AES-128).",
    "PBES2-HS384+A192KW": "Password-based key wrap (PBES2, HMAC-SHA-384, AES-192).",
    "PBES2-HS512+A256KW": "Password-based key wrap (PBES2, HMAC-SHA-512, AES-256).",
}
JWE_ENCS = {
    "A128CBC-HS256": "AES-128-CBC with HMAC-SHA-256", "A192CBC-HS384": "AES-192-CBC with HMAC-SHA-384",
    "A256CBC-HS512": "AES-256-CBC with HMAC-SHA-512", "A128GCM": "AES-128-GCM", "A192GCM": "AES-192-GCM",
    "A256GCM": "AES-256-GCM",
}

REGISTERED_CLAIMS = {
    "iss": "Issuer: who created and signed the token.",
    "sub": "Subject: the principal the token is about (usually a user or client id).",
    "aud": "Audience: the recipients the token is meant for; a service must reject tokens not addressed to it.",
    "exp": "Expiration time: the token must not be accepted on or after this time.",
    "nbf": "Not before: the token must not be accepted before this time.",
    "iat": "Issued at: when the token was issued.",
    "jti": "JWT ID: a unique id for this token, used to detect replay or to revoke it.",
}
OTHER_CLAIMS = {
    "scope": "OAuth scopes granted (space-separated).", "scp": "OAuth scopes granted.",
    "azp": "Authorized party: the client the token was issued to.", "client_id": "OAuth client the token was issued to.",
    "nonce": "OpenID Connect nonce that binds an ID token to a login request.",
    "auth_time": "When the user authenticated (Unix seconds).", "amr": "Authentication methods used (e.g. pwd, mfa).",
    "acr": "Authentication context class (assurance level).", "sid": "Session id.",
    "email": "User's email address.", "email_verified": "Whether the email was verified.", "name": "User's name.",
    "preferred_username": "User's login name.", "upn": "User principal name (Microsoft).",
    "roles": "Roles granted.", "groups": "Groups the user belongs to.", "tid": "Tenant id (Microsoft Entra).",
    "oid": "Object id of the user (Microsoft Entra).", "cnf": "Confirmation key (proof-of-possession).",
    "act": "Actor in a delegation (token exchange).", "at_hash": "Hash of the access token (OpenID Connect).",
    "c_hash": "Hash of the authorization code (OpenID Connect).", "typ": "Token type used by some issuers.",
    "realm_access": "Keycloak realm roles.", "resource_access": "Keycloak client roles.",
}
_SENSITIVE_CLAIM = re.compile(r"pass(word)?|pwd|secret|ssn|social.?security|credit.?card|card.?number|cvv|pin\b|"
                              r"private.?key|api.?key", re.I)


def _b64url_decode(segment: str) -> bytes:
    segment = segment.strip()
    if not _B64_SEGMENT.match(segment):
        raise ValueError("contains characters that are not base64url")
    segment = segment.rstrip("=").replace("+", "-").replace("/", "_")
    if len(segment) % 4 == 1:
        raise ValueError("has an impossible base64 length")
    try:
        return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))
    except (binascii.Error, ValueError):
        raise ValueError("is not valid base64url") from None


def _decode_json_segment(segment: str, label: str) -> Any:
    try:
        raw = _b64url_decode(segment)
    except ValueError as exc:
        raise ToolError(f"The {label} segment {exc}.") from None
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ToolError(f"The {label} segment is base64url but not JSON, so this is not a JWT.") from None


def _clean_token(token: Any) -> str:
    text = str(token or "").strip().strip("'\"` ")
    text = re.sub(r"^(authorization\s*:\s*)?(bearer\s+)?", "", text, flags=re.I).strip().strip("'\"` ")
    return re.sub(r"\s+", "", text)


def _algorithm_info(alg: Any) -> Dict[str, Any]:
    if alg is None:
        return {"alg": None, "family": "missing", "note": "The header has no 'alg'; the token cannot be verified."}
    name = str(alg)
    if name.lower() == "none":
        return {"alg": name, "family": "none", "symmetric": None,
                "note": "Unsecured JWT: no signature at all. Anyone can create or change such a token."}
    match = re.fullmatch(r"(HS|RS|PS|ES)(256|384|512)", name)
    if match:
        family, bits = match.groups()
        sha = _SHA_BITS[bits]
        if family == "HS":
            return {"alg": name, "family": "HMAC", "symmetric": True,
                    "note": f"HMAC with {sha} (symmetric): the same shared secret signs and verifies, so every "
                            "verifier can also mint tokens. Give 'secret' to verify it here."}
        if family == "RS":
            return {"alg": name, "family": "RSA", "symmetric": False,
                    "note": f"RSA PKCS#1 v1.5 signature with {sha} (asymmetric): verify with the issuer's public key "
                            "(usually from its JWKS endpoint)."}
        if family == "PS":
            return {"alg": name, "family": "RSA-PSS", "symmetric": False,
                    "note": f"RSA-PSS signature with {sha} (asymmetric): verify with the issuer's public key."}
        curve = {"256": "P-256", "384": "P-384", "512": "P-521"}[bits]
        return {"alg": name, "family": "ECDSA", "symmetric": False,
                "note": f"ECDSA on {curve} with {sha} (asymmetric): verify with the issuer's public key."}
    if name == "ES256K":
        return {"alg": name, "family": "ECDSA", "symmetric": False,
                "note": "ECDSA on secp256k1 with SHA-256 (asymmetric): verify with the issuer's public key."}
    if name in ("EdDSA", "Ed25519", "Ed448"):
        return {"alg": name, "family": "EdDSA", "symmetric": False,
                "note": "Edwards-curve signature (Ed25519 or Ed448, asymmetric): verify with the issuer's public key."}
    return {"alg": name, "family": "unknown", "symmetric": None,
            "note": "Not a standard JWS algorithm name (RFC 7518); most libraries will reject it."}


def _numeric_date(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _duration(seconds: float) -> str:
    seconds = abs(seconds)
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60)):
        if seconds >= size:
            amount = seconds / size
            return f"{amount:.1f} {unit}s" if amount != 1 else f"1 {unit}"
    return f"{int(seconds)} seconds"


class JWT_Decoder_Tool(BaseTool):
    tool_category = "Security"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="JWT_Decoder_Tool",
            tool_description=(
                "Decodes a JSON Web Token (JWT/JWS, or recognises an encrypted JWE) locally: header (alg, typ, kid), "
                "payload and standard claims (iss, sub, aud, exp, nbf, iat, jti) with times as ISO dates, and whether "
                "the token is expired or not yet valid. With the shared 'secret' it verifies HS256/HS384/HS512 "
                "signatures; it flags alg=none and other risky headers. Use it to debug auth tokens; it does not "
                "fetch public keys, so RS*/ES*/PS*/EdDSA signatures are decoded but not verified."),
            tool_version="1.0.0",
            input_types={
                "token": "str - The JWT ('header.payload.signature'); a 'Bearer ' or 'Authorization:' prefix is "
                         "removed.",
                "secret": "str - Optional HMAC secret to verify HS256/384/512 signatures. It is never echoed back.",
                "secret_encoding": "str - How 'secret' is written: 'utf-8' (default), 'base64', 'base64url' or 'hex'.",
                "now": "str|int - Optional reference time for expiry checks (Unix seconds or ISO 8601); default now.",
            },
            output_type=("dict - {'type', 'header', 'payload', 'algorithm': {alg, family, note}, 'claims': {name: "
                         "{value, meaning, iso?}}, 'validity': {status: valid|expired|not yet valid|no expiry, ...}, "
                         "'signature': {present, verified, note}, 'warnings': [...], 'notes': [...]}; "
                         "{'error': ...} on failure."),
            demo_commands=[
                {"command": 'execution = tool.execute(token="eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY'
                            '3ODkwIiwibmFtZSI6IkpvaG4gRG9lIiwiaWF0IjoxNTE2MjM5MDIyfQ.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJ'
                            'V_adQssw5c")',
                 "description": "Decode a token and explain its claims."},
                {"command": 'execution = tool.execute(token="eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY'
                            '3ODkwIiwibmFtZSI6IkpvaG4gRG9lIiwiaWF0IjoxNTE2MjM5MDIyfQ.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJ'
                            'V_adQssw5c", secret="your-256-bit-secret")',
                 "description": "Decode and verify an HS256 signature with its shared secret."},
                {"command": 'execution = tool.execute(token="Bearer eyJhbGciOiJSUzI1NiJ9.eyJleHAiOjE3MDAwMDAwMDB9.c2ln",'
                            ' now="2023-11-01T00:00:00Z")',
                 "description": "Check whether a token had expired at a given time."},
            ],
            user_metadata={
                "limitation": ("Decoding is not verification: only HMAC (HS*) signatures can be checked, and only "
                               "with the secret. It does not fetch JWKS keys, decrypt JWE, or check aud/iss against "
                               "what your service expects. Do not paste live production tokens."),
                "best_practice": ("Pass the raw token; give 'now' to reproduce an expiry problem at a past time. For "
                                  "IDs inside tokens use UUID_Tool's inspect action."),
            },
        )

    def execute(self, token: str = "", secret: str = "", secret_encoding: str = "utf-8",
                now: Any = "") -> Dict[str, Any]:
        token = _clean_token(token)
        if not token:
            return error_result("Give a JWT, e.g. token='eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig'.")
        if len(token) > MAX_TOKEN_CHARS:
            return error_result(f"The token is {len(token)} characters; at most {MAX_TOKEN_CHARS} are supported.")
        try:
            now_ts = _parse_time(now)
        except ValueError as exc:
            return error_result(f"'now' could not be read: {exc}.")
        parts = token.split(".")
        try:
            if len(parts) == 5:
                return self._jwe(parts)
            if len(parts) != 3:
                return error_result(f"A signed JWT has 3 dot-separated parts (header.payload.signature) and an "
                                    f"encrypted JWE has 5; this token has {len(parts)}.")
            return self._jws(parts, str(secret or ""), str(secret_encoding or "utf-8"), now_ts)
        except ToolError as exc:
            return error_result(str(exc), notes=[TOKEN_WARNING])

    # ------------------------------------------------------------------ #
    def _jwe(self, parts: List[str]) -> Dict[str, Any]:
        header = _decode_json_segment(parts[0], "header")
        if not isinstance(header, dict):
            raise ToolError("The JWE header is not a JSON object.")
        sizes: Dict[str, Optional[int]] = {}
        for label, segment in zip(("encrypted_key", "iv", "ciphertext", "tag"), parts[1:], strict=True):
            try:
                sizes[f"{label}_bytes"] = len(_b64url_decode(segment))
            except ValueError:
                sizes[f"{label}_bytes"] = None
        alg, enc = header.get("alg"), header.get("enc")
        warnings: List[str] = []
        if alg == "RSA1_5":
            warnings.append("alg RSA1_5 is deprecated and open to padding-oracle attacks; prefer RSA-OAEP-256.")
        if enc is None:
            warnings.append("The header has no 'enc' (content encryption algorithm), which a JWE requires.")
        notes = ["This is a JWE: the payload is encrypted and cannot be read without the recipient's key. This tool "
                 "does not decrypt.", TOKEN_WARNING]
        if header.get("zip") == "DEF":
            notes.append("The plaintext is DEFLATE-compressed before encryption (zip=DEF).")
        if str(header.get("cty", "")).upper() == "JWT":
            notes.append("cty=JWT: the decrypted payload is itself a JWT (nested: usually signed, then encrypted).")
        return {
            "type": "JWE (encrypted)",
            "header": _compact(header),
            "algorithm": {"alg": alg, "alg_note": JWE_KEY_ALGS.get(str(alg), "Not a standard JWE key algorithm."),
                          "enc": enc, "enc_note": JWE_ENCS.get(str(enc), "Not a standard JWE content encryption.")},
            "key_id": header.get("kid"),
            **sizes,
            "warnings": warnings,
            "notes": notes,
        }

    def _jws(self, parts: List[str], secret: str, secret_encoding: str, now_ts: float) -> Dict[str, Any]:
        header = _decode_json_segment(parts[0], "header")
        if not isinstance(header, dict):
            raise ToolError("The header is not a JSON object, so this is not a JWT.")
        warnings: List[str] = []
        notes: List[str] = []
        unencoded = header.get("b64") is False
        payload: Any = None
        payload_text: Optional[str] = None
        if unencoded:
            payload_text = clip(parts[1], 2000)
            notes.append("b64=false (RFC 7797): the payload is not base64url-encoded.")
        else:
            try:
                raw = _b64url_decode(parts[1])
            except ValueError as exc:
                raise ToolError(f"The payload segment {exc}.") from None
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                payload_text = clip(raw.decode("utf-8", errors="replace"), 2000)
                if str(header.get("cty", "")).upper() == "JWT":
                    notes.append("cty=JWT: the payload is a nested JWT; decode it with another call.")
                else:
                    notes.append("The payload is not JSON, so it has no claims (a JWS can sign arbitrary bytes).")

        algorithm = _algorithm_info(header.get("alg"))
        alg = algorithm["alg"]
        try:
            signature = _b64url_decode(parts[2]) if parts[2] else b""
        except ValueError as exc:
            raise ToolError(f"The signature segment {exc}.") from None

        # Header checks ---------------------------------------------------- #
        if algorithm["family"] == "none":
            warnings.append("alg is 'none': the token is unsigned and trivially forgeable. Servers must reject it "
                            "(a classic JWT bypass).")
            if signature:
                warnings.append("alg is 'none' but a signature is present, which suggests tampering.")
        elif algorithm["family"] == "missing":
            warnings.append("The header has no 'alg'.")
        elif algorithm["family"] == "unknown":
            warnings.append(f"Unknown algorithm '{alg}'.")
        if algorithm["family"] not in ("none",) and not signature:
            warnings.append("The signature segment is empty although an algorithm is named.")
        for name in ("jku", "x5u", "jwk"):
            if name in header:
                warnings.append(f"The header carries '{name}' (a key or key URL chosen by the token itself). A "
                                "verifier must only use keys from its own trusted list, never one the token supplies.")
        kid = header.get("kid")
        if isinstance(kid, str) and re.search(r"\.\./|[\\/]|['\";]|\x00", kid):
            warnings.append("kid contains path or quote characters; verifiers must not use it unsanitised in file "
                            "paths or database queries (kid injection).")
        if "crit" in header:
            notes.append(f"crit lists extensions a verifier must understand: {_compact(header.get('crit'))}.")
        if header.get("typ") not in (None, "JWT", "jwt", "at+jwt", "application/at+jwt", "JOSE", "dpop+jwt",
                                     "secevent+jwt", "logout+jwt"):
            notes.append(f"typ is '{clip(header.get('typ'), 60)}'.")

        # Claims ----------------------------------------------------------- #
        claims: Dict[str, Any] = {}
        other_claims: List[Dict[str, str]] = []
        validity: Dict[str, Any] = {"now": _iso(now_ts)}
        if isinstance(payload, dict):
            for name, meaning in REGISTERED_CLAIMS.items():
                if name not in payload:
                    continue
                entry: Dict[str, Any] = {"value": _compact(payload[name], 200), "meaning": meaning}
                if name in ("exp", "nbf", "iat"):
                    seconds = _numeric_date(payload[name])
                    if seconds is None:
                        warnings.append(f"'{name}' is not a number; JWT times must be NumericDate (Unix seconds).")
                    else:
                        entry["iso"] = _iso(seconds)
                        if seconds > 10_000_000_000:
                            warnings.append(f"'{name}' looks like milliseconds; JWT times are Unix seconds, so "
                                            "libraries will read it as a date far in the future.")
                claims[name] = entry
            for name in payload:
                if name in REGISTERED_CLAIMS:
                    continue
                item = {"name": str(name)[:100]}
                if name in OTHER_CLAIMS:
                    item["meaning"] = OTHER_CLAIMS[name]
                other_claims.append(item)
                if _SENSITIVE_CLAIM.search(str(name)):
                    warnings.append(f"The claim '{clip(name, 60)}' looks sensitive. JWT payloads are only "
                                    "base64url-encoded, not encrypted: anyone holding the token can read them.")
            validity.update(self._validity(payload, now_ts, warnings, notes))
            if "aud" not in payload:
                notes.append("No 'aud' claim: services cannot tell whether the token was meant for them.")
        elif payload is not None:
            notes.append("The payload is JSON but not an object, so it has no claims.")

        # Signature -------------------------------------------------------- #
        sig_info: Dict[str, Any] = {"present": bool(signature), "bytes": len(signature), "verified": None}
        if secret:
            if alg in _HMAC_DIGESTS:
                try:
                    key = self._secret_bytes(secret, secret_encoding)
                except ValueError as exc:
                    raise ToolError(f"The secret could not be decoded as {secret_encoding}: {exc}.") from None
                signing_input = f"{parts[0]}.{parts[1]}".encode("ascii", errors="replace")
                expected = hmac.new(key, signing_input, _HMAC_DIGESTS[alg]).digest()
                valid = hmac.compare_digest(expected, signature)
                sig_info["verified"] = valid
                sig_info["status"] = "valid" if valid else "invalid"
                sig_info["note"] = ("The signature matches the given secret." if valid else
                                    "The signature does NOT match the given secret (wrong secret, wrong secret "
                                    "encoding, or a modified token).")
                min_bytes = int(alg[2:]) // 8
                if valid and len(key) < min_bytes:
                    warnings.append(f"The secret is shorter than {min_bytes} bytes, below RFC 7518's minimum for "
                                    f"{alg}; short HMAC secrets can be brute-forced offline from any token.")
            else:
                sig_info["note"] = (f"A secret only verifies HS256/HS384/HS512; '{alg}' needs the issuer's public key "
                                    "(not supported here).")
        elif algorithm.get("symmetric") is True:
            sig_info["note"] = "Not verified: give 'secret' to check this HMAC signature."
        elif algorithm["family"] not in ("none", "missing"):
            sig_info["note"] = "Not verified: asymmetric signatures need the issuer's public key (JWKS)."
        if sig_info["verified"] is not True:
            notes.append("Decoding is not verification: do not trust these claims until the signature is verified.")
        notes.append(TOKEN_WARNING)

        result: Dict[str, Any] = {
            "type": "unsecured JWT" if algorithm["family"] == "none" else "JWS (signed JWT)",
            "header": _compact(header),
            "algorithm": algorithm,
            "token_type": header.get("typ"),
            "key_id": kid,
        }
        if payload_text is not None:
            result["payload_text"] = payload_text
        else:
            compact = _compact(payload)
            dumped = json.dumps(compact, default=str)
            if len(dumped) > 4000:
                result["payload"] = clip(dumped, 4000)
                result["payload_truncated"] = True
            else:
                result["payload"] = compact
        result.update({"claims": claims, "other_claims": other_claims[:40], "validity": validity,
                       "signature": sig_info, "warnings": warnings, "notes": notes})
        return result

    @staticmethod
    def _secret_bytes(secret: str, encoding: str) -> bytes:
        encoding = encoding.strip().lower().replace("_", "").replace("-", "")
        if encoding in ("", "utf8", "text", "raw", "plain"):
            return secret.encode("utf-8")
        if encoding in ("base64", "b64", "base64url", "b64url"):
            return _b64url_decode(secret)
        if encoding == "hex":
            try:
                return bytes.fromhex(secret.strip())
            except ValueError:
                raise ValueError("not hexadecimal") from None
        raise ValueError("unknown encoding (use utf-8, base64, base64url or hex)")

    @staticmethod
    def _validity(payload: Dict[str, Any], now_ts: float, warnings: List[str], notes: List[str]) -> Dict[str, Any]:
        exp = _numeric_date(payload.get("exp"))
        nbf = _numeric_date(payload.get("nbf"))
        iat = _numeric_date(payload.get("iat"))
        out: Dict[str, Any] = {}
        if nbf is not None and now_ts < nbf:
            out["status"] = "not yet valid"
            out["valid_in_seconds"] = round(nbf - now_ts)
            out["summary"] = f"Not valid for another {_duration(nbf - now_ts)} (nbf {_iso(nbf)})."
        elif exp is not None and now_ts >= exp:
            out["status"] = "expired"
            out["expired_seconds_ago"] = round(now_ts - exp)
            out["summary"] = f"Expired {_duration(now_ts - exp)} ago (exp {_iso(exp)})."
        elif exp is not None:
            out["status"] = "valid"
            out["expires_in_seconds"] = round(exp - now_ts)
            out["summary"] = f"Within its validity window; expires in {_duration(exp - now_ts)}."
        else:
            out["status"] = "no expiry"
            out["summary"] = "No usable 'exp' claim: the token never expires unless the verifier enforces a lifetime."
            warnings.append("No 'exp' claim: a leaked token stays usable indefinitely.")
        if iat is not None:
            if iat > now_ts + 60:
                warnings.append(f"'iat' is {_duration(iat - now_ts)} in the future: clock skew or a forged token.")
            else:
                out["age_seconds"] = round(now_ts - iat)
        if exp is not None and iat is not None:
            out["lifetime_seconds"] = round(exp - iat)
            if exp < iat:
                warnings.append("'exp' is before 'iat'.")
            elif exp - iat > 30 * 86400:
                notes.append(f"Long-lived token ({_duration(exp - iat)}); access tokens are usually minutes to hours.")
        return out


# =========================================================================== #
# UUID / ULID
# =========================================================================== #
NAMESPACES = {"dns": uuid.NAMESPACE_DNS, "url": uuid.NAMESPACE_URL, "oid": uuid.NAMESPACE_OID,
              "x500": uuid.NAMESPACE_X500}
CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_CROCKFORD_DECODE = {ch: i for i, ch in enumerate(CROCKFORD)}
_CROCKFORD_DECODE.update({"I": 1, "L": 1, "O": 0})
GREGORIAN_OFFSET = 0x01B21DD213814000  # 100-ns intervals from 1582-10-15 to 1970-01-01
MAX_UUID_INT = (1 << 128) - 1
VERSION_INFO = {
    1: "Time-based: 60-bit Gregorian timestamp (100 ns), clock sequence and node (often the MAC address).",
    2: "DCE Security: time-based with a POSIX UID/GID; rarely used.",
    3: "Name-based with MD5: deterministic hash of a namespace UUID and a name.",
    4: "Random: 122 random bits.",
    5: "Name-based with SHA-1: deterministic hash of a namespace UUID and a name.",
    6: "Reordered time-based: v1's fields in sortable order (RFC 9562).",
    7: "Unix-time-ordered: 48-bit millisecond Unix timestamp then random bits; sortable (RFC 9562).",
    8: "Custom: vendor-specific layout (RFC 9562).",
}
GENERATE_NOTES = {
    1: "The node is a random 48-bit value with the multicast bit set, not this machine's MAC address. For new "
       "time-ordered ids prefer v7.",
    3: "Deterministic: the same namespace and name always give the same UUID. MD5-based; prefer v5.",
    4: "Random (OS CSPRNG); collisions are negligible. Not sortable by time.",
    5: "Deterministic: the same namespace and name always give the same UUID. Not a secret or password hash.",
    6: "Like v1 but sortable; the node is random (multicast bit set). For new systems RFC 9562 recommends v7.",
    7: "Sortable: the first 48 bits are the Unix time in ms; ids from one call strictly increase (monotonic random, "
       "RFC 9562 method 2). Good database keys, but they reveal creation time.",
}


def _random_node() -> int:
    return secrets.randbits(48) | (1 << 40)  # multicast bit marks a random (non-MAC) node


def _uuid6() -> uuid.UUID:
    u1 = uuid.uuid1(node=_random_node())
    stamp = u1.time
    value = ((stamp >> 12) << 80) | (0x6 << 76) | ((stamp & 0xFFF) << 64) | (0b10 << 62) \
        | ((u1.clock_seq & 0x3FFF) << 48) | u1.node
    return uuid.UUID(int=value)


def _uuid7_batch(count: int, now_ms: Optional[int] = None) -> List[uuid.UUID]:
    """RFC 9562 v7 UUIDs, strictly increasing: same-millisecond ids increment the 74 random bits by a random step."""
    out: List[uuid.UUID] = []
    last_ms, last_rand = -1, 0
    for _ in range(count):
        ms = now_ms if now_ms is not None else time.time_ns() // 1_000_000
        if ms <= last_ms:
            ms = last_ms
            rand = last_rand + 1 + secrets.randbits(16)
            if rand >= 1 << 74:
                ms, rand = ms + 1, secrets.randbits(73)
        else:
            rand = secrets.randbits(73)  # top bit clear leaves room to increment
        last_ms, last_rand = ms, rand
        value = ((ms & ((1 << 48) - 1)) << 80) | (0x7 << 76) | ((rand >> 62) << 64) | (0b10 << 62) \
            | (rand & ((1 << 62) - 1))
        out.append(uuid.UUID(int=value))
    return out


def _ulid_encode(value: int) -> str:
    return "".join(CROCKFORD[(value >> (5 * (25 - i))) & 31] for i in range(26))


def _ulid_decode(text: str) -> int:
    text = text.strip().upper()
    if len(text) != 26:
        raise ValueError("a ULID has 26 characters")
    value = 0
    for ch in text:
        if ch not in _CROCKFORD_DECODE:
            raise ValueError(f"'{ch}' is not a Crockford base32 character")
        value = (value << 5) | _CROCKFORD_DECODE[ch]
    if value > MAX_UUID_INT:
        raise ValueError("the first character of a ULID must be 0-7")
    return value


def _ulid_batch(count: int, now_ms: Optional[int] = None) -> List[str]:
    out: List[str] = []
    last_ms, last_rand = -1, 0
    for _ in range(count):
        ms = now_ms if now_ms is not None else time.time_ns() // 1_000_000
        if ms <= last_ms:
            ms, rand = last_ms, last_rand + 1
            if rand >= 1 << 80:
                ms, rand = ms + 1, secrets.randbits(79)
        else:
            rand = secrets.randbits(80)
        last_ms, last_rand = ms, rand
        out.append(_ulid_encode(((ms & ((1 << 48) - 1)) << 80) | rand))
    return out


def _variant_name(value: int) -> str:
    bits = (value >> 61) & 0b111
    if bits >> 2 == 0:
        return "NCS (reserved, backward compatibility)"
    if bits >> 1 == 0b10:
        return "RFC 9562 / RFC 4122 (standard)"
    if bits == 0b110:
        return "Microsoft (reserved, GUID backward compatibility)"
    return "Reserved for future definition"


def _inspect_uuid(u: uuid.UUID) -> Dict[str, Any]:
    value = u.int
    result: Dict[str, Any] = {
        "kind": "UUID", "canonical": str(u), "uppercase": str(u).upper(), "urn": u.urn, "hex": u.hex,
        "base64url": base64.urlsafe_b64encode(u.bytes).decode("ascii").rstrip("="),
        "integer": str(value),
    }
    if value == 0:
        result.update({"special": "nil", "description": "The nil UUID (all zero bits): means 'no value'."})
        return result
    if value == MAX_UUID_INT:
        result.update({"special": "max", "description": "The max UUID (all one bits, RFC 9562): a sentinel value."})
        return result
    variant = _variant_name(value)
    result["variant"] = variant
    if not variant.startswith("RFC"):
        result["version"] = None
        result["description"] = ("Not an RFC 9562 variant UUID, so the version nibble has no standard meaning. "
                                 "Microsoft-variant GUIDs and random 128-bit values look like this.")
        return result
    version = (value >> 76) & 0xF
    result["version"] = version
    result["description"] = VERSION_INFO.get(version, "Unassigned version number; not a valid RFC 9562 UUID.")
    stamp_100ns: Optional[int] = None
    if version == 1:
        stamp_100ns = u.time
    elif version == 6:
        stamp_100ns = ((value >> 80) << 12) | ((value >> 64) & 0xFFF)
    if stamp_100ns is not None:
        seconds = (stamp_100ns - GREGORIAN_OFFSET) / 10_000_000
        node = value & ((1 << 48) - 1)
        result.update({
            "timestamp": _iso(round(seconds, 6)),
            "timestamp_unix": round(seconds, 7),
            "clock_sequence": (value >> 48) & 0x3FFF,
            "node": ":".join(f"{(node >> (8 * i)) & 0xFF:02x}" for i in range(5, -1, -1)),
            "node_kind": ("random (multicast bit set)" if (node >> 40) & 1 else
                          "probably a MAC address: it can identify the machine that made the UUID"),
        })
    elif version == 7:
        ms = value >> 80
        result.update({"timestamp": _iso(ms / 1000), "timestamp_unix_ms": ms,
                       "random_bits_hex": f"{value & ((1 << 74) - 1):019x}"})
    elif version in (3, 5):
        result["note"] = ("A hash of namespace and name: it cannot be reversed. To test a guess, generate the same "
                          "version with that namespace and name and compare.")
    elif version == 4:
        result["note"] = "No embedded information: the bits are random."
    return result


def _inspect_ulid(text: str) -> Dict[str, Any]:
    value = _ulid_decode(text)
    ms = value >> 80
    as_uuid = uuid.UUID(int=value)
    return {
        "kind": "ULID", "canonical": _ulid_encode(value), "timestamp": _iso(ms / 1000), "timestamp_unix_ms": ms,
        "randomness_hex": f"{value & ((1 << 80) - 1):020x}", "as_uuid": str(as_uuid),
        "description": "ULID: 48-bit millisecond Unix timestamp + 80 random bits, Crockford base32, sortable.",
        "note": "The UUID form of a ULID carries no valid version/variant bits; store it as 16 bytes or 26 chars.",
    }


def _inspect_one(text: str) -> Dict[str, Any]:
    raw = str(text).strip().strip("'\"` ")
    cleaned = raw
    if cleaned.lower().startswith("urn:uuid:"):
        cleaned = cleaned[9:]
    cleaned = cleaned.strip("{}()")
    if re.fullmatch(r"[0-9A-Za-z]{26}", cleaned):
        try:
            return _inspect_ulid(cleaned)
        except ValueError as exc:
            return {"input": clip(raw, 60), "error": f"Not a valid ULID: {exc}."}
    if re.fullmatch(r"[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}", cleaned):
        return _inspect_uuid(uuid.UUID(cleaned))
    return {"input": clip(raw, 60),
            "error": "Not a UUID (32 hex digits, optionally with hyphens, braces or urn:uuid:) or a ULID "
                     "(26 Crockford base32 characters)."}


class UUID_Tool(BaseTool):
    tool_category = "Software engineering"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="UUID_Tool",
            tool_description=(
                "Generates UUIDs (versions 1, 3, 4, 5, 6, 7; v7 per RFC 9562 is time-sortable) and ULIDs, and "
                "inspects existing UUIDs/ULIDs: version, variant, embedded creation time (v1/v6/v7/ULID), nil/max, "
                "and canonical forms. Use it for ids in code, databases and test data, or to find when a v1/v7 id "
                "or ULID was created. Runs locally."),
            tool_version="1.0.0",
            input_types={
                "action": "str - 'generate' (default), 'ulid' (generate ULIDs) or 'inspect'.",
                "version": "int - UUID version for generate: 1, 3, 4 (default), 5, 6 or 7.",
                "count": "int - How many to generate (default 1, at most 100).",
                "namespace": "str - For v3/v5: 'dns', 'url', 'oid', 'x500' or a namespace UUID.",
                "name": "str - For v3/v5: the name to hash, e.g. 'example.com'.",
                "value": "str|list - For inspect: one or more UUIDs/ULIDs (list or comma/space separated, max 100).",
                "uppercase": "bool - Return generated UUIDs in uppercase (default False).",
            },
            output_type=("dict - generate: {'version', 'count', 'uuids': [...], 'description', 'notes'}; ulid: "
                         "{'ulids': [...]}; inspect: {'kind', 'version', 'variant', 'timestamp'?, 'canonical', ...} "
                         "(or {'results': [...]} for several); {'error': ...} on failure."),
            demo_commands=[
                {"command": 'execution = tool.execute(action="generate", version=7, count=5)',
                 "description": "Five time-ordered v7 UUIDs for database keys."},
                {"command": 'execution = tool.execute(action="generate", version=5, namespace="dns", '
                            'name="example.com")',
                 "description": "The deterministic v5 UUID for a domain name."},
                {"command": 'execution = tool.execute(action="ulid", count=3)', "description": "Three ULIDs."},
                {"command": 'execution = tool.execute(action="inspect", value="017f22e2-79b0-7cc3-98c4-dc0c0c07398f")',
                 "description": "Find a UUID's version and creation time."},
            ],
            user_metadata={
                "limitation": ("Timestamps are only embedded in v1, v6, v7 and ULIDs; v3/v5 hashes cannot be reversed "
                               "and v4 holds no information. Monotonic ordering is guaranteed only within one call."),
                "best_practice": ("Use v7 (or ULID) for sortable database keys, v4 for opaque random ids, v5 for "
                                  "stable ids derived from a name. Use inspect to debug ids found in logs or JWTs."),
            },
        )

    def execute(self, action: str = "generate", version: Any = 4, count: Any = 1, namespace: str = "",
                name: str = "", value: Any = "", uppercase: Any = False) -> Dict[str, Any]:
        action = str(action or "generate").strip().lower()
        action = {"gen": "generate", "new": "generate", "create": "generate", "uuid": "generate",
                  "parse": "inspect", "decode": "inspect", "check": "inspect", "validate": "inspect",
                  "info": "inspect", "generate_ulid": "ulid", "ulids": "ulid"}.get(action, action)
        if action == "generate" and str(version).strip().lower() == "ulid":
            action = "ulid"
        if action not in ("generate", "ulid", "inspect"):
            return error_result(f"Unknown action '{clip(action, 30)}'; use 'generate', 'ulid' or 'inspect'.")
        if action == "inspect":
            return self._inspect(value)
        try:
            count_n = _to_int(count, 1, 1, 100)
        except ValueError as exc:
            return error_result(f"count: {exc}.")
        upper = _to_bool(uppercase)
        if action == "ulid":
            ulids = _ulid_batch(count_n)
            return {"action": "ulid", "count": len(ulids), "ulids": ulids,
                    "timestamp": _iso((_ulid_decode(ulids[0]) >> 80) / 1000),
                    "description": "ULID: 26 characters, Crockford base32, sortable; the first 10 encode ms time.",
                    "notes": ["ULIDs from one call strictly increase (monotonic within the same millisecond)."]}
        text_version = re.sub(r"^(uuid)?v?", "", str(version if version not in (None, "") else 4).strip().lower())
        try:
            ver = int(float(text_version))
        except ValueError:
            return error_result(f"version must be 1, 3, 4, 5, 6 or 7 (or action='ulid'), not '{clip(version, 20)}'.")
        if ver not in (1, 3, 4, 5, 6, 7):
            return error_result(f"Version {ver} cannot be generated; use 1, 3, 4, 5, 6 or 7.")
        notes = [GENERATE_NOTES[ver]]
        if ver in (3, 5):
            ns_text = str(namespace or "").strip()
            name_text = "" if name is None else str(name)
            if not ns_text or not name_text:
                return error_result("v3 and v5 need namespace ('dns', 'url', 'oid', 'x500' or a UUID) and name, "
                                    "e.g. namespace='dns', name='example.com'.")
            if len(name_text) > 10_000:
                return error_result("name is too long (at most 10,000 characters).")
            ns = NAMESPACES.get(ns_text.lower())
            if ns is None:
                try:
                    ns = uuid.UUID(ns_text)
                except ValueError:
                    return error_result(f"namespace '{clip(ns_text, 60)}' is not dns, url, oid, x500 or a UUID.")
            ids = [uuid.uuid3(ns, name_text) if ver == 3 else uuid.uuid5(ns, name_text)]
            if count_n > 1:
                notes.append("Name-based UUIDs are deterministic, so only one is returned.")
            extra: Dict[str, Any] = {"namespace": str(ns), "name": clip(name_text, 200)}
        else:
            if ver == 1:
                ids = [uuid.uuid1(node=_random_node()) for _ in range(count_n)]
            elif ver == 4:
                ids = [uuid.uuid4() for _ in range(count_n)]
            elif ver == 6:
                ids = [_uuid6() for _ in range(count_n)]
            else:
                ids = _uuid7_batch(count_n)
            extra = {}
            if ver in (1, 6, 7):
                extra["timestamp"] = _inspect_uuid(ids[0]).get("timestamp")
        strings = [str(u).upper() if upper else str(u) for u in ids]
        return {"action": "generate", "version": ver, "count": len(strings), "uuids": strings, **extra,
                "description": VERSION_INFO[ver], "notes": notes}

    @staticmethod
    def _inspect(value: Any) -> Dict[str, Any]:
        if isinstance(value, (list, tuple)):
            items = [str(v) for v in value if str(v).strip()]
        else:
            items = [v for v in re.split(r"[,\s;]+", str(value or "").strip()) if v]
        if not items:
            return error_result("Give value= a UUID or ULID to inspect, e.g. value='017f22e2-79b0-7cc3-98c4-"
                                "dc0c0c07398f'.")
        note = None
        if len(items) > 100:
            items, note = items[:100], "Only the first 100 values were inspected."
        results = [_inspect_one(item) for item in items]
        if len(results) == 1:
            if "error" in results[0]:
                return error_result(results[0]["error"], input=results[0].get("input"))
            return {"action": "inspect", **results[0]}
        out: Dict[str, Any] = {"action": "inspect", "count": len(results), "results": results}
        if note:
            out["note"] = note
        return out


# =========================================================================== #
# Password strength (zxcvbn-style)
# =========================================================================== #
HIBP_RANGE_API = "https://api.pwnedpasswords.com/range/"
MAX_PASSWORD_CHARS = 1024
ANALYZE_CHARS = 100
MIN_GUESSES_BEFORE_GROWING_SEQUENCE = 10_000
MIN_SUBMATCH_GUESSES_SINGLE_CHAR = 10
MIN_SUBMATCH_GUESSES_MULTI_CHAR = 50
MIN_YEAR_SPACE = 20
MIN_WORD_LENGTH = 3

COMMON_PASSWORDS_TEXT = """
123456 password 123456789 12345678 12345 qwerty 1234567 111111 1234567890 123123 abc123 1234 password1 iloveyou
1q2w3e4r 000000 qwerty123 zaq12wsx dragon sunshine princess letmein 654321 monkey 27653 1qaz2wsx 123321 qwertyuiop
superman asdfghjkl trustno1 football baseball welcome shadow master michael jennifer hunter hunter2 696969 mustang
access batman 666666 charlie donald freedom whatever qazwsx 121212 7777777 aa123456 123qwe 1q2w3e passw0rd starwars
987654321 lovely solo 888888 flower hottie loveme zaq1zaq1 password123 admin welcome1 login abc12345 qwe123 killer
jordan23 jordan michelle daniel ashley bailey 112233 555555 1111 123abc 11111111 computer pepper ginger tigger soccer
hockey ranger buster thomas robert harley andrew joshua matthew jessica cheese summer winter amanda nicole 1qazxsw2
george maggie 159753 cookie samsung secret purple orange 123456a test test123 internet banana apple chocolate
butterfly angel angel1 babygirl lovely1 iloveu 12345a a123456 q1w2e3r4 q1w2e3r4t5 1qaz@wsx 1234qwer qwer1234
asdf1234 asdfgh asdf zxcvbnm zxcvbn 147258369 147258 963852741 789456123 789456 456789 999999 123654 520520 5201314
666999 7758521 woaini 123456789a 12341234 changeme default guest root administrator letmein1 baseball1 football1
superman1 iloveyou1 princess1 monkey1 dragon1 sunshine1 master1 shadow1 qwerty1 abc123456 password12 password!
p@ssw0rd p@ssword password2 welcome123 qwerty123456 admin123 admin1 root123 toor pass pass123 pass1234 mypassword
secret123 1password 0987654321 1234554321 11223344 123123123 a1b2c3 a1b2c3d4 abcdef abcd1234 abcdefg 1234abcd aaaaaa
asdasd asd123 qweqwe qweasd qweasdzxc zxcv1234 1qa2ws3ed xxxxxx michael1 jennifer1 jessica1 charlie1 andrea anthony
william taylor justin hello hello123 hellokitty freedom1 whatever1 trustme starwars1 pokemon naruto minecraft
fortnite roblox liverpool chelsea arsenal manchester barcelona realmadrid yankees cowboys steelers lakers dolphins
rangers maverick merlin matrix killer1 batman1 spiderman ironman diamond jasmine heather silver golden blink182
metallica slipknot qwerty12 qwerty1234 1q2w3e4r5t 1q2w3e4r5t6y zaq1xsw2 !qaz2wsx monkey123 dragon123 loveyou lovelove
forever family friends baby123 sweetie sweetheart cutie love123 lol123 lollol 123qweasd 12qwaszx superstar rockstar
1234567a 7654321 87654321 qwertz qwertzuiop azerty azertyuiop 12345qwert 222222 333333 444444 777777 100200 101010
131313 696969696 112358 nothing987 corvette ferrari porsche mercedes yamaha harley1 jordan1 michael23 thunder
phoenix falcon eagle1 tiger tigers lion king queen prince angels angela unicorn rainbow sunflower snoopy garfield
pikachu hellohello iloveyou123 asdfasdf asdfghjk zxcvbnm123 qazwsxedc 1qaz2wsx3edc mnbvcxz poiuytrewq lkjhgfdsa
temp temp123 test1 test1234 testing demo user user123 guest123 office office123 summer2020 summer2023 winter2022
spring2024 password2024 welcome2024 qwerty2023 love iloveme letmein123 sex god jesus christ blessed blessing
"""

ENGLISH_WORDS_TEXT = """
the and you that was for are with his they this have from one had word but not what all were when your can said
there use each which she how their will other about out many then them these some her would make like him into time
has look two more write see number way could people than first water been call who now find long down day did get
come made may part love life world house home school family friend friends game money music power star king queen
girl boy baby angel heart dream magic happy lucky sunny summer winter spring autumn fall night light dark black
white blue red green yellow orange purple pink silver gold golden diamond crystal flower rose lily daisy tiger lion
bear wolf eagle dragon monkey horse dog cat puppy kitty fish bird snake shark spider butterfly apple banana cherry
lemon peach mango candy sugar honey cookie chocolate pepper ginger coffee pizza cheese bread butter fire earth wind
storm thunder rain snow ice sun moon sky ocean sea river lake mountain forest tree stone rock metal iron steel
computer internet phone office secret private password admin login user welcome hello test guest master access
shadow killer hunter soldier warrior ninja pirate knight wizard ghost devil demon god jesus christ heaven hell death
blood soul spirit freedom peace war battle fight sword gun bullet rocket racing car truck bike train plane ship
football soccer baseball basketball hockey tennis golf boxing runner player winner champion super hero man woman lady
prince princess royal crown castle tower city town street road country america canada england london paris texas
florida california mexico china japan india africa europe money cash bank rich gold dollar business company work
job boss team club party fun cool sweet hot cold warm big small little great good bad best better new old young
first last next year month week today tomorrow always never forever ever again only just also very much more most
some any every each other another same different right left up down over under here there where when why what
open close start stop end begin change chance choice voice noise sound song dance sing play read learn teach know
think believe trust hope wish want need like love hate kiss hug smile laugh cry tears pain hurt sorry please thank
thanks yes okay alright perfect beautiful pretty cute lovely sexy hottie handsome smart crazy wild free strong brave
true false real fake truth lie secret mystery story book letter paper pen pencil table chair door window wall floor
room kitchen garden yard park beach island desert jungle space planet galaxy universe nature animal family mother
father mom dad brother sister son daughter uncle aunt cousin grandma grandpa wife husband boyfriend girlfriend
baby child children kid kids people person human body head face eye eyes hair hand hands foot feet arm leg heart
mind brain blood bone skin voice name number letter word sentence question answer problem solution reason idea
plan goal dream wish luck fortune future past present history time clock hour minute second morning evening night
midnight noon sunrise sunset weekend holiday birthday christmas easter halloween summer winter january february
march april june july august september october november december monday tuesday wednesday thursday friday saturday
sunday correct horse battery staple purple monkey dishwasher keyboard mouse screen window system network server
cloud data code program software hardware digital online offline mobile phone camera video photo picture image
movie film show news radio television station signal energy power force speed light sound fire water earth air
metal wood glass plastic paper cotton silk gold silver bronze copper iron steel chrome cobalt jade ruby pearl
emerald sapphire topaz amber ivory onyx coral scarlet crimson violet indigo azure cyan magenta teal maroon navy olive
lime mint peach plum grape melon berry strawberry blueberry raspberry coconut pineapple vanilla caramel cinnamon
pumpkin potato tomato carrot onion garlic salt sugar spice rice pasta noodle soup salad burger sandwich taco
donut muffin cake pie candy ice cream tea juice milk beer wine whiskey vodka rum soda water
"""

NAMES_TEXT = """
michael jennifer jessica ashley david james john robert william richard thomas daniel matthew joshua andrew
christopher joseph charles anthony mark steven paul kevin brian george edward jason justin ryan eric adam jacob
nicholas tyler brandon alex alexander benjamin samuel jack harry oliver charlie max sam ben tom peter scott jordan
taylor morgan casey jamie chris mary patricia linda barbara elizabeth susan sarah emily emma olivia sophia ava
isabella mia amanda melissa nicole stephanie heather michelle amber anna maria laura rachel hannah lisa karen nancy
betty helen sandra donna carol ruth sharon kim amy angela kelly jasmine natalie victoria samantha brittany megan
lauren rebecca katie julia grace chloe lily ella zoe lucy sophie alice charlotte matt mike dave steve tony nick
joe bob bill jim tim dan andy luke ethan noah liam mason logan lucas henry jackson aiden elijah gabriel anthony
smith johnson williams brown jones miller davis garcia rodriguez wilson martinez anderson thomas moore martin lee
"""

QWERTY_ROWS: List[Tuple[int, List[str]]] = [
    (0, ["`~", "1!", "2@", "3#", "4$", "5%", "6^", "7&", "8*", "9(", "0)", "-_", "=+"]),
    (1, ["qQ", "wW", "eE", "rR", "tT", "yY", "uU", "iI", "oO", "pP", "[{", "]}", "\\|"]),
    (1, ["aA", "sS", "dD", "fF", "gG", "hH", "jJ", "kK", "lL", ";:", "'\""]),
    (1, ["zZ", "xX", "cC", "vV", "bB", "nN", "mM", ",<", ".>", "/?"]),
]
KEYPAD_ROWS: List[List[Optional[str]]] = [
    [None, "/", "*", "-"],
    ["7", "8", "9", "+"],
    ["4", "5", "6", None],
    ["1", "2", "3", None],
    [None, "0", ".", None],
]
L33T_TABLE = {"a": "4@", "b": "8", "c": "({[<", "e": "3", "g": "69", "i": "1!|", "l": "1|7", "o": "0", "s": "$5",
              "t": "+7", "x": "%", "z": "2"}
L33T_REVERSE: Dict[str, List[str]] = {}
for _letter, _subs in L33T_TABLE.items():
    for _sub in _subs:
        L33T_REVERSE.setdefault(_sub, []).append(_letter)
DATE_SPLITS = {4: [(1, 2), (2, 3)], 5: [(1, 3), (2, 3)], 6: [(1, 2), (2, 4), (4, 5)],
               7: [(1, 3), (2, 3), (4, 5), (4, 6)], 8: [(2, 4), (4, 6)]}
_DATE_WITH_SEP = re.compile(r"^([0-9]{1,4})([\s/\\_.-])([0-9]{1,2})\2([0-9]{1,4})$")
_YEAR = re.compile(r"19[0-9]{2}|20[0-4][0-9]")
_DIGITS = re.compile(r"^[0-9]+$")
ATTACK_RATES = {
    "online_throttled": (100 / 3600, "Online attack on a service that rate-limits (100 guesses/hour)."),
    "online_unthrottled": (10.0, "Online attack without rate limiting (10 guesses/second)."),
    "offline_slow_hash": (1e4, "Offline attack on a slow hash such as bcrypt, scrypt or Argon2 (10k guesses/s)."),
    "offline_fast_hash": (1e10, "Offline attack on a fast unsalted hash such as MD5, SHA-1 or NTLM on GPUs "
                                "(10 billion guesses/s)."),
}
STRENGTH_LABELS = ["very weak", "weak", "fair", "strong", "very strong"]


def _ranked(text: str) -> Dict[str, int]:
    ranks: Dict[str, int] = {}
    for word in text.split():
        word = word.lower()
        if len(word) >= MIN_WORD_LENGTH and word not in ranks:
            ranks[word] = len(ranks) + 1
    return ranks


COMMON_PASSWORDS = _ranked(COMMON_PASSWORDS_TEXT)
ENGLISH_WORDS = _ranked(ENGLISH_WORDS_TEXT)
NAMES = _ranked(NAMES_TEXT)


def _build_graph(cells: Dict[Tuple[int, int], str], directions: List[Tuple[int, int]]) -> Dict[str, List[Any]]:
    graph: Dict[str, List[Any]] = {}
    for (x, y), key in cells.items():
        adjacent = [cells.get((x + dx, y + dy)) for dx, dy in directions]
        for ch in key:
            graph[ch] = adjacent
    return graph


def _keyboard_graphs() -> Dict[str, Dict[str, List[Any]]]:
    qwerty_cells = {(start + i, y): key for y, (start, keys) in enumerate(QWERTY_ROWS) for i, key in enumerate(keys)}
    keypad_cells = {(x, y): key for y, row in enumerate(KEYPAD_ROWS) for x, key in enumerate(row) if key}
    slanted = [(-1, 0), (0, -1), (1, -1), (1, 0), (0, 1), (-1, 1)]
    aligned = [(-1, 0), (-1, -1), (0, -1), (1, -1), (1, 0), (1, 1), (0, 1), (-1, 1)]
    return {"qwerty": _build_graph(qwerty_cells, slanted), "keypad": _build_graph(keypad_cells, aligned)}


GRAPHS = _keyboard_graphs()
GRAPH_STATS = {name: (len(graph), sum(len([a for a in adj if a]) for adj in graph.values()) / len(graph))
               for name, graph in GRAPHS.items()}


def _mask(password: str) -> str:
    if len(password) >= 6:
        return password[0] + "*" * (len(password) - 2) + password[-1]
    return "*" * len(password)


def _ncr(n: int, k: int) -> int:
    return math.comb(n, k) if 0 <= k <= n else 0


# --- matchers -------------------------------------------------------------- #
def _dictionary_matches(password: str, dictionaries: Dict[str, Dict[str, int]], lowered: Optional[str] = None,
                        ) -> List[Dict[str, Any]]:
    text = lowered if lowered is not None else password.lower()
    n = len(text)
    matches: List[Dict[str, Any]] = []
    for dict_name, ranks in dictionaries.items():
        if not ranks:
            continue
        longest = max(len(w) for w in ranks)
        for i in range(n):
            for j in range(i + MIN_WORD_LENGTH - 1, min(n, i + longest)):
                word = text[i:j + 1]
                rank = ranks.get(word)
                if rank:
                    matches.append({"pattern": "dictionary", "i": i, "j": j, "token": password[i:j + 1],
                                    "matched_word": word, "rank": rank, "dictionary": dict_name,
                                    "reversed": False, "l33t": False})
    return matches


def _reversed_matches(password: str, dictionaries: Dict[str, Dict[str, int]]) -> List[Dict[str, Any]]:
    reversed_password = password[::-1]
    n = len(password)
    out = []
    for m in _dictionary_matches(reversed_password, dictionaries):
        if len(m["token"]) < 4:
            continue
        i, j = n - 1 - m["j"], n - 1 - m["i"]
        m.update({"i": i, "j": j, "token": password[i:j + 1], "reversed": True})
        out.append(m)
    return out


def _l33t_matches(password: str, dictionaries: Dict[str, Dict[str, int]]) -> List[Dict[str, Any]]:
    lowered = password.lower()
    present = sorted({ch for ch in lowered if ch in L33T_REVERSE})
    if not present:
        return []
    options = [L33T_REVERSE[ch] for ch in present]
    seen = set()
    out: List[Dict[str, Any]] = []
    for count, choice in enumerate(product(*options)):
        if count >= 32:
            break
        mapping = dict(zip(present, choice, strict=True))
        subbed = "".join(mapping.get(ch, ch) for ch in lowered)
        for m in _dictionary_matches(password, dictionaries, lowered=subbed):
            token_lower = lowered[m["i"]:m["j"] + 1]
            sub = {ch: mapping[ch] for ch in set(token_lower) if ch in mapping}
            if not sub or len(m["token"]) < 2:
                continue
            key = (m["i"], m["j"], m["dictionary"], m["matched_word"])
            if key in seen:
                continue
            seen.add(key)
            m.update({"l33t": True, "sub": sub})
            out.append(m)
    return out


def _spatial_matches(password: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    n = len(password)
    for graph_name, graph in GRAPHS.items():
        i = 0
        while i < n - 1:
            j = i + 1
            last_direction: Optional[int] = None
            turns = 0
            shifted = 1 if graph_name == "qwerty" and password[i] in '~!@#$%^&*()_+QWERTYUIOP{}|ASDFGHJKL:"ZXCVBNM<>?' \
                else 0
            while True:
                found = False
                if j < n:
                    adjacent = graph.get(password[j - 1]) or []
                    for direction, key in enumerate(adjacent):
                        if key and password[j] in key:
                            found = True
                            if key.index(password[j]) == 1:
                                shifted += 1
                            if last_direction != direction:
                                turns += 1
                                last_direction = direction
                            break
                if found:
                    j += 1
                    continue
                if j - i > 2:
                    out.append({"pattern": "spatial", "i": i, "j": j - 1, "token": password[i:j], "graph": graph_name,
                                "turns": turns, "shifted_count": shifted})
                i = j
                break
    return out


def _sequence_matches(password: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    n = len(password)
    if n < 3:
        return out

    def add(i: int, j: int, delta: int) -> None:
        if j - i < 2 or not 0 < abs(delta) <= 5:
            return
        token = password[i:j + 1]
        if re.fullmatch(r"[a-z]+", token):
            name, space = "lowercase letters", 26
        elif re.fullmatch(r"[A-Z]+", token):
            name, space = "uppercase letters", 26
        elif re.fullmatch(r"[0-9]+", token):
            name, space = "digits", 10
        else:
            name, space = "characters", 26
        out.append({"pattern": "sequence", "i": i, "j": j, "token": token, "sequence_name": name,
                    "sequence_space": space, "ascending": delta > 0})

    i = 0
    last_delta: Optional[int] = None
    for k in range(1, n):
        delta = ord(password[k]) - ord(password[k - 1])
        if last_delta is None:
            last_delta = delta
        if delta == last_delta:
            continue
        add(i, k - 1, last_delta)
        i = k - 1
        last_delta = delta
    if last_delta is not None:
        add(i, n - 1, last_delta)
    return out


def _repeat_matches(password: str, depth: int) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    greedy = re.compile(r"(.+)\1+", re.S)
    lazy = re.compile(r"(.+?)\1+", re.S)
    lazy_anchored = re.compile(r"^(.+?)\1+$", re.S)
    i = 0
    while i < len(password):
        g = greedy.search(password, i)
        if not g:
            break
        lz = lazy.search(password, i)
        if lz is None or len(g.group(0)) > len(lz.group(0)):
            match = g
            anchored = lazy_anchored.match(g.group(0))
            base = anchored.group(1) if anchored else g.group(1)
        else:
            match, base = lz, lz.group(1)
        start, end = match.start(), match.end() - 1
        base_analysis = _most_guessable(base, _all_matches(base, {}, depth + 1))
        out.append({"pattern": "repeat", "i": start, "j": end, "token": match.group(0), "base_token": base,
                    "base_guesses": base_analysis["guesses"],
                    "repeat_count": len(match.group(0)) // len(base)})
        i = end + 1
    return out


def _two_to_four(year: int) -> int:
    if year > 99:
        return year
    return 1900 + year if year > 50 else 2000 + year


def _map_dm(pair: List[int]) -> Optional[Tuple[int, int]]:
    for day, month in (pair, pair[::-1]):
        if 1 <= day <= 31 and 1 <= month <= 12:
            return day, month
    return None


def _map_dmy(ints: List[int]) -> Optional[Tuple[int, int, int]]:
    if ints[1] > 31 or ints[1] <= 0:
        return None
    over_12 = over_31 = under_1 = 0
    for value in ints:
        if 99 < value < 1000 or value > 2050:
            return None
        over_31 += value > 31
        over_12 += value > 12
        under_1 += value <= 0
    if over_31 >= 2 or over_12 == 3 or under_1 >= 2:
        return None
    splits = ((ints[2], ints[0:2]), (ints[0], ints[1:3]))
    for year, rest in splits:
        if 1000 <= year <= 2050:
            dm = _map_dm(list(rest))
            return (dm[0], dm[1], year) if dm else None
    for year, rest in splits:
        dm = _map_dm(list(rest))
        if dm:
            return dm[0], dm[1], _two_to_four(year)
    return None


def _date_matches(password: str, reference_year: int) -> List[Dict[str, Any]]:
    found: List[Dict[str, Any]] = []
    n = len(password)
    for i in range(n - 3):
        for j in range(i + 3, min(i + 8, n)):
            token = password[i:j + 1]
            if not _DIGITS.match(token):
                break
            candidates = []
            for k, m in DATE_SPLITS[len(token)]:
                dmy = _map_dmy([int(token[:k]), int(token[k:m]), int(token[m:])])
                if dmy:
                    candidates.append(dmy)
            if candidates:
                day, month, year = min(candidates, key=lambda d: abs(d[2] - reference_year))
                found.append({"pattern": "date", "i": i, "j": j, "token": token, "separator": "", "year": year,
                              "month": month, "day": day})
    for i in range(n - 5):
        for j in range(i + 5, min(i + 10, n)):
            token = password[i:j + 1]
            match = _DATE_WITH_SEP.match(token)
            if not match:
                continue
            dmy = _map_dmy([int(match.group(1)), int(match.group(3)), int(match.group(4))])
            if dmy:
                found.append({"pattern": "date", "i": i, "j": j, "token": token, "separator": match.group(2),
                              "year": dmy[2], "month": dmy[1], "day": dmy[0]})
    return [m for m in found
            if not any(o is not m and o["i"] <= m["i"] and o["j"] >= m["j"] and (o["i"], o["j"]) != (m["i"], m["j"])
                       for o in found)]


def _year_matches(password: str) -> List[Dict[str, Any]]:
    return [{"pattern": "year", "i": m.start(), "j": m.end() - 1, "token": m.group(0), "year": int(m.group(0))}
            for m in _YEAR.finditer(password)]


def _all_matches(password: str, user_inputs: Dict[str, int], depth: int = 0) -> List[Dict[str, Any]]:
    dictionaries = {"common_passwords": COMMON_PASSWORDS, "english_words": ENGLISH_WORDS, "names": NAMES}
    if user_inputs:
        dictionaries["user_inputs"] = user_inputs
    matches = _dictionary_matches(password, dictionaries)
    matches += _reversed_matches(password, dictionaries)
    matches += _l33t_matches(password, dictionaries)
    matches += _spatial_matches(password)
    matches += _sequence_matches(password)
    matches += _year_matches(password)
    matches += _date_matches(password, datetime.now(timezone.utc).year)
    if depth < 2:
        matches += _repeat_matches(password, depth)
    return matches


# --- guess estimation ------------------------------------------------------ #
def _uppercase_variations(token: str) -> int:
    if not re.search(r"[A-Z]", token) or token.lower() == token:
        return 1
    if re.fullmatch(r"[A-Z][^A-Z]+", token) or re.fullmatch(r"[^A-Z]+[A-Z]", token) \
            or not re.search(r"[a-z]", token):
        return 2
    upper = sum(1 for ch in token if "A" <= ch <= "Z")
    lower = sum(1 for ch in token if "a" <= ch <= "z")
    return max(1, sum(_ncr(upper + lower, i) for i in range(1, min(upper, lower) + 1)))


def _l33t_variations(match: Dict[str, Any]) -> int:
    if not match.get("l33t"):
        return 1
    variations = 1
    token = match["token"].lower()
    for subbed, unsubbed in match["sub"].items():
        s, u = token.count(subbed), token.count(unsubbed)
        if s == 0 or u == 0:
            variations *= 2
        else:
            variations *= sum(_ncr(u + s, i) for i in range(1, min(u, s) + 1))
    return variations


def _spatial_guesses(match: Dict[str, Any]) -> int:
    starts, degree = GRAPH_STATS[match["graph"]]
    length, turns = len(match["token"]), match["turns"]
    guesses = 0.0
    for i in range(2, length + 1):
        for j in range(1, min(turns, i - 1) + 1):
            guesses += _ncr(i - 1, j - 1) * starts * degree ** j
    shifted = match["shifted_count"]
    if shifted:
        unshifted = length - shifted
        if unshifted == 0:
            guesses *= 2
        else:
            guesses *= sum(_ncr(shifted + unshifted, i) for i in range(1, min(shifted, unshifted) + 1))
    return max(1, int(guesses))


def _estimate_guesses(match: Dict[str, Any], password_length: int, reference_year: int) -> int:
    if "guesses" in match:
        return match["guesses"]
    length = len(match["token"])
    minimum = 1
    if length < password_length:
        minimum = MIN_SUBMATCH_GUESSES_SINGLE_CHAR if length == 1 else MIN_SUBMATCH_GUESSES_MULTI_CHAR
    pattern = match["pattern"]
    if pattern == "bruteforce":
        guesses = max(10 ** length, minimum + 1 if length < password_length else 1)
    elif pattern == "dictionary":
        guesses = match["rank"] * _uppercase_variations(match["token"]) * _l33t_variations(match)
        if match.get("reversed"):
            guesses *= 2
    elif pattern == "spatial":
        guesses = _spatial_guesses(match)
    elif pattern == "repeat":
        guesses = match["base_guesses"] * match["repeat_count"]
    elif pattern == "sequence":
        first = match["token"][0]
        base = 4 if first in "aAzZ019" else 10 if first.isdigit() else 26
        if not match["ascending"]:
            base *= 2
        guesses = base * length
    elif pattern == "year":
        guesses = max(abs(match["year"] - reference_year), MIN_YEAR_SPACE)
    elif pattern == "date":
        guesses = max(abs(match["year"] - reference_year), MIN_YEAR_SPACE) * 365
        if match["separator"]:
            guesses *= 4
    else:
        guesses = 10 ** length
    match["guesses"] = max(int(guesses), minimum)
    return match["guesses"]


def _most_guessable(password: str, matches: List[Dict[str, Any]]) -> Dict[str, Any]:
    """zxcvbn's search for the sequence of non-overlapping matches that needs the fewest guesses."""
    n = len(password)
    if n == 0:
        return {"guesses": 1, "sequence": []}
    reference_year = datetime.now(timezone.utc).year
    by_end: List[List[Dict[str, Any]]] = [[] for _ in range(n)]
    for m in matches:
        _estimate_guesses(m, n, reference_year)
        by_end[m["j"]].append(m)
    for bucket in by_end:
        bucket.sort(key=lambda m: m["i"])
    best_m: List[Dict[int, Dict[str, Any]]] = [{} for _ in range(n)]
    best_pi: List[Dict[int, int]] = [{} for _ in range(n)]
    best_g: List[Dict[int, int]] = [{} for _ in range(n)]

    def update(m: Dict[str, Any], length: int) -> None:
        k = m["j"]
        pi = m["guesses"] * (best_pi[m["i"] - 1][length - 1] if length > 1 else 1)
        g = math.factorial(length) * pi + MIN_GUESSES_BEFORE_GROWING_SEQUENCE ** (length - 1)
        for other_length, other_g in best_g[k].items():
            if other_length <= length and other_g <= g:
                return
        best_g[k][length], best_m[k][length], best_pi[k][length] = g, m, pi

    def bruteforce(i: int, j: int) -> Dict[str, Any]:
        m = {"pattern": "bruteforce", "i": i, "j": j, "token": password[i:j + 1]}
        _estimate_guesses(m, n, reference_year)
        return m

    for k in range(n):
        for m in by_end[k]:
            if m["i"] > 0:
                for length in list(best_m[m["i"] - 1]):
                    update(m, length + 1)
            else:
                update(m, 1)
        update(bruteforce(0, k), 1)
        for i in range(1, k + 1):
            m = bruteforce(i, k)
            for length, last in list(best_m[i - 1].items()):
                if last["pattern"] != "bruteforce":
                    update(m, length + 1)
    length = min(best_g[n - 1], key=lambda ln: best_g[n - 1][ln])
    guesses = best_g[n - 1][length]
    sequence: List[Dict[str, Any]] = []
    k = n - 1
    while k >= 0:
        m = best_m[k][length]
        sequence.insert(0, m)
        k = m["i"] - 1
        length -= 1
    return {"guesses": guesses, "sequence": sequence}


def _score(guesses: int) -> int:
    for score, limit in enumerate((10 ** 3, 10 ** 6, 10 ** 8, 10 ** 10)):
        if guesses < limit + 5:
            return score
    return 4


def _display_time(seconds: float) -> str:
    units = (("year", 86400 * 365.25), ("month", 86400 * 30.44), ("day", 86400), ("hour", 3600), ("minute", 60),
             ("second", 1))
    if seconds < 1:
        return "less than a second"
    if seconds >= 86400 * 365.25 * 100:
        return "centuries"
    for unit, size in units:
        if seconds >= size:
            amount = int(round(seconds / size))
            return f"{amount} {unit}{'s' if amount != 1 else ''}"
    return "less than a second"


def _describe(m: Dict[str, Any]) -> str:
    pattern = m["pattern"]
    if pattern == "dictionary":
        what = {"common_passwords": f"one of the {len(COMMON_PASSWORDS)} most common passwords (rank {m['rank']})",
                "english_words": f"a common English word (rank {m['rank']} in the built-in list)",
                "names": "a common first name or surname",
                "user_inputs": "matches personal information you supplied"}[m["dictionary"]]
        extras = []
        if m.get("l33t"):
            extras.append("with predictable substitutions such as @ for a or 0 for o")
        if m.get("reversed"):
            extras.append("spelled backwards")
        if _uppercase_variations(m["token"]) > 1:
            extras.append("with capital letters")
        return what + (" " + ", ".join(extras) if extras else "")
    if pattern == "spatial":
        board = "QWERTY keyboard" if m["graph"] == "qwerty" else "numeric keypad"
        return (f"a {board} walk with {m['turns']} turn{'s' if m['turns'] != 1 else ''}"
                + (" using Shift" if m["shifted_count"] else ""))
    if pattern == "repeat":
        unit = len(m["base_token"])
        return f"a repeat: a {unit}-character unit repeated {m['repeat_count']} times"
    if pattern == "sequence":
        return f"an {'ascending' if m['ascending'] else 'descending'} sequence of {m['sequence_name']}"
    if pattern == "year":
        return "a recent year"
    if pattern == "date":
        return "a date (day, month and year)" + (" with separators" if m["separator"] else "")
    return "no pattern found; counted as random characters"


def _match_feedback(m: Dict[str, Any], sole: bool) -> Tuple[str, List[str]]:
    pattern = m["pattern"]
    if pattern == "dictionary":
        warning = ""
        name = m["dictionary"]
        if name == "common_passwords":
            if sole and not m.get("l33t") and not m.get("reversed"):
                warning = ("This is a top-10 common password." if m["rank"] <= 10 else
                           "This is a top-100 common password." if m["rank"] <= 100 else
                           "This is a very common password.")
            else:
                warning = "This is similar to a commonly used password."
        elif name == "english_words":
            warning = "A word by itself is easy to guess." if sole else ""
        elif name == "names":
            warning = ("Names and surnames by themselves are easy to guess." if sole else
                       "Common names and surnames are easy to guess.")
        else:
            warning = "Avoid personal information such as your name, username or email address."
        suggestions = []
        token = m["token"]
        if re.fullmatch(r"[A-Z][^A-Z]+", token):
            suggestions.append("Capitalizing the first letter doesn't help very much.")
        elif re.search(r"[A-Z]", token) and not re.search(r"[a-z]", token):
            suggestions.append("All-uppercase is almost as easy to guess as all-lowercase.")
        if m.get("reversed"):
            suggestions.append("Reversed words aren't much harder to guess.")
        if m.get("l33t"):
            suggestions.append("Predictable substitutions like '@' instead of 'a' don't help very much.")
        return warning, suggestions
    if pattern == "spatial":
        return ("Straight rows of keys are easy to guess." if m["turns"] == 1 else
                "Short keyboard patterns are easy to guess."), ["Avoid keyboard patterns; use random words instead."]
    if pattern == "repeat":
        return ("Repeats like 'aaa' are easy to guess." if len(m["base_token"]) == 1 else
                "Repeats like 'abcabcabc' are only slightly harder to guess than 'abc'."), \
            ["Avoid repeated words and characters."]
    if pattern == "sequence":
        return "Sequences like 'abc' or '6543' are easy to guess.", ["Avoid sequences."]
    if pattern == "year":
        return "Recent years are easy to guess.", ["Avoid recent years and years that are associated with you."]
    if pattern == "date":
        return "Dates are often easy to guess.", ["Avoid dates and years that are associated with you."]
    return "", []


def _user_input_ranks(user_inputs: Any) -> Dict[str, int]:
    if isinstance(user_inputs, str):
        items = [s for s in re.split(r"[,;\n]+", user_inputs) if s.strip()]
    elif isinstance(user_inputs, (list, tuple)):
        items = [str(s) for s in user_inputs if str(s).strip()]
    else:
        items = []
    words: List[str] = []
    for item in items[:50]:
        item = item.strip().lower()[:100]
        words.append(item.replace(" ", ""))
        words.extend(re.split(r"[^0-9a-z\u00c0-\uffff]+", item))
    return _ranked(" ".join(w for w in words if w))


def _character_classes(password: str) -> Tuple[Dict[str, int], int]:
    counts = {"lowercase": 0, "uppercase": 0, "digits": 0, "symbols": 0, "spaces": 0, "other": 0}
    for ch in password:
        if "a" <= ch <= "z":
            counts["lowercase"] += 1
        elif "A" <= ch <= "Z":
            counts["uppercase"] += 1
        elif "0" <= ch <= "9":
            counts["digits"] += 1
        elif ch == " ":
            counts["spaces"] += 1
        elif ch.isascii() and ch.isprintable():
            counts["symbols"] += 1
        else:
            counts["other"] += 1
    sizes = {"lowercase": 26, "uppercase": 26, "digits": 10, "symbols": 32, "spaces": 1, "other": 100}
    pool = sum(sizes[name] for name, count in counts.items() if count)
    return counts, pool


def _pwned_count(password: str) -> int:
    digest = hashlib.sha1(password.encode("utf-8")).hexdigest().upper()
    prefix, suffix = digest[:5], digest[5:]
    text = http_get(HIBP_RANGE_API + prefix, headers={"Add-Padding": "true"}, as_json=False, cache_ttl=3600)
    for line in str(text).splitlines():
        candidate, _, count = line.strip().partition(":")
        if candidate.upper() == suffix:
            try:
                return int(count.strip() or 0)
            except ValueError:
                return 0
    return 0


class Password_Strength_Tool(BaseTool):
    tool_category = "Security"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Password_Strength_Tool",
            tool_description=(
                "Estimates how hard a password is to guess, zxcvbn-style: finds common passwords, dictionary words, "
                "names, sequences (abcd, 1234), repeats, keyboard walks (qwerty, asdf), years, dates and leetspeak, "
                "then gives a 0-4 score, entropy, crack-time estimates for online and offline attackers, and "
                "suggestions. Optionally checks Have I Been Pwned (k-anonymity: only 5 hex chars of the SHA-1 hash "
                "are sent). Never returns the password itself."),
            tool_version="1.0.0",
            input_types={
                "password": "str - The password to evaluate (at most 1024 characters; the first 100 are analysed).",
                "check_breaches": "bool - Also count appearances in known breaches via HIBP Pwned Passwords "
                                  "(default False).",
                "user_inputs": "list[str] - Optional personal words to penalise (name, username, email, site), "
                               "e.g. ['alice', 'alice@example.com'].",
            },
            output_type=("dict - {'password_masked', 'length', 'score' (0-4), 'strength', 'guesses_log10', "
                         "'entropy': {...}, 'crack_times': {scenario: {seconds, display, attacker}}, 'patterns': "
                         "[{pattern, position, length, explanation}], 'warning', 'suggestions', 'breach_check'?}; "
                         "{'error': ...} on failure."),
            demo_commands=[
                {"command": 'execution = tool.execute(password="Summer2024!")',
                 "description": "Rate a typical human-chosen password."},
                {"command": 'execution = tool.execute(password="correct horse battery staple", check_breaches=True)',
                 "description": "Rate a passphrase and check it against known breaches."},
                {"command": 'execution = tool.execute(password="alice1990", user_inputs=["Alice", '
                            '"alice@example.com"])',
                 "description": "Penalise personal information."},
            ],
            user_metadata={
                "limitation": ("An estimate from small embedded word lists (about 300 common passwords, 900 words "
                               "and names): words missing from them count as random letters, so some passwords "
                               "rate stronger than they are. English-centric. The breach check needs network access "
                               "to api.pwnedpasswords.com."),
                "best_practice": ("Use check_breaches=True for passwords that matter; treat a breached password as "
                                  "unusable whatever its score. Prefer long passphrases of random words and a "
                                  "password manager. Avoid sending real passwords you still use."),
            },
        )

    def execute(self, password: Any = "", check_breaches: Any = False, user_inputs: Any = None) -> Dict[str, Any]:
        password = "" if password is None else str(password)
        if password == "":
            return error_result("Give password='...' to evaluate.")
        if len(password) > MAX_PASSWORD_CHARS:
            return error_result(f"The password is {len(password)} characters; at most {MAX_PASSWORD_CHARS} are "
                                "supported.")
        notes: List[str] = []
        analysed = password[:ANALYZE_CHARS]
        if len(password) > ANALYZE_CHARS:
            notes.append(f"Only the first {ANALYZE_CHARS} characters were analysed; the estimate is a lower bound.")
        user_ranks = _user_input_ranks(user_inputs)
        analysis = _most_guessable(analysed, _all_matches(analysed, user_ranks))
        guesses = analysis["guesses"]
        sequence = analysis["sequence"]
        score = _score(guesses)
        log10 = math.log10(guesses) if guesses > 0 else 0.0
        counts, pool = _character_classes(password)

        patterns = [{"pattern": m["pattern"], "position": [m["i"], m["j"]], "length": len(m["token"]),
                     "guesses_log10": round(math.log10(max(1, m["guesses"])), 2), "explanation": _describe(m)}
                    for m in sequence]
        warnings: List[str] = []
        suggestions: List[str] = []
        main_warning = ""
        meaningful = [m for m in sequence if m["pattern"] != "bruteforce"]
        if score <= 2:
            if meaningful:
                longest = max(meaningful, key=lambda m: len(m["token"]))
                for m in [longest] + [m for m in meaningful if m is not longest]:
                    warning, tips = _match_feedback(m, len(sequence) == 1)
                    if warning and warning not in warnings:
                        warnings.append(warning)
                    suggestions.extend(t for t in tips if t not in suggestions)
                main_warning = warnings[0] if warnings else ""
            suggestions.insert(0, "Add another word or two. Uncommon words are better.")
            if len(password) < 12:
                suggestions.append("Make it longer: 12+ characters, or a passphrase of 4+ random words, adds far more "
                                   "strength than symbols or capitals.")
        result: Dict[str, Any] = {
            "password_masked": _mask(password),
            "length": len(password),
            "character_classes": counts,
            "score": score,
            "strength": STRENGTH_LABELS[score],
            "guesses_log10": round(log10, 2),
            "entropy": {
                "estimated_bits": round(log10 * math.log2(10), 1),
                "naive_charset_bits": round(len(password) * math.log2(pool), 1) if pool else 0.0,
                "charset_pool_size": pool,
                "note": ("estimated_bits is log2 of the guesses the pattern analysis needs; naive_charset_bits "
                         "assumes every character was random and overstates human-chosen passwords."),
            },
            "crack_times": {
                name: {"seconds": float(f"{guesses / rate:.3g}"), "display": _display_time(guesses / rate),
                       "attacker": text}
                for name, (rate, text) in ATTACK_RATES.items()
            },
            "patterns": patterns[:40],
            "warning": main_warning,
            "warnings": warnings,
            "suggestions": suggestions,
        }
        if _to_bool(check_breaches):
            result["breach_check"] = self._breach_check(password, result)
        result["notes"] = notes + ["The password is never returned; patterns show positions, not text."]
        return result

    @staticmethod
    def _breach_check(password: str, result: Dict[str, Any]) -> Dict[str, Any]:
        try:
            count = _pwned_count(password)
        except ToolError as exc:
            return {"checked": False, "error": f"Breach check failed: {exc}"}
        check: Dict[str, Any] = {
            "checked": True, "breach_count": count, "pwned": count > 0,
            "source": "https://haveibeenpwned.com/Passwords",
            "method": "k-anonymity: only the first 5 hex characters of the SHA-1 hash were sent (padded response).",
        }
        if count:
            result["pattern_score"] = result["score"]
            result["score"] = 0
            result["strength"] = STRENGTH_LABELS[0]
            warning = (f"This password appears {count:,} times in known data breaches; attackers try these first. "
                       "Do not use it anywhere.")
            result["warnings"].insert(0, warning)
            result["warning"] = warning
            result["suggestions"].insert(0, "Choose a new, unique password (a password manager can generate one).")
            check["note"] = "The score was lowered to 0 because breached passwords are in attackers' wordlists."
        return check
