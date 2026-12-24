import base64
import hashlib
import hmac
import json
import uuid

import pytest

from tooler.tools.extra import _common, se_identity
from tooler.tools.extra.se_identity import JWT_Decoder_Tool, Password_Strength_Tool, UUID_Tool


@pytest.fixture(autouse=True)
def _clear_cache():
    _common.clear_cache()
    yield
    _common.clear_cache()


def b64(data):
    raw = data if isinstance(data, bytes) else json.dumps(data).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def make_jwt(payload, secret="s3cret-key-that-is-at-least-32-bytes!", alg="HS256", header=None):
    head = b64(header or {"alg": alg, "typ": "JWT"})
    body = b64(payload)
    digest = {"HS256": hashlib.sha256, "HS384": hashlib.sha384, "HS512": hashlib.sha512}.get(alg)
    sig = b64(hmac.new(secret.encode(), f"{head}.{body}".encode(), digest).digest()) if digest else ""
    return f"{head}.{body}.{sig}"


def strings(value):
    if isinstance(value, dict):
        return [s for v in value.values() for s in strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in strings(v)]
    return [value] if isinstance(value, str) else []


@pytest.mark.parametrize("cls", [JWT_Decoder_Tool, UUID_Tool, Password_Strength_Tool])
def test_cards(cls):
    tool = cls()
    assert tool.tool_name == cls.__name__
    assert tool.tool_category in _common.CATEGORIES
    assert cls.load_with_all is False
    assert tool.demo_commands and all(d["command"].startswith("execution = tool.execute(") for d in tool.demo_commands)
    json.dumps(tool.get_metadata())


# --------------------------------------------------------------------------- JWT
def test_jwt_valid_hs256_with_secret_not_echoed():
    secret = "s3cret-key-that-is-at-least-32-bytes!"
    token = make_jwt({"iss": "https://auth.example.com", "sub": "42", "aud": "api", "iat": 1700000000,
                      "exp": 1700003600, "scope": "read"}, secret=secret)
    result = JWT_Decoder_Tool().execute(token="Bearer " + token, secret=secret, now=1700001000)
    assert result["type"] == "JWS (signed JWT)"
    assert result["algorithm"]["family"] == "HMAC"
    assert result["signature"]["verified"] is True and result["signature"]["status"] == "valid"
    assert result["validity"]["status"] == "valid"
    assert result["validity"]["expires_in_seconds"] == 2600
    assert result["claims"]["exp"]["iso"] == "2023-11-14T23:13:20Z"
    assert any(c["name"] == "scope" and "meaning" in c for c in result["other_claims"])
    assert secret not in json.dumps(result)


def test_jwt_wrong_secret_and_expired():
    token = make_jwt({"exp": 1700000000}, secret="right-secret-right-secret-right-secret")
    result = JWT_Decoder_Tool().execute(token=token, secret="wrong", now="2024-01-01T00:00:00Z")
    assert result["signature"]["verified"] is False
    assert result["validity"]["status"] == "expired"
    assert result["validity"]["expired_seconds_ago"] > 0


def test_jwt_not_yet_valid_and_base64_secret():
    key = b"k" * 32
    head, body = b64({"alg": "HS512"}), b64({"nbf": 2000000000, "exp": 2000003600})
    sig = b64(hmac.new(key, f"{head}.{body}".encode(), hashlib.sha512).digest())
    result = JWT_Decoder_Tool().execute(token=f"{head}.{body}.{sig}", secret=base64.b64encode(key).decode(),
                                        secret_encoding="base64", now=1999999000)
    assert result["signature"]["verified"] is True
    assert result["validity"]["status"] == "not yet valid"


def test_jwt_alg_none_and_risky_headers():
    token = make_jwt({"sub": "admin"}, header={"alg": "none", "jku": "https://evil.example/keys"}, alg="none")
    result = JWT_Decoder_Tool().execute(token=token)
    assert result["type"] == "unsecured JWT"
    text = " ".join(result["warnings"])
    assert "'none'" in text and "jku" in text and "exp" in text


def test_jwt_rs256_with_secret_not_verifiable():
    token = f"{b64({'alg': 'RS256', 'kid': 'abc'})}.{b64({'exp': 1})}.{b64(b'x' * 256)}"
    result = JWT_Decoder_Tool().execute(token=token, secret="whatever")
    assert result["key_id"] == "abc"
    assert result["signature"]["verified"] is None
    assert "public key" in result["signature"]["note"]


def test_jwt_jwe_and_errors():
    jwe = ".".join([b64({"alg": "RSA-OAEP-256", "enc": "A256GCM"}), b64(b"k" * 256), b64(b"i" * 12), b64(b"c" * 40),
                    b64(b"t" * 16)])
    result = JWT_Decoder_Tool().execute(token=jwe)
    assert result["type"] == "JWE (encrypted)" and result["ciphertext_bytes"] == 40
    assert "error" in JWT_Decoder_Tool().execute(token="")
    assert "error" in JWT_Decoder_Tool().execute(token="a.b")
    assert "error" in JWT_Decoder_Tool().execute(token="!!!.e30.sig")
    assert "error" in JWT_Decoder_Tool().execute(token=f"{b64(b'not json')}.e30.sig")
    assert "error" in JWT_Decoder_Tool().execute(token=make_jwt({}), now="yesterday-ish")


# --------------------------------------------------------------------------- UUID
def test_uuid_generate_v4_and_coercion():
    result = UUID_Tool().execute(action="generate", version="v4", count="3", uppercase="true")
    assert result["count"] == 3
    assert all(uuid.UUID(u).version == 4 and u == u.upper() for u in result["uuids"])
    assert UUID_Tool().execute(count=500)["count"] == 100


def test_uuid_v7_monotonic_and_time():
    result = UUID_Tool().execute(version=7, count=100)
    ids = result["uuids"]
    assert ids == sorted(ids) and len(set(ids)) == 100
    assert all(uuid.UUID(u).version == 7 for u in ids)
    batch = se_identity._uuid7_batch(5, now_ms=1645557742000)
    assert [str(u) for u in batch] == sorted(str(u) for u in batch)
    assert UUID_Tool().execute(action="inspect", value=str(batch[0]))["timestamp"] == "2022-02-22T19:22:22Z"


def test_uuid_v1_v6_random_node_and_name_based():
    for version in (1, 6):
        info = UUID_Tool().execute(action="inspect", value=UUID_Tool().execute(version=version)["uuids"][0])
        assert info["version"] == version and info["node_kind"].startswith("random")
    v5 = UUID_Tool().execute(version=5, namespace="dns", name="python.org", count=3)
    assert v5["uuids"] == ["886313e1-3b8a-5372-9b90-0c9aee199e5d"]
    v3 = UUID_Tool().execute(version=3, namespace=str(uuid.NAMESPACE_URL), name="https://example.com")
    assert v3["uuids"] == [str(uuid.uuid3(uuid.NAMESPACE_URL, "https://example.com"))]
    assert "error" in UUID_Tool().execute(version=5, namespace="dns")
    assert "error" in UUID_Tool().execute(version=5, namespace="nope", name="x")
    assert "error" in UUID_Tool().execute(version=9)
    assert "error" in UUID_Tool().execute(action="explode")


def test_uuid_inspect_rfc_vectors_and_specials():
    tool = UUID_Tool()
    assert tool.execute(action="inspect", value="C232AB00-9414-11EC-B3C8-9F6BDECED846")["timestamp"] == \
        "2022-02-22T19:22:22Z"
    v6 = tool.execute(action="inspect", value="urn:uuid:1EC9414C-232A-6B00-B3C8-9F6BDECED846")
    assert v6["version"] == 6 and v6["timestamp"] == "2022-02-22T19:22:22Z"
    assert tool.execute(action="inspect", value=str(uuid.UUID(int=0)))["special"] == "nil"
    assert tool.execute(action="inspect", value="ffffffff-ffff-ffff-ffff-ffffffffffff")["special"] == "max"
    many = tool.execute(action="inspect", value="886313e1-3b8a-5372-9b90-0c9aee199e5d, not-a-uuid")
    assert many["count"] == 2 and many["results"][0]["version"] == 5 and "error" in many["results"][1]
    assert "error" in tool.execute(action="inspect", value="xyz")
    assert "error" in tool.execute(action="inspect")


def test_ulid_generate_and_inspect():
    result = UUID_Tool().execute(action="ulid", count=50)
    assert result["ulids"] == sorted(result["ulids"]) and len(set(result["ulids"])) == 50
    assert all(len(u) == 26 for u in result["ulids"])
    info = UUID_Tool().execute(action="inspect", value="01ARYZ6S41TSV4RRFFQ69G5FAV")
    assert info["kind"] == "ULID" and info["timestamp_unix_ms"] == 1469918176385
    assert "error" in UUID_Tool().execute(action="inspect", value="81ARYZ6S41TSV4RRFFQ69G5FAV")


# --------------------------------------------------------------------------- Password
@pytest.mark.parametrize("password,max_score,pattern", [
    ("password", 0, "dictionary"),
    ("qwerty", 0, "dictionary"),
    ("zxcvbnm,./", 1, "spatial"),
    ("aaaaaaaa", 0, "repeat"),
    ("abcdefghij", 0, "sequence"),
    ("01/01/1990", 1, "date"),
    ("p@ssw0rd", 0, "dictionary"),
])
def test_password_weak_patterns(password, max_score, pattern):
    result = Password_Strength_Tool().execute(password=password)
    assert result["score"] <= max_score
    assert pattern in [p["pattern"] for p in result["patterns"]]
    assert result["warning"] and result["suggestions"]
    assert password not in strings(result)


def test_password_strong_and_details():
    strong = Password_Strength_Tool().execute(password="correcthorsebatterystaple")
    assert strong["score"] == 4 and strong["password_masked"] == "c" + "*" * 23 + "e"
    random_pw = Password_Strength_Tool().execute(password="Xk9#mQ2!pLz7")
    assert random_pw["score"] == 4
    assert random_pw["character_classes"] == {"lowercase": 4, "uppercase": 3, "digits": 3, "symbols": 2,
                                              "spaces": 0, "other": 0}
    assert random_pw["entropy"]["naive_charset_bits"] > random_pw["entropy"]["estimated_bits"] > 30
    times = random_pw["crack_times"]
    assert times["online_throttled"]["seconds"] > times["offline_fast_hash"]["seconds"]
    year = Password_Strength_Tool().execute(password="tiger2019")
    assert "year" in [p["pattern"] for p in year["patterns"]] or "date" in [p["pattern"] for p in year["patterns"]]


def test_password_user_inputs_and_errors():
    plain = Password_Strength_Tool().execute(password="zorblaxquent")
    personal = Password_Strength_Tool().execute(password="zorblaxquent", user_inputs="Zorblax, zorblax@example.com")
    assert personal["guesses_log10"] < plain["guesses_log10"]
    assert "error" in Password_Strength_Tool().execute(password="")
    assert "error" in Password_Strength_Tool().execute(password="x" * 2000)
    long_result = Password_Strength_Tool().execute(password="ab1!" * 50)
    assert long_result["length"] == 200 and any("first 100" in n for n in long_result["notes"])


def test_password_breach_check(monkeypatch):
    password = "Summer2024!"
    digest = hashlib.sha1(password.encode()).hexdigest().upper()
    calls = []

    def fake_get(url, params=None, headers=None, **kw):
        calls.append((url, headers, kw))
        return f"0000000000000000000000000000000000A:0\r\n{digest[5:]}:4242\r\n"

    monkeypatch.setattr(se_identity, "http_get", fake_get)
    result = Password_Strength_Tool().execute(password=password, check_breaches="yes")
    url, headers, kw = calls[0]
    assert url.endswith("/range/" + digest[:5]) and digest[5:] not in url
    assert headers == {"Add-Padding": "true"} and kw.get("as_json") is False
    assert result["breach_check"]["breach_count"] == 4242 and result["breach_check"]["pwned"] is True
    assert result["score"] == 0 and "4,242" in result["warning"]
    assert password not in json.dumps(result)


def test_password_breach_not_found_and_failure(monkeypatch):
    monkeypatch.setattr(se_identity, "http_get", lambda url, **kw: "ABCDEF:3\n")
    result = Password_Strength_Tool().execute(password="correcthorsebatterystaple", check_breaches=True)
    assert result["breach_check"]["breach_count"] == 0 and result["score"] == 4

    def failing(url, **kw):
        raise _common.ToolError("api.pwnedpasswords.com did not answer in time.")

    monkeypatch.setattr(se_identity, "http_get", failing)
    result = Password_Strength_Tool().execute(password="hunter2", check_breaches=True)
    assert result["breach_check"]["checked"] is False and "error" in result["breach_check"]
    assert "score" in result
