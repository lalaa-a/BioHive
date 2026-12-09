"""Hosting the API: tokens, sessions, roles, the guessing limit, local mode and security headers."""
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from biohive_api import server
from biohive_api.auth import COOKIE, MAX_FAILURES, Auth, is_local_host

OP, VIEW = "operator-token-0123456789", "viewer-token-0123456789"


@pytest.fixture()
def hosted(monkeypatch):
    monkeypatch.setattr(server, "AUTH", Auth(OP, VIEW))
    server.runner.reset(1, "BIOHIVE")
    server.runner.paused = True
    with TestClient(server.app, client=("203.0.113.7", 50000)) as c:      # a remote browser
        yield c


def login(c, token):
    return c.post("/api/login", json={"token": token})


def test_tokens_are_checked_at_start():
    assert not Auth.from_env({}).enabled
    assert Auth.from_env({"BIOHIVE_TOKEN": OP, "BIOHIVE_VIEW_TOKEN": VIEW}).viewer == VIEW
    assert not Auth.from_env({"FORWARDED_ALLOW_IPS": "127.0.0.1"}).enabled
    for env in [{"BIOHIVE_TOKEN": "short"}, {"BIOHIVE_VIEW_TOKEN": VIEW},
                {"BIOHIVE_TOKEN": OP, "BIOHIVE_VIEW_TOKEN": OP},
                {"FORWARDED_ALLOW_IPS": "*"}]:                          # a trusted proxy needs a token
        with pytest.raises(RuntimeError):
            Auth.from_env(env)


def test_nothing_but_the_sign_in_is_reachable_without_a_session(hosted):
    assert hosted.get("/api/state").status_code == 401
    assert hosted.post("/api/orders/random").status_code == 401
    assert hosted.get("/api/health").json() == {"ok": True}
    assert hosted.get("/api/session").json() == {"auth": True, "role": None}
    with pytest.raises(WebSocketDisconnect) as e:
        with hosted.websocket_connect("/api/stream") as ws:
            ws.receive_json()
    assert e.value.code == 1008


def test_an_operator_session_may_act_and_stream(hosted):
    r = login(hosted, OP)
    assert r.json() == {"role": "operator"}
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie
    assert hosted.get("/api/session").json() == {"auth": True, "role": "operator"}
    assert hosted.get("/api/state").status_code == 200
    assert hosted.post("/api/orders/random?n=1").status_code == 200
    with hosted.websocket_connect("/api/stream") as ws:
        assert ws.receive_json()["type"] == "backlog"
    hosted.post("/api/logout")
    assert hosted.get("/api/state").status_code == 401


def test_a_viewer_may_watch_but_not_act(hosted):
    assert login(hosted, VIEW).json() == {"role": "viewer"}
    assert hosted.get("/api/state").status_code == 200
    for path, body in [("/api/orders/random", None), ("/api/control", {"action": "pause"}),
                       ("/api/safety/stop", {"scope": "ALL"}), ("/api/commands", {"command": "DATABASE_DOWN"})]:
        assert hosted.post(path, json=body).status_code == 403, path


def test_scripts_use_a_bearer_token_and_forged_sessions_fail(hosted):
    assert hosted.get("/api/state", headers={"authorization": f"Bearer {OP}"}).status_code == 200
    assert hosted.get("/api/state", headers={"authorization": "Bearer wrong-token-0123456789"}).status_code == 401
    auth = Auth(OP, VIEW)
    forged = auth.issue("viewer").replace("viewer.", "operator.", 1)      # a viewer promoting itself
    expired = auth.issue("operator", now=0)
    for value in (forged, expired, "operator.9999999999.00", "garbage"):
        hosted.cookies.set(COOKIE, value)
        assert hosted.get("/api/state").status_code == 401, value
    assert Auth("another-token-0123456789").role_for_session(auth.issue("operator")) is None   # a changed token


def test_guessing_is_limited_per_address(hosted):
    for _ in range(MAX_FAILURES):
        assert login(hosted, "wrong-token-0123456789").status_code == 401
    assert login(hosted, OP).status_code == 429                 # even the right token, until the window passes


def test_bearer_guesses_count_toward_the_limit(hosted):
    for _ in range(MAX_FAILURES):
        assert hosted.get("/api/state", headers={"authorization": "Bearer guess-0123456789abcdef"}).status_code == 401
    assert hosted.get("/api/state", headers={"authorization": f"Bearer {OP}"}).status_code == 401


def test_malformed_credentials_are_refused_not_crashed_on(hosted):
    for value in ("operator.\u00b2\u00b2.ab", "operator.99999999999999999999.ab", "operator.9999999999.\u00e9\u00e9", "..", ""):
        raw = f"{COOKIE}={value}".encode("latin-1")             # bytes a browser library would refuse to send
        assert hosted.get("/api/state", headers={"cookie": raw}).status_code == 401, value
    lone_surrogate = b'{"token": "\\ud800-not-a-token-0123456789"}'      # valid JSON, not valid text
    r = hosted.post("/api/login", content=lone_surrogate, headers={"content-type": "application/json"})
    assert r.status_code in (401, 422)


def test_local_mode_answers_only_this_machine(monkeypatch):
    monkeypatch.setattr(server, "AUTH", Auth())
    with TestClient(server.app, client=("203.0.113.7", 50000)) as remote:
        assert remote.get("/api/state").status_code == 403
        assert remote.get("/").status_code == 403
    with TestClient(server.app, base_url="http://localhost:8000", client=("127.0.0.1", 50000)) as local:
        assert local.get("/api/session").json() == {"auth": False, "role": "operator"}
        assert local.get("/api/state").status_code == 200
        # DNS rebinding: a page on another site, its name pointed at 127.0.0.1, still sends its own Host.
        r = local.post("/api/control", json={"action": "pause"},
                       headers={"host": "evil.example:8000", "origin": "http://evil.example:8000"})
        assert r.status_code == 403
    assert is_local_host("[::1]:8000") and is_local_host("LOCALHOST") and not is_local_host("127.0.0.1.evil.example")


def test_health_fails_while_the_simulation_is_stopped_by_an_error(hosted, monkeypatch):
    monkeypatch.setattr(server.runner, "error", "RuntimeError: boom")
    assert hosted.get("/api/health").status_code == 503


def test_security_headers_and_bounded_requests(hosted):
    r = hosted.get("/api/health")
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert r.headers["x-content-type-options"] == "nosniff" and r.headers["cache-control"] == "no-store"
    login(hosted, OP)
    assert hosted.post("/api/orders/random?n=100000").status_code == 422
