"""M03 takes its callers from Platform_Core's identity, and so from the shell's signed X-Identity.

Before this, every route read `X-Candidate-Id` itself, so with the shell in front of it anyone who
could reach the port could be any student and read their repositories (FINDINGS B2).
"""

import base64
import hashlib
import hmac
import json
import time

import pytest
from ai_core import identity
from fastapi.testclient import TestClient

from gh_analyzer import agents_app, api
from gh_analyzer.service import AnalyzerService

SECRET = "m" * 32


def signed(role, sub, secret=SECRET):
    body = base64.urlsafe_b64encode(json.dumps({"role": role, "sub": sub, "exp": int(time.time()) + 30}).encode()).rstrip(b"=").decode()
    mac = hmac.new(secret.encode(), f"v1.{body}".encode(), hashlib.sha256).digest()
    return {"X-Identity": f"v1.{body}." + base64.urlsafe_b64encode(mac).rstrip(b"=").decode()}


@pytest.fixture(autouse=True)
def clean_identity(monkeypatch):
    monkeypatch.setattr(identity, "AUTH_MODE", "dev")
    monkeypatch.delenv("IDENTITY_SECRET", raising=False)
    monkeypatch.delenv("AI_REQUIRE_SIGNED_IDENTITY", raising=False)
    identity.set_resolver(None)
    yield
    identity.set_resolver(None)


def make(tmp_path, factory=api.create_app):
    return TestClient(factory(AnalyzerService(tmp_path / "store", sync=True)))


def test_a_signed_student_is_that_student(tmp_path, monkeypatch):
    monkeypatch.setenv("IDENTITY_SECRET", SECRET)
    client = make(tmp_path)
    assert client.get("/v1/repos", headers=signed("student", "cand-1")).status_code == 200


def test_plain_headers_name_nobody_once_a_secret_is_set(tmp_path, monkeypatch):
    monkeypatch.setenv("IDENTITY_SECRET", SECRET)
    client = make(tmp_path)
    assert client.get("/v1/repos", headers={"X-Candidate-Id": "cand-1"}).status_code == 401
    assert client.get("/v1/repos", headers={"X-Role": "admin", "X-Candidate-Id": "cand-1"}).status_code == 401


def test_a_forged_identity_is_nobody(tmp_path, monkeypatch):
    monkeypatch.setenv("IDENTITY_SECRET", SECRET)
    client = make(tmp_path)
    assert client.get("/v1/repos", headers=signed("student", "cand-1", "z" * 32)).status_code == 401
    assert client.get("/v1/repos").status_code == 401


def test_a_repo_belongs_to_the_signed_student_not_to_a_header(tmp_path, monkeypatch):
    monkeypatch.setenv("IDENTITY_SECRET", SECRET)
    svc = AnalyzerService(tmp_path / "store", sync=True)
    client = TestClient(api.create_app(svc))
    mine, theirs = signed("student", "cand-1"), signed("student", "cand-2")
    assert client.get("/v1/repos", headers=mine).json()["repos"] == []
    # naming the owner in a plain header must not change who is asking
    spoof = {**theirs, "X-Candidate-Id": "cand-1"}
    assert client.get("/v1/repos", headers=spoof).status_code == 200
    assert svc.mine("cand-2") == [] and svc.mine("cand-1") == []


def test_the_agents_app_resolves_callers_the_same_way(tmp_path, monkeypatch):
    monkeypatch.setenv("IDENTITY_SECRET", SECRET)
    client = make(tmp_path, agents_app.create_app)
    assert client.get("/v1/github/pr-helper/status", headers=signed("student", "cand-1")).status_code == 200
    assert client.get("/v1/github/pr-helper/status", headers={"X-Candidate-Id": "cand-1"}).status_code == 401


def test_a_laptop_without_a_secret_still_trusts_headers(tmp_path):
    client = make(tmp_path)
    assert client.get("/v1/repos", headers={"X-Candidate-Id": "cand-1"}).status_code == 200


def test_a_deployment_that_requires_it_does_not_boot_without_it(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_REQUIRE_SIGNED_IDENTITY", "1")
    with pytest.raises(RuntimeError, match="IDENTITY_SECRET"):
        make(tmp_path)
