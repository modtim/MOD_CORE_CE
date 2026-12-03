"""NB-REPAIR-ARTIFACTS-401 - a 401 on the stage's repair call gets a plain
message, not a bare HTTPError traceback."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "stages"))

import test_and_repair_one_variant as tar  # noqa: E402


class _Resp:
    def __init__(self, code, body=None):
        self.status_code = code
        self._body = body or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            raise requests.exceptions.HTTPError(f"{self.status_code} Client Error")

    def json(self):
        return self._body


def _call():
    return tar._call_repair_endpoint(
        "http://api:80", "tok", 13, "inner", 1, {"exit_code": 1}, None, {})


def test_401_raises_plain_credential_message(monkeypatch):
    monkeypatch.setattr(tar.requests, "post", lambda *a, **k: _Resp(401))
    with pytest.raises(tar.RepairCredentialRejected) as ei:
        _call()
    msg = str(ei.value)
    assert "expired" in msg and "Re-run the build" in msg and "401 Client Error" not in msg


def test_ok_response_unchanged(monkeypatch):
    monkeypatch.setattr(tar.requests, "post", lambda *a, **k: _Resp(200, {"accepted": True}))
    assert _call() == {"accepted": True}


def test_other_errors_still_raise_http_error(monkeypatch):
    import requests
    monkeypatch.setattr(tar.requests, "post", lambda *a, **k: _Resp(500))
    with pytest.raises(requests.exceptions.HTTPError):
        _call()
