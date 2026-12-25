"""The service and HTTP layer end to end: intake -> snapshot -> analysis -> confirmation -> gate, over the real routes."""

import json

import pytest
from fastapi.testclient import TestClient

from gh_analyzer import guard, intake, snapshot
from gh_analyzer.api import create_app
from gh_analyzer.service import AnalyzerService
from test_pipeline_safety import A, B, build, KEY

H = {"X-Candidate-Id": "cand-1"}


@pytest.fixture
def stack(tmp_path, tmp_repo):
    repo = build(tmp_repo)
    svc = AnalyzerService(tmp_path / "store", sync=True, local_paths=True)
    return TestClient(create_app(svc)), svc, repo


def submit(client, repo, **extra):
    r = client.post("/v1/repos", json={"url": str(repo), **extra}, headers=H)
    assert r.status_code == 202, r.text
    return r.json()["id"]


def test_submit_returns_202_and_the_read_is_a_student_safe_payload(stack):
    client, svc, repo = stack
    rid = submit(client, repo)
    r = client.get(f"/v1/repos/{rid}", headers=H)
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ready" and len(body["pinned_sha"]) == 12
    assert body["inventory"]["analysed_files"] >= 3 and "private" not in body
    assert guard.problems(body) == []


def test_health_answers_without_a_candidate(stack):
    client, _, _ = stack
    r = client.get("/health")
    assert r.status_code == 200 and r.json()["module"] == "M03"


def test_every_route_needs_a_candidate_and_a_repo_belongs_to_its_owner(stack):
    client, svc, repo = stack
    rid = submit(client, repo)
    assert client.get(f"/v1/repos/{rid}").status_code == 401
    assert client.get(f"/v1/repos/{rid}", headers={"X-Candidate-Id": "someone-else"}).status_code == 404
    assert client.get(f"/v1/repos/{rid}/security-notices", headers={"X-Candidate-Id": "someone-else"}).status_code == 404
    assert client.delete(f"/v1/repos/{rid}", headers={"X-Candidate-Id": "someone-else"}).status_code == 404


def test_identities_must_be_confirmed_before_a_share_exists_FR_3_6(stack):
    client, svc, repo = stack
    rid = submit(client, repo)
    before = client.get(f"/v1/repos/{rid}", headers=H).json()["contribution"]
    assert before["range"] is None and before["identity_candidates"]
    opts = client.get(f"/v1/repos/{rid}/identities", headers=H).json()
    assert {c["email"] for c in opts["candidates"]} == {"asha@example.com", "ben@example.com"}
    bad = client.post(f"/v1/repos/{rid}/identities/confirm", json={"emails": ["nobody@nowhere.dev"]}, headers=H)
    assert bad.status_code == 400 and bad.json()["error"]["code"] == "identity"
    empty = client.post(f"/v1/repos/{rid}/identities/confirm", json={"emails": []}, headers=H)
    assert empty.status_code == 400
    ok = client.post(f"/v1/repos/{rid}/identities/confirm", json={"emails": ["ASHA@example.com"]}, headers=H)
    assert ok.status_code == 200
    lo, hi = ok.json()["contribution"]["range"]
    assert 0 < lo < hi <= 1
    assert ok.json()["identities_confirmed"] == ["asha@example.com"]


def test_identity_suggestions_come_from_hints_but_nothing_is_chosen_for_the_student(stack):
    client, svc, repo = stack
    rid = submit(client, repo, hints=["Asha"])
    opts = client.get(f"/v1/repos/{rid}/identities", headers=H).json()
    assert opts["suggested"] == ["asha@example.com"] and opts["confirmed"] == []


def test_confirming_re_reads_the_pinned_snapshot_instead_of_analysing_from_scratch(stack):
    client, svc, repo = stack
    rid = submit(client, repo)
    sha = client.get(f"/v1/repos/{rid}", headers=H).json()["pinned_sha"]
    client.post(f"/v1/repos/{rid}/identities/confirm", json={"emails": ["asha@example.com"]}, headers=H)
    assert client.get(f"/v1/repos/{rid}", headers=H).json()["pinned_sha"] == sha        # EC-3.8


def test_the_same_commit_is_analysed_once_per_candidate(tmp_path, tmp_repo):
    repo = build(tmp_repo)
    svc = AnalyzerService(tmp_path / "store", sync=True, local_paths=True)
    sha = snapshot.git(repo, "rev-parse", "HEAD").strip()

    class Fixed(intake.GitHubClient):
        def check_repo(self, owner, name): return {"default_branch": "main"}
        def head_sha(self, owner, name, branch=None): return sha

    fake = Fixed(transport=lambda *a, **k: (500, {}, None))
    svc._snapshotter = lambda target, workdir: snapshot.snapshot(str(repo))      # stands in for the clone
    first = svc.submit("c", "owner/proj", client=fake)
    second = svc.submit("c", "owner/proj", client=fake)
    other = svc.submit("d", "owner/proj", client=fake)
    assert first.id == second.id and second.cached and svc.analyses_run == 2        # one for c, one for d
    assert other.id != first.id


def test_questions_decisions_and_depth_filter(stack):
    client, svc, repo = stack
    rid = submit(client, repo)
    d = client.get(f"/v1/repos/{rid}/decisions", headers=H).json()["decisions"]
    assert len(d) >= 5 and all(x["path"] and x["line_start"] >= 1 for x in d)
    q = client.get(f"/v1/repos/{rid}/questions?depth=2", headers=H).json()["questions"]
    assert q and {x["depth"] for x in q} == {2}
    assert client.get(f"/v1/repos/{rid}/questions?depth=9", headers=H).status_code == 422


def test_understanding_confirmation_records_acceptance_for_AC_3_7(stack):
    client, svc, repo = stack
    rid = submit(client, repo)
    assert client.post(f"/v1/repos/{rid}/understanding/confirm", json={}, headers=H).json()["accepted_without_correction"] is True
    r = client.post(f"/v1/repos/{rid}/understanding/confirm", json={"corrected_summary": "It is a Flask app that trains a model."}, headers=H)
    assert r.json()["accepted_without_correction"] is False and "Flask" in r.json()["correction"]
    assert svc.metrics()["understanding_confirmed"] == 1


def test_explain_gate_needs_identity_then_picks_a_function_the_student_wrote_FR_3_12(stack):
    client, svc, repo = stack
    rid = submit(client, repo)
    first = client.post(f"/v1/repos/{rid}/explain-gate", headers=H).json()
    assert first["available"] is False and "Confirm which commits" in first["reason"]
    client.post(f"/v1/repos/{rid}/identities/confirm", json={"emails": ["asha@example.com"]}, headers=H)
    g = client.post(f"/v1/repos/{rid}/explain-gate", headers=H).json()
    assert g["available"] and g["path"] == "train.py" and g["function"] == "run"
    assert g["seconds"] == 90 and g["scored"] is False and g["coaching_only"] is True
    assert "speak" in g["input_modes"] and "type" in g["input_modes"]          # typing is offered (accessibility)
    assert "train_test_split" in g["code"] and g["citation"] == "train.py:6"
    assert client.post(f"/v1/repos/{rid}/explain-gate/rating", json={"session_id": g["session_id"], "useful": True}, headers=H).status_code == 200
    assert svc.metrics()["gate_useful"] == 1


def test_explain_gate_does_not_pick_code_someone_else_wrote(tmp_path, tmp_repo):
    repo = build(tmp_repo)
    svc = AnalyzerService(tmp_path / "store", sync=True, local_paths=True)
    client = TestClient(create_app(svc))
    rid = submit(client, repo)
    client.post(f"/v1/repos/{rid}/identities/confirm", json={"emails": ["ben@example.com"]}, headers=H)
    g = client.post(f"/v1/repos/{rid}/explain-gate", headers=H).json()
    assert g["available"] is False and "skip this step" in g["reason"]


def test_secrets_reach_only_the_owner_via_security_notices_never_the_read(stack):
    client, svc, repo = stack
    rid = submit(client, repo)
    everything = json.dumps([client.get(f"/v1/repos/{rid}", headers=H).json(),
                             client.get(f"/v1/repos/{rid}/decisions", headers=H).json(),
                             client.get(f"/v1/repos/{rid}/questions", headers=H).json()])
    assert KEY not in everything and "sk-proj" not in everything
    notes = client.get(f"/v1/repos/{rid}/security-notices", headers=H).json()["notices"]
    assert notes and KEY not in json.dumps(notes)                              # a notice, not the value


def test_delete_removes_the_record_and_the_stored_snapshot(tmp_path, tmp_repo):
    repo = build(tmp_repo)
    svc = AnalyzerService(tmp_path / "store", sync=True, local_paths=True)
    client = TestClient(create_app(svc))
    rid = submit(client, repo)
    assert client.delete(f"/v1/repos/{rid}", headers=H).status_code == 204
    assert client.get(f"/v1/repos/{rid}", headers=H).status_code == 404
    assert repo.exists()                                                       # a local folder is never deleted


def test_a_gist_a_user_page_and_junk_get_named_errors_EC_3_14(stack):
    client, svc, repo = stack
    for url, word in [("https://gist.github.com/x/abc", "gist"), ("https://github.com/someone", "user or organisation"), ("???", "could not read")]:
        r = client.post("/v1/repos", json={"url": url}, headers=H)
        assert r.status_code == 400 and word in r.json()["error"]["message"]
        assert "continue_without_repo" in r.json()["error"]["offer"]
    assert client.post("/v1/repos", json={}, headers=H).status_code == 422


def test_an_empty_repository_ends_in_the_no_repo_path_with_a_project_round_EC_3_1(tmp_path, tmp_repo):
    empty = tmp_path / "empty"
    empty.mkdir()
    snapshot.git(empty, "init", "-q", "-b", "main", check=False)
    svc = AnalyzerService(tmp_path / "store", sync=True, local_paths=True)
    client = TestClient(create_app(svc))
    rid = submit(client, empty)
    body = client.get(f"/v1/repos/{rid}", headers=H).json()
    assert body["status"] == "empty" and body["no_repo_path"]["affects_score"] is False
    assert len(body["project_round"]["questions"]) >= 4


def test_when_everything_fails_the_student_gets_the_no_repo_path_not_an_error_FR_3_18(tmp_path):
    def boom(target, workdir):
        raise RuntimeError("disk on fire")

    svc = AnalyzerService(tmp_path / "store", sync=True, local_paths=True, snapshotter=boom)
    client = TestClient(create_app(svc))
    rid = submit(client, "owner/name")
    body = client.get(f"/v1/repos/{rid}", headers=H).json()
    assert body["status"] == "failed" and "project round" in body["message"]
    assert body["project_round"]["questions"] and "disk on fire" not in json.dumps(body)       # no internals


def test_progress_is_streamed_as_server_sent_events(stack):
    client, svc, repo = stack
    rid = submit(client, repo)
    text = client.get(f"/v1/repos/{rid}/stream", headers=H).text
    stages = [d["stage"] for d in (json.loads(l[6:]) for l in text.splitlines() if l.startswith("data: ")) if "stage" in d]
    assert stages[0] == "started" and "contribution" in stages and stages[-1] == "ready"
    assert "event: done" in text


def test_the_api_fails_closed_if_a_payload_would_carry_a_forbidden_key():
    with pytest.raises(guard.LeakError):
        guard.assert_clean({"student": {"similarity": 0.9}})
    with pytest.raises(guard.LeakError):
        guard.assert_clean({"questions": [{"question": "Is this original work?"}]})
    guard.assert_clean({"decisions": [{"snippet": "original = load()"}]})          # the student's own code is not policed for words


def test_the_students_own_words_in_our_wording_are_not_a_verdict():
    """Their function, file, code, project and link are theirs; the wording around them is still checked."""
    code = "def authenticate_user(u):\n    return u.original_name"
    gate = {"read_aloud": "Function authenticate_user, in auth/login.py, lines 3 to 4. " + code.replace("\n", ". "),
            "function": "authenticate_user", "path": "auth/login.py", "code": code}
    assert guard.problems(gate) == []
    assert guard.problems({"student": {"message": "Could not clone github.com/asha/fake-news-detector: not found"}}) == []
    named = {"questions": [{"question": "Walk me through Fake News Detection.", "project": "Fake News Detection"}]}
    assert guard.problems(named) == []
    assert guard.problems({"question": "Is Fake News Detection original work?", "project": "Fake News Detection"})
    assert guard.problems({"message": "We doubt its authenticity."})


def test_my_repos_lists_what_each_analysed_repo_shows_to_its_owner_only(stack):
    """M22's project gaps read this: a goal's technologies against what the student's own repos use."""
    client, svc, repo = stack
    rid = submit(client, repo)
    mine = client.get("/v1/repos", headers=H)
    assert mine.status_code == 200
    (row,) = mine.json()["repos"]
    assert row["id"] == rid and row["status"] == "ready"
    assert set(row) >= {"languages", "frameworks", "has_tests", "has_ci", "has_dockerfile", "has_readme"}
    assert guard.problems(mine.json()) == []
    assert client.get("/v1/repos", headers={"X-Candidate-Id": "someone-else"}).json()["repos"] == []
    assert client.get("/v1/repos").status_code == 401


# ---- GitHub sign-in: the browser redirect cannot send X-Candidate-Id -------------------------------------------------

def _oauth_app(clock):
    from fastapi.testclient import TestClient
    from gh_analyzer import api, intake

    class Stub(intake.GitHubClient):
        def exchange_code(self, client_id, client_secret, code):
            return "tok-" + code

    app = api.create_app(client_id="cid", client_secret="sec", redirect_uri="http://x/cb", client_factory=Stub, clock=clock)
    return TestClient(app)


def test_authorize_returns_url_json_and_callback_needs_no_header():
    c = _oauth_app(lambda: 0.0)
    r = c.get("/v1/github/authorize", headers={"X-Candidate-Id": "u1"})
    assert r.status_code == 200
    url = r.json()["url"]
    assert url.startswith("https://github.com/login/oauth/authorize") and "scope" not in url
    state = url.split("state=")[1].split("&")[0]
    ok = c.get("/v1/github/callback", params={"code": "abc", "state": state})      # no header, as in a real redirect
    assert ok.status_code == 200 and ok.json()["connected"] is True


def test_browser_oauth_returns_to_the_picker_without_forwarding_the_code():
    c = _oauth_app(lambda: 0.0)
    url = c.get("/v1/github/authorize?browser=true", headers={"X-Candidate-Id": "u1"}).json()["url"]
    state = url.split("state=")[1].split("&")[0]
    response = c.get("/v1/github/callback", params={"code": "abc", "state": state}, follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/github?github=connected"


def test_callback_state_is_single_use_and_bound_to_the_candidate():
    c = _oauth_app(lambda: 0.0)
    state = c.get("/v1/github/authorize", headers={"X-Candidate-Id": "u1"}).json()["url"].split("state=")[1].split("&")[0]
    assert c.get("/v1/github/callback", params={"code": "a", "state": state}, headers={"X-Candidate-Id": "u2"}).status_code == 400
    assert c.get("/v1/github/callback", params={"code": "a", "state": state}).status_code == 400       # already used


def test_callback_state_expires():
    now = [0.0]
    c = _oauth_app(lambda: now[0])
    state = c.get("/v1/github/authorize", headers={"X-Candidate-Id": "u1"}).json()["url"].split("state=")[1].split("&")[0]
    now[0] = 601
    r = c.get("/v1/github/callback", params={"code": "a", "state": state})
    assert r.status_code == 400 and r.json()["error"]["code"] == "oauth_state"


def test_token_is_forgotten_after_its_ttl():
    now = [0.0]
    c = _oauth_app(lambda: now[0])
    state = c.get("/v1/github/authorize", headers={"X-Candidate-Id": "u1"}).json()["url"].split("state=")[1].split("&")[0]
    c.get("/v1/github/callback", params={"code": "a", "state": state})
    now[0] = 8 * 3600 + 1
    r = c.get("/v1/github/repos", headers={"X-Candidate-Id": "u1"})
    assert r.status_code == 401 and r.json()["error"]["code"] == "not_connected"


# ---- 2026-12-25: a folder on the server is not a target, and "Delete everything" reaches M03 --------------------


def test_a_path_on_the_server_is_not_a_repository(tmp_path, tmp_repo):
    """The analysis of a folder would hand its code back to whoever named it."""
    repo = build(tmp_repo)
    client = TestClient(create_app(AnalyzerService(tmp_path / "store", sync=True)))
    for body in ({"url": str(repo)}, {"repo_id": str(repo)}):
        r = client.post("/v1/repos", json=body, headers=H)
        assert r.status_code == 400 and r.json()["error"]["code"] == "not_a_repository"
    missing = client.post("/v1/repos", json={"url": str(tmp_path / "nothing-here")}, headers=H)
    assert missing.json() == r.json()          # and the answer does not say which paths exist
    assert client.get("/v1/repos", headers=H).json() == {"repos": []}


def test_the_configured_service_never_reads_folders(tmp_path, monkeypatch):
    monkeypatch.setenv("GHA_STORAGE", str(tmp_path / "store"))
    monkeypatch.delenv("GHA_R2_BUCKET", raising=False)
    assert AnalyzerService.configured().local_paths is False


def test_erasing_a_student_removes_their_repositories_and_nobody_elses(stack):
    client, svc, repo = stack
    mine, other = submit(client, repo), {"X-Candidate-Id": "cand-2"}
    theirs = client.post("/v1/repos", json={"url": str(repo)}, headers=other).json()["id"]
    client.put("/v1/coding-profiles", json={"leetcode": "asha"}, headers=H)

    assert client.delete("/v1/repos/candidate/cand-1").status_code == 401
    assert client.delete("/v1/repos/candidate/cand-1", headers=other).status_code == 403
    r = client.delete("/v1/repos/candidate/cand-1", headers=H)

    assert r.status_code == 200
    assert r.json()["deleted"] == {"repositories": 1, "coding_profiles": 1, "github_connections": 0}
    assert client.get(f"/v1/repos/{mine}", headers=H).status_code == 404
    assert client.get("/v1/coding-profiles", headers=H).json()["profiles"] == []
    assert client.get(f"/v1/repos/{theirs}", headers=other).status_code == 200
    assert client.delete("/v1/repos/candidate/cand-1", headers=H).json()["deleted"]["repositories"] == 0


def test_a_copy_left_by_a_restart_is_cleared_and_a_kept_one_stays(tmp_path):
    store = tmp_path / "store"
    AnalyzerService(store, sync=True)
    orphan = store / "0f8fad5b-d9cb-469f-a165-70867728950e"
    (orphan / "repo").mkdir(parents=True)
    (store / ".context_cache").mkdir(exist_ok=True)
    AnalyzerService(store, sync=True)
    assert not orphan.exists() and (store / ".context_cache").exists()
