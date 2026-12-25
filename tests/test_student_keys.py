"""The architecture summary of a student's repository is written on their own Groq key."""

import pytest
from ai_core import student_keys

from gh_analyzer.model_client import OpenAICompatClient
from gh_analyzer.service import AnalyzerService

SAVED = {"asha": "gsk_asha", "ben": "gsk_ben"}


@pytest.fixture(autouse=True)
def keys(monkeypatch):
    monkeypatch.delenv("STUDENT_KEYS", raising=False)
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    monkeypatch.setattr(student_keys, "_fetch", lambda who: student_keys.Lookup(
        key=SAVED.get(who), reason="" if who in SAVED else "none_saved"))
    student_keys.forget()
    yield
    student_keys.forget()


def service(tmp_path, **options):
    return AnalyzerService(tmp_path, sync=True, summary_client=OpenAICompatClient("gsk_platform", timeout=12, max_attempts=1, **options))


def test_each_student_pays_with_their_own_key(tmp_path):
    s = service(tmp_path)
    assert [s._summary_for(who)._api_key for who in ("asha", "ben", "cara")] == ["gsk_asha", "gsk_ben", "gsk_platform"]
    assert s._summary_client._api_key == "gsk_platform"
    assert (s._summary_for("asha")._timeout, s._summary_for("asha")._max_attempts) == (12, 1)


def test_required_uses_no_key_but_theirs(tmp_path, monkeypatch):
    monkeypatch.setenv("STUDENT_KEYS", "required")
    s = service(tmp_path)
    assert s._summary_for("asha")._api_key == "gsk_asha"
    assert s._summary_for("cara") is None
    assert service(tmp_path / "other", base_url="https://models.example.com/v1")._summary_for("asha") is None


def test_no_summary_model_stays_off(tmp_path):
    assert AnalyzerService(tmp_path, sync=True)._summary_for("asha") is None
