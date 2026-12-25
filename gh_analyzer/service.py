"""The service layer behind the API: one record per analysed repository, owned by one candidate.

What it adds on top of the pipeline:
  * the snapshot is KEPT, pinned to one SHA, until the student deletes the repo (FR-3.2, EC-3.7, EC-3.8). Identity
    confirmation and the explain gate re-read it instead of cloning again.
  * results are cached per (candidate, repo, SHA), so the same commit is analysed once (spec section 11).
  * every failure ends in the no-repo path, never a dead end (spec section 10, FR-3.18).
  * the `private` half of a result never leaves through anything but `security_notices`, and only for the owner.

It has no web framework in it. api.py is a thin shell over this class.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ai_core import student_keys

from . import architecture, contribution, explain_gate, identity, intake, inventory, no_repo, pipeline, snapshot
from .model_client import DEFAULT_BASE_URL, ChatClient, OpenAICompatClient
from .object_storage import SnapshotStore

MAX_CORRECTION_CHARS = 2000
_RECORD_ID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
FALLBACK_MESSAGE = "I could not read this repository, so we will do a project round instead. It is just as useful."


class NotFound(KeyError):
    pass


class StorageUnavailable(RuntimeError):
    pass


@dataclass
class Record:
    id: str
    candidate_id: str
    target: str
    repo: str
    status: str = "queued"               # queued | running | ready | empty | failed
    pinned_sha: str | None = None
    result: dict | None = None
    error: dict | None = None
    events: list[dict] = field(default_factory=list)
    snap: snapshot.Snapshot | None = None
    storage_uri: str | None = None
    object_key: str | None = None
    cached: bool = False
    candidates: list[dict] = field(default_factory=list)
    identities: list[str] = field(default_factory=list)
    understanding: dict = field(default_factory=lambda: {"confirmed": False, "accepted_without_correction": None, "correction": None})
    gate_sessions: dict[str, dict] = field(default_factory=dict)
    claims: list[dict] = field(default_factory=list)
    resume_titles: list[str] = field(default_factory=list)
    hints: list[str] = field(default_factory=list)
    fork_of: str | None = None
    created: float = field(default_factory=time.time)


class AnalyzerService:
    @classmethod
    def configured(cls) -> AnalyzerService:
        key = os.environ.get("GHA_SUMMARY_API_KEY", "").strip()
        return cls(
            os.environ.get("GHA_STORAGE", "gha_storage"), objects=SnapshotStore.configured(),
            summary_client=OpenAICompatClient(api_key=key, timeout=12, max_attempts=1) if key else None,
        )

    def __init__(self, storage_dir: str | Path, client: intake.GitHubClient | None = None, workers: int = 2, sync: bool = False,
                 reference_corpus: str | None = None, snapshotter=None,
                 objects: SnapshotStore | None = None, summary_client: ChatClient | None = None, local_paths: bool = False):
        self.storage = Path(storage_dir)
        # A student's request names the target. With folders allowed, a path to any repository on this server would be
        # read back to them, so only a caller that owns this machine (a test) turns it on.
        self.local_paths = local_paths
        self.storage.mkdir(parents=True, exist_ok=True)
        self.client = client
        self.reference_corpus = reference_corpus
        self._snapshotter = snapshotter
        self._objects = objects
        self._summary_client = summary_client
        self._records: dict[str, Record] = {}
        self._cache: dict[tuple[str, str, str], str] = {}
        self._lock = threading.RLock()
        self._pool = None if sync else ThreadPoolExecutor(max_workers=workers)
        self.analyses_run = 0          # for the cache test and for a metric
        self._manifest_db = self.database = self.storage / "records.sqlite3"
        with closing(sqlite3.connect(self._manifest_db)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS records (id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
            manifests = db.execute("SELECT id, payload FROM records").fetchall()
        # A copy cloned for a read that a restart cut short has no record, so nobody could delete it.
        known = {record_id for record_id, _ in manifests}
        for folder in self.storage.iterdir():
            if folder.is_dir() and _RECORD_ID.fullmatch(folder.name) and folder.name not in known:
                shutil.rmtree(folder, ignore_errors=True)
        for record_id, payload in manifests:
            try:
                data = json.loads(payload)
                saved = data.pop("snap", None)
                rec = Record(**data)
                if rec.id != record_id:
                    continue
                if saved and Path(saved["root"]).is_dir():
                    rec.snap = snapshot.Snapshot(**{**saved, "root": Path(saved["root"])})
            except (OSError, ValueError, TypeError, KeyError):
                continue
            self._records[rec.id] = rec
            if rec.pinned_sha and rec.status == "ready":
                self._cache[(rec.candidate_id, rec.repo, rec.pinned_sha)] = rec.id

    def _save(self, rec: Record) -> None:
        if self._records.get(rec.id) is not rec:
            return
        with closing(sqlite3.connect(self._manifest_db)) as db, db:
            db.execute("INSERT OR REPLACE INTO records VALUES (?, ?)", (rec.id, json.dumps(asdict(rec), default=str)))

    # ---- lookup -----------------------------------------------------------------------------------------------

    def get(self, repo_id: str, candidate_id: str) -> Record:
        with self._lock:
            rec = self._records.get(repo_id)
        if rec is None or rec.candidate_id != candidate_id:      # someone else's repo looks exactly like a missing one
            raise NotFound(repo_id)
        return rec

    def _event(self, rec: Record, stage: str, **extra) -> None:
        with self._lock:
            rec.events.append({"stage": stage, "at": round(time.time() - rec.created, 3), **extra})

    # ---- submit and run ---------------------------------------------------------------------------------------

    def submit(self, candidate_id: str, url: str, resume_claims: list[dict] | None = None, resume_titles: list[str] | None = None,
               hints: list[str] | None = None, fork_of: str | None = None, client: intake.GitHubClient | None = None) -> Record:
        """Validate the target and queue the job. Raises intake/snapshot errors that are the student's to fix (a gist, a user page)."""
        info = intake.resolve(url, client or self.client, self.local_paths)      # raises with a named message; network only if a client is set
        sha = info.get("sha")
        with self._lock:
            if sha:
                prior = self._cache.get((candidate_id, info["repo"], sha))
                if prior and prior in self._records and self._records[prior].status in ("ready", "empty"):
                    rec = self._records[prior]
                    rec.cached = True
                    self._event(rec, "cache_hit", sha=sha[:12])
                    return rec
            rec = Record(id=str(uuid.uuid4()), candidate_id=candidate_id, target=info["target"], repo=info["repo"],
                         claims=list(resume_claims or []), resume_titles=list(resume_titles or []), hints=list(hints or []), fork_of=fork_of)
            if sha:
                rec.pinned_sha = sha
            self._records[rec.id] = rec
        if self._pool is None:
            self._run(rec)
        else:
            self._pool.submit(self._run, rec)
        return rec

    def _summary_for(self, candidate_id: str) -> ChatClient | None:
        """The summary's model client for this student: on their own Groq key when they saved one, and on no other
        when STUDENT_KEYS=required (`ai_core.student_keys`). None leaves the summary out."""
        client = self._summary_client
        if not isinstance(client, OpenAICompatClient):
            return client
        if client.base_url != DEFAULT_BASE_URL:              # not Groq: students have no key for it
            return None if student_keys.required() else client
        with student_keys.acting_for(candidate_id):
            keys = student_keys.keys_for("groq", [client._api_key])
        return client.with_key(keys[0]) if keys else None

    def _run(self, rec: Record) -> None:
        rec.status = "running"
        self._event(rec, "started")
        workdir = self.storage / rec.id
        try:
            snap = (self._snapshotter(rec.target, str(workdir)) if self._snapshotter else
                    snapshot.snapshot(rec.target, str(workdir), expected_sha=rec.pinned_sha, local=self.local_paths))
            if rec.pinned_sha and rec.pinned_sha.lower() != snap.sha.lower():
                snap.cleanup()
                raise snapshot.SnapshotError("The repository changed before its requested commit could be read.")
        except snapshot.EmptyRepo as exc:
            self._finish_empty(rec, str(exc))
            return
        except (snapshot.SnapshotError, intake.IntakeError) as exc:
            self._finish_failed(rec, str(exc), code=getattr(exc, "code", "snapshot"), offer=getattr(exc, "offer", None))
            return
        except Exception as exc:                                   # spec section 10: everything fails -> no-repo path
            self._finish_failed(rec, FALLBACK_MESSAGE, code="unexpected", detail=repr(exc))
            return
        with self._lock:
            if rec.id not in self._records:
                snap.cleanup()
                return
            rec.snap, rec.storage_uri, rec.pinned_sha = snap, str(snap.root), snap.sha
        self._event(rec, "snapshot_done", sha=snap.sha[:12])
        try:
            result = pipeline.analyse_snapshot(snap, None, rec.resume_titles, rec.fork_of, self.reference_corpus, rec.claims,
                                               progress=lambda stage: self._event(rec, stage),
                                               cache_dir=self.storage / ".context_cache")
        except Exception as exc:
            self._finish_failed(rec, FALLBACK_MESSAGE, code="unexpected", detail=repr(exc))
            return
        summary_client = self._summary_for(rec.candidate_id)
        if summary_client:
            facts = result["student"]["understanding"]
            summary = architecture.summarize(summary_client, facts, result["student"]["diagrams"]["graph"])
            if summary:
                facts["architecture_summary"] = summary
        with self._lock:
            if rec.id not in self._records:
                return
            if self._objects and snap.source == "github":
                try:
                    rec.object_key = self._objects.put(rec.id, snap)
                except Exception:
                    result["student"]["notes"].append("I could read this commit, but could not save its object-store snapshot.")
            self.analyses_run += 1
            rec.result = result
            rec.candidates = list(result["student"]["contribution"].get("identity_candidates", []))
            rec.status = "ready"
            self._cache[(rec.candidate_id, rec.repo, snap.sha)] = rec.id
            self._event(rec, "ready")
            self._save(rec)

    def _finish_empty(self, rec: Record, message: str) -> None:
        with self._lock:
            rec.result, rec.status = pipeline.empty_result(message), "empty"
            if rec.id in self._records:
                self._event(rec, "empty")
                self._save(rec)

    def _finish_failed(self, rec: Record, message: str, code: str, offer: list[str] | None = None, detail: str | None = None) -> None:
        with self._lock:
            rec.status = "failed"
            rec.error = {"code": code, "message": message, "offer": offer or ["continue_without_repo"], "detail": detail}
            rec.result = {"student": {"status": "failed", "message": message, "no_repo_path": pipeline.selection.NO_REPO,
                                      "project_round": no_repo.project_round([{"title": t} for t in rec.resume_titles])},
                          "private": {"error_detail": detail}}
        self._event(rec, "failed", code=code)
        shutil.rmtree(self.storage / rec.id, ignore_errors=True)

    def wait(self, repo_id: str, candidate_id: str, timeout: float = 120.0) -> Record:
        rec = self.get(repo_id, candidate_id)
        end = time.time() + timeout
        while rec.status in ("queued", "running") and time.time() < end:
            time.sleep(0.02)
        return rec

    # ---- views ------------------------------------------------------------------------------------------------

    def mine(self, candidate_id: str) -> list[dict]:
        """Every repository this student has had analysed, newest first, as what it SHOWS: its languages, frameworks
        and whether it has tests, CI, a Dockerfile and a README (2026-11-19, for M22's project gaps). Only the
        inventory leaves: no code, no secret notices, no contribution figures."""
        with self._lock:
            recs = [r for r in self._records.values() if r.candidate_id == candidate_id]
        out = []
        for rec in sorted(recs, key=lambda r: -r.created):
            inv = ((rec.result or {}).get("student") or {}).get("inventory") or {}
            out.append({"id": rec.id, "repo": rec.repo, "status": rec.status, "analysed_at": rec.created,
                        **{k: inv.get(k) for k in ("languages", "frameworks", "has_tests", "has_ci", "has_dockerfile",
                                                   "has_readme", "loc_total")}})
        return out

    def student_view(self, rec: Record) -> dict:
        base = {"id": rec.id, "status": rec.status, "repo": rec.repo, "pinned_sha": (rec.pinned_sha or "")[:12] or None,
                "cached": rec.cached, "progress": [e["stage"] for e in rec.events]}
        if rec.result:
            student = dict(rec.result["student"])
            student.pop("status", None)
            base.update(student)
            base["understanding_state"] = rec.understanding
            base["identities_confirmed"] = rec.identities
        if rec.status == "failed" and rec.error:
            base["offer"] = rec.error["offer"]
        return base

    def decisions(self, rec: Record) -> list[dict]:
        return (rec.result or {}).get("student", {}).get("decisions", [])

    def diagrams(self, rec: Record) -> dict:
        return (rec.result or {}).get("student", {}).get("diagrams", {})

    def questions(self, rec: Record, depth: int | None = None) -> list[dict]:
        s = (rec.result or {}).get("student", {})
        qs = s.get("questions", []) + s.get("supplementary_questions", [])
        return [q for q in qs if depth is None or q["depth"] == depth]

    def security_notices(self, rec: Record) -> list[dict]:
        return (rec.result or {}).get("private", {}).get("secret_notices", [])

    # ---- confirmation steps -----------------------------------------------------------------------------------

    def identity_options(self, rec: Record) -> dict:
        return {"candidates": rec.candidates, "suggested": identity.suggest(rec.candidates, rec.hints), "confirmed": rec.identities}

    def confirm_identities(self, rec: Record, emails: list[str]) -> Record:
        """Fix which commits are the student's, then compute the share (FR-3.6). Re-reads the pinned snapshot; no clone."""
        if rec.snap is None or rec.status != "ready":
            raise identity.IdentityError("This repository has not been read yet.")
        confirmed = identity.confirm(rec.candidates, emails)
        result = pipeline.analyse_snapshot(rec.snap, confirmed, rec.resume_titles, rec.fork_of, self.reference_corpus, rec.claims,
                                           progress=lambda stage: self._event(rec, f"reanalysis:{stage}"),
                                           cache_dir=self.storage / ".context_cache")
        with self._lock:
            previous = (rec.result or {}).get("student", {}).get("understanding", {}).get("architecture_summary")
            if previous:
                result["student"]["understanding"]["architecture_summary"] = previous
            rec.identities, rec.result = confirmed, result
            rec.gate_sessions.clear()
            self._save(rec)
        return rec

    def confirm_understanding(self, rec: Record, corrected_summary: str | None = None) -> dict:
        """AC-3.7: record whether the read-back was accepted as it stood. A correction is the student's own text and is kept as typed."""
        text = (corrected_summary or "").strip()[:MAX_CORRECTION_CHARS] or None
        with self._lock:
            rec.understanding = {"confirmed": True, "accepted_without_correction": text is None, "correction": text}
            self._save(rec)
        return rec.understanding

    # ---- explain gate -----------------------------------------------------------------------------------------

    def explain_gate(self, rec: Record) -> dict:
        if rec.snap is None or rec.status != "ready":
            return {"available": False, "reason": "This repository has not been read yet.", "scored": False}
        blame = None
        if rec.identities:
            analysed = inventory.scan(rec.snap.root).analysed
            blame = contribution.blame_lines_by_file(rec.snap.root, analysed, set(rec.identities))
        session = explain_gate.build(rec.snap.root, blame)
        if session.get("available"):
            session["session_id"] = str(uuid.uuid4())
            rec.gate_sessions[session["session_id"]] = {"rating": None, "path": session["path"], "function": session["function"]}
        return session

    def rate_gate(self, rec: Record, session_id: str, useful: bool) -> None:
        """AC-3.9 is a rating, nothing more: it does not feed any score."""
        if session_id not in rec.gate_sessions:
            raise NotFound(session_id)
        rec.gate_sessions[session_id]["rating"] = "useful" if useful else "not_useful"

    # ---- delete -----------------------------------------------------------------------------------------------

    def delete(self, rec: Record) -> None:
        with self._lock:
            if rec.object_key:
                if not self._objects:
                    raise StorageUnavailable("Object storage is unavailable. Try deleting again shortly.")
                try:
                    self._objects.delete(rec.object_key)
                except Exception:
                    raise StorageUnavailable("Object storage is unavailable. Try deleting again shortly.") from None
            with closing(sqlite3.connect(self._manifest_db)) as db, db:
                db.execute("DELETE FROM records WHERE id = ?", (rec.id,))
            self._records.pop(rec.id, None)
            for k in [k for k, v in self._cache.items() if v == rec.id]:
                del self._cache[k]
            sha_shared = any(r.pinned_sha == rec.pinned_sha for r in self._records.values())
        if rec.pinned_sha and not sha_shared:
            shutil.rmtree(self.storage / ".context_cache" / rec.pinned_sha, ignore_errors=True)
        if rec.snap is not None:
            rec.snap.cleanup()
        shutil.rmtree(self.storage / rec.id, ignore_errors=True)
        rec.snap, rec.result = None, None

    def erase(self, candidate_id: str) -> int:
        """Delete every repository this student had read, with its copy. How many there were."""
        with self._lock:
            recs = [r for r in self._records.values() if r.candidate_id == candidate_id]
        for rec in recs:
            self.delete(rec)
        return len(recs)

    def metrics(self) -> dict:
        """What AC-3.7 and AC-3.9 are computed from. Counts only; no student content."""
        with self._lock:
            recs = list(self._records.values())
        confirmed = [r for r in recs if r.understanding["confirmed"]]
        rated = [s["rating"] for r in recs for s in r.gate_sessions.values() if s["rating"]]
        timings = sorted(r.result["private"]["audit"]["timings_s"]["total"] for r in recs
                         if r.result and r.result.get("private", {}).get("audit", {}).get("timings_s"))
        return {"repos": len(recs), "understanding_confirmed": len(confirmed),
                "understanding_accepted_without_correction": sum(1 for r in confirmed if r.understanding["accepted_without_correction"]),
                "gate_rated": len(rated), "gate_useful": rated.count("useful"),
                "analysis_seconds_p95": timings[min(len(timings) - 1, int(0.95 * len(timings)))] if timings else None}
