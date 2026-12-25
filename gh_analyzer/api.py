"""The HTTP surface of M03 (spec section 7). A thin shell: every decision lives in service.py.

Run it:   uvicorn --factory gh_analyzer.api:create_app     (storage in $GHA_STORAGE or ./gha_storage;
          OAuth from $GITHUB_CLIENT_ID, $GITHUB_CLIENT_SECRET, $GITHUB_REDIRECT_URI, and optional)

Rules the shell enforces:
  * every route needs `X-Candidate-Id` (the platform's auth layer sets it); a repo is visible only to its owner
  * every payload goes through guard.assert_clean before it is sent (AC-3.1)
  * `private` data (secret notices) leaves through exactly one route, for the owner
  * errors are named, with a list of what the student can do next, and never a stack trace
"""

from __future__ import annotations

import os
import time
from typing import Iterator

from ai_core.guard import require_candidate
from ai_core.identity import Principal
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel, Field

from . import coding_profiles, guard, identity, intake, snapshot
from .auth import caller, calling, install_from_env
from .coding_profiles import CodingProfiles
from .service import AnalyzerService, NotFound, Record, StorageUnavailable


class NewRepo(BaseModel):
    url: str | None = None
    repo_id: str | None = Field(None, description="owner/name, as listed by /v1/github/repos")
    resume_claims: list[dict] = []
    resume_titles: list[str] = []
    hints: list[str] = []
    fork_of: str | None = None


class Identities(BaseModel):
    emails: list[str]


class Understanding(BaseModel):
    corrected_summary: str | None = None


class GateRating(BaseModel):
    session_id: str
    useful: bool


class Handles(BaseModel):
    """A bare username or a pasted profile link. Leave a platform out to keep it; send an empty string to unlink it."""
    codeforces: str | None = None
    leetcode: str | None = None
    codechef: str | None = None
    hackerrank: str | None = None


def _ok(payload, status: int = 200) -> JSONResponse:
    try:
        guard.assert_clean(payload)
    except guard.LeakError:
        # fail closed: nothing is sent, and the reason is not shown to the client
        raise HTTPException(500, "internal error")
    return JSONResponse(payload, status_code=status)


def _err(status: int, code: str, message: str, offer: list[str] | None = None, headers: dict | None = None) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message, "offer": offer or []}}, status_code=status, headers=headers)


STATE_TTL_S = 600            # a sign-in must finish within 10 minutes
TOKEN_TTL_S = 8 * 3600       # a connection is forgotten after 8 hours; the student connects again
MAX_PENDING_STATES = 1000    # unfinished sign-ins held at once

_STATUS = {"private_or_missing": 404, "rate_limited": 503, "unreachable": 502, "unauthorised": 401, "oauth_failed": 400}


def create_app(service: AnalyzerService | None = None, client_id: str | None = None, client_secret: str | None = None,
               redirect_uri: str | None = None, client_factory=intake.GitHubClient,
               profiles: CodingProfiles | None = None, clock=time.monotonic) -> FastAPI:
    svc = service or AnalyzerService.configured()
    book = profiles or CodingProfiles(db=svc.database)
    client_id = client_id or os.environ.get("GITHUB_CLIENT_ID")
    client_secret = client_secret or os.environ.get("GITHUB_CLIENT_SECRET")
    redirect_uri = redirect_uri or os.environ.get("GITHUB_REDIRECT_URI")
    # With IDENTITY_SECRET set (the shell's), only the shell's signed X-Identity names a person;
    # X-Candidate-Id no longer does (FINDINGS B2). A deployment sets AI_REQUIRE_SIGNED_IDENTITY=1
    # so a missing secret stops the boot, here, loudly.
    install_from_env()
    app = FastAPI(title="M03 GitHub Analyzer", docs_url=None, redoc_url=None)
    states: dict[str, tuple[str, float, bool]] = {}   # candidate, issued at, browser return
    token_book: dict[str, tuple[str, float]] = {}  # candidate -> (token, issued at); memory only: not persisted, not logged

    class _Tokens:
        """Candidate -> GitHub token, forgotten after TOKEN_TTL_S. Same read API as the dict it replaced."""

        def get(self, candidate, default=None):
            hit = token_book.get(candidate)
            if hit is None:
                return default
            if clock() - hit[1] > TOKEN_TTL_S:
                token_book.pop(candidate, None)
                return default
            return hit[0]

        def __contains__(self, candidate):
            return self.get(candidate) is not None

        def __setitem__(self, candidate, token):
            token_book[candidate] = (token, clock())

        def pop(self, candidate, default=None):
            hit = token_book.pop(candidate, None)
            return hit[0] if hit else default

    tokens = _Tokens()

    def purge_states() -> None:
        now = clock()
        for k in [k for k, (_, t, _) in states.items() if now - t > STATE_TTL_S]:
            states.pop(k, None)

    def who(x_candidate_id: str | None) -> str:
        if not x_candidate_id:
            raise HTTPException(401, "missing X-Candidate-Id")
        return x_candidate_id

    def mine(repo_id: str, candidate: str) -> Record:
        try:
            return svc.get(repo_id, candidate)
        except NotFound:
            raise HTTPException(404, "not found")

    def client_for(candidate: str) -> intake.GitHubClient:
        c = client_factory(tokens.get(candidate))
        return c

    @app.exception_handler(intake.IntakeError)
    async def _intake_error(_: Request, exc: intake.IntakeError):
        headers = {"Retry-After": str(int(exc.retry_after))} if isinstance(exc, intake.RateLimited) else None
        return _err(_STATUS.get(exc.code, 400), exc.code, str(exc), exc.offer, headers)

    @app.exception_handler(snapshot.SnapshotError)
    async def _snapshot_error(_: Request, exc: snapshot.SnapshotError):
        return _err(400, "not_a_repository", str(exc), ["paste_link", "continue_without_repo"])

    @app.exception_handler(identity.IdentityError)
    async def _identity_error(_: Request, exc: identity.IdentityError):
        return _err(400, "identity", str(exc))

    @app.exception_handler(coding_profiles.ProfileError)
    async def _profile_error(_: Request, exc: coding_profiles.ProfileError):
        return _err(404 if exc.code == "not_found" else 502 if exc.code in ("unreachable", "unavailable") else 400,
                    exc.code, str(exc), exc.offer)

    @app.get("/health")
    def health():
        """The platform shell and start scripts probe this (module.json health_path). No candidate needed, no data."""
        return {"status": "ok", "module": "M03"}

    @app.get("/v1/deps")
    def deps():
        """The one path every module serves; the platform System page asks each for it.

        M03 calls no other module, so there is nothing to report: an empty list is the true answer, and the
        page shows "no upstream modules" instead of an error. What it does call (GitHub, the model provider,
        object storage) is not a module, and each of those is switched on or off by its own settings."""
        return []

    # ---- GitHub connection ------------------------------------------------------------------------------------

    @app.get("/v1/github/authorize")
    def authorize(x_candidate_id: str | None = Depends(caller), browser: bool = False):
        candidate = who(x_candidate_id)
        if not (client_id and client_secret and redirect_uri):
            return _err(503, "oauth_not_configured", "Connecting to GitHub is not set up here. Paste a link to your repository instead.", ["paste_link"])
        purge_states()
        if len(states) >= MAX_PENDING_STATES:
            return _err(429, "oauth_busy", "Too many sign-ins are waiting. Try again in a few minutes, or paste a link to your repository.", ["paste_link"])
        state = intake.new_state()
        states[state] = (candidate, clock(), browser)
        # JSON, not a redirect: the front end calls this with X-Candidate-Id (a browser navigation cannot send that header)
        # and then moves the browser to `url` itself.
        return _ok({"url": intake.authorize_url(client_id, redirect_uri, state)})

    @app.get("/v1/github/callback")
    def callback(state: str, code: str | None = None, x_candidate_id: str | None = Depends(caller)):
        # GitHub sends the browser back here, and a redirect cannot carry X-Candidate-Id, so the one-time `state`
        # (issued to a known candidate by /authorize) identifies them. If a header is present it must agree.
        purge_states()
        issued = states.pop(state, None)
        candidate = issued[0] if issued else None
        if candidate is None or (x_candidate_id and x_candidate_id != candidate) or not (client_id and client_secret):
            return _err(400, "oauth_state", "That sign-in link has expired. Start again, or paste a link to your repository.", ["connect", "paste_link"])
        try:
            if not code:
                raise intake.IntakeError("GitHub connection was cancelled.", "oauth_failed", ["paste_link"])
            tokens[candidate] = client_factory(None).exchange_code(client_id, client_secret, code)
        except intake.IntakeError:
            if issued[2]:
                return RedirectResponse("/github?github=failed", status_code=303)
            raise
        if issued[2]:
            return RedirectResponse("/github?github=connected", status_code=303)
        return _ok({"connected": True})

    @app.get("/v1/github/repos")
    def repos(x_candidate_id: str | None = Depends(caller), q: str | None = None, resume_title: list[str] = Query(default=[])):
        candidate = who(x_candidate_id)
        if candidate not in tokens:
            return _err(401, "not_connected", "Connect GitHub, or paste a link to your repository.", ["connect", "paste_link"])
        c = client_for(candidate)
        try:
            return _ok({"repos": c.search_repos(q, resume_title)} if q else c.list_repos(resume_title))
        except intake.IntakeError as exc:
            if exc.code == "unauthorised":          # GitHub revoked or expired it: forget it so the next call says "connect"
                tokens.pop(candidate, None)
            raise

    # ---- repositories -----------------------------------------------------------------------------------------

    @app.post("/v1/repos")
    def create_repo(body: NewRepo, x_candidate_id: str | None = Depends(caller)):
        candidate = who(x_candidate_id)
        target = body.url or body.repo_id
        if not target:
            return _err(422, "missing_target", "Give me a repository link, or choose one from your list.", ["paste_link"])
        rec = svc.submit(candidate, target, body.resume_claims, body.resume_titles, body.hints, body.fork_of,
                         client=client_for(candidate) if candidate in tokens else None)
        return _ok({"id": rec.id, "status": rec.status, "cached": rec.cached}, 202)

    @app.get("/v1/repos")
    def my_repos(x_candidate_id: str | None = Depends(caller)):
        """The student's own analysed repositories and what each shows — what Follow Your Goal (M22) reads to say which
        of a goal's technologies no project of theirs uses yet. Declared before `/v1/repos/{repo_id}`."""
        return _ok({"repos": svc.mine(who(x_candidate_id))})

    @app.get("/v1/repos/{repo_id}")
    def get_repo(repo_id: str, x_candidate_id: str | None = Depends(caller)):
        return _ok(svc.student_view(mine(repo_id, who(x_candidate_id))))

    @app.get("/v1/repos/{repo_id}/stream")
    def stream(repo_id: str, x_candidate_id: str | None = Depends(caller)):
        rec = mine(repo_id, who(x_candidate_id))

        def events() -> Iterator[str]:
            import json
            import time

            sent = 0
            while True:
                while sent < len(rec.events):
                    yield f"data: {json.dumps({'stage': rec.events[sent]['stage'], 'status': rec.status})}\n\n"
                    sent += 1
                if rec.status not in ("queued", "running"):
                    yield f"event: done\ndata: {json.dumps({'status': rec.status})}\n\n"
                    return
                time.sleep(0.1)

        return StreamingResponse(events(), media_type="text/event-stream")

    @app.get("/v1/repos/{repo_id}/identities")
    def identity_options(repo_id: str, x_candidate_id: str | None = Depends(caller)):
        return _ok(svc.identity_options(mine(repo_id, who(x_candidate_id))))

    @app.post("/v1/repos/{repo_id}/identities/confirm")
    def confirm_identities(repo_id: str, body: Identities, x_candidate_id: str | None = Depends(caller)):
        rec = svc.confirm_identities(mine(repo_id, who(x_candidate_id)), body.emails)
        return _ok(svc.student_view(rec))

    @app.post("/v1/repos/{repo_id}/understanding/confirm")
    def confirm_understanding(repo_id: str, body: Understanding, x_candidate_id: str | None = Depends(caller)):
        return _ok(svc.confirm_understanding(mine(repo_id, who(x_candidate_id)), body.corrected_summary))

    @app.get("/v1/repos/{repo_id}/decisions")
    def decisions(repo_id: str, x_candidate_id: str | None = Depends(caller)):
        return _ok({"decisions": svc.decisions(mine(repo_id, who(x_candidate_id)))})

    @app.get("/v1/repos/{repo_id}/diagrams")
    def diagrams(repo_id: str, x_candidate_id: str | None = Depends(caller)):
        return _ok({"diagrams": svc.diagrams(mine(repo_id, who(x_candidate_id)))})

    @app.get("/v1/repos/{repo_id}/questions")
    def questions(repo_id: str, depth: int | None = Query(None, ge=0, le=3), x_candidate_id: str | None = Depends(caller)):
        return _ok({"questions": svc.questions(mine(repo_id, who(x_candidate_id)), depth)})

    @app.post("/v1/repos/{repo_id}/explain-gate")
    def explain_gate_(repo_id: str, x_candidate_id: str | None = Depends(caller)):
        return _ok(svc.explain_gate(mine(repo_id, who(x_candidate_id))), 201)

    @app.post("/v1/repos/{repo_id}/explain-gate/rating")
    def rate_gate(repo_id: str, body: GateRating, x_candidate_id: str | None = Depends(caller)):
        try:
            svc.rate_gate(mine(repo_id, who(x_candidate_id)), body.session_id, body.useful)
        except NotFound:
            raise HTTPException(404, "not found")
        return _ok({"ok": True})

    @app.get("/v1/repos/{repo_id}/security-notices")
    def security_notices(repo_id: str, x_candidate_id: str | None = Depends(caller)):
        # private, self-only: the same ownership check as every route, and the only route that returns the private half
        return _ok({"notices": svc.security_notices(mine(repo_id, who(x_candidate_id)))})

    # ---- coding profiles (Codeforces, LeetCode, CodeChef, HackerRank) -----------------------------------------------------------

    @app.put("/v1/coding-profiles")
    def link_profiles(body: Handles, x_candidate_id: str | None = Depends(caller)):
        """Link or change handles. Reading happens on /refresh, so this answers at once with the codes to prove ownership."""
        return _ok(book.link(who(x_candidate_id), body.model_dump(exclude_none=True)))

    @app.get("/v1/coding-profiles")
    def get_profiles(x_candidate_id: str | None = Depends(caller)):
        return _ok(book.view(who(x_candidate_id)))

    @app.post("/v1/coding-profiles/refresh")
    def refresh_profiles(x_candidate_id: str | None = Depends(caller)):
        return _ok(book.refresh(who(x_candidate_id), force=True))

    @app.post("/v1/coding-profiles/verify")
    def verify_profiles(x_candidate_id: str | None = Depends(caller)):
        return _ok(book.verify(who(x_candidate_id)))

    @app.get("/v1/coding-profiles/insights")
    def profile_insights(x_candidate_id: str | None = Depends(caller)):
        candidate = who(x_candidate_id)
        book.refresh(candidate)                       # a no-op while the last read is still fresh
        return _ok({"insights": book.insights(candidate)})

    @app.get("/v1/coding-profiles/questions")
    def profile_questions(x_candidate_id: str | None = Depends(caller)):
        candidate = who(x_candidate_id)
        book.refresh(candidate)                       # a no-op while the last read is still fresh
        return _ok({"questions": book.questions(candidate)})

    @app.delete("/v1/coding-profiles", status_code=204)
    def delete_profiles(x_candidate_id: str | None = Depends(caller)):
        book.delete(who(x_candidate_id))

    @app.delete("/v1/repos/candidate/{candidate_id}", tags=["rights"])
    def erase_candidate(candidate_id: str, principal: Principal | None = Depends(calling)):
        """Settings, "Delete everything": this student's repositories and our copies of them, their linked coding
        profiles, and their GitHub connection. The student or an admin only. An erase of nothing is not an error."""
        who(principal.subject if principal else None)
        require_candidate(principal, candidate_id)
        try:
            repos = svc.erase(candidate_id)
        except StorageUnavailable as exc:
            return _err(503, "storage_unavailable", str(exc), ["retry"])
        profiles = len(book.view(candidate_id)["profiles"])
        book.delete(candidate_id)
        connections = 1 if tokens.pop(candidate_id) else 0
        return _ok({"module": "M03", "candidate_id": candidate_id,
                    "deleted": {"repositories": repos, "coding_profiles": profiles, "github_connections": connections}})

    @app.delete("/v1/repos/{repo_id}", status_code=204)
    def delete_repo(repo_id: str, x_candidate_id: str | None = Depends(caller)):
        try:
            svc.delete(mine(repo_id, who(x_candidate_id)))
        except StorageUnavailable as exc:
            return _err(503, "storage_unavailable", str(exc), ["retry"])

    return app
