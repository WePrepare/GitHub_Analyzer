"""The M03 pipeline end to end: snapshot, inventory, contribution, secrets, decisions, ranking, questions.

`analyse_repo` returns a plain dict. Two parts are kept apart on purpose:

  result["student"]  what the student may see: the read-back, the contribution range, the questions
  result["private"]  secret notices, and the audit trail (what was skipped and why)

There is no authenticity, similarity or originality field anywhere (AC-3.1), and nothing in the repository is executed.
Reference matching (reference.py) runs only when a corpus is supplied; without one `authored_confidence` comes from blame alone.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

from . import (context, contribution, decisions, forks, inventory, no_repo, questions, ranking, reference, repomap,
               resume_link, secrets, selection, snapshot, ts_detect, visualise)

DIAGRAMS_UNAVAILABLE = "Diagrams were not available for this repository."
README_CHARS = 20000
README_SUFFIXES = {"", ".md", ".markdown", ".rst", ".txt", ".adoc"}
CONTEXT_CACHE_KIND = "context-v1"
CONFIG_SCAN = (".env", ".json", ".yml", ".yaml", ".cfg", ".ini", ".toml", ".properties", ".txt")
ENTRY_NAMES = {"main.py", "app.py", "server.py", "manage.py", "run.py", "wsgi.py", "asgi.py", "index.js", "server.js",
               "app.js", "main.js", "index.ts", "main.ts", "main.go", "Main.java", "Program.cs"}


def _secret_scan_paths(root: Path, analysed: list[str]) -> list[str]:
    extra = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in inventory.EXCLUDE_DIRS]
        for fn in filenames:
            if fn.lower().endswith(CONFIG_SCAN) or fn.lower().startswith(".env"):
                rel = (Path(dirpath) / fn).relative_to(root).as_posix()
                if not inventory.path_excluded(rel):
                    try:
                        if (Path(dirpath) / fn).stat().st_size <= inventory.MAX_FILE_BYTES:
                            extra.append(rel)
                    except OSError:
                        pass
    return sorted(set(analysed) | set(extra))


def understanding(inv: inventory.Inventory) -> dict:
    """The static facts underlying the architecture read-back."""
    top: dict[str, int] = {}
    entries = []
    for rel in inv.analysed:
        top[rel.split("/")[0] if "/" in rel else "."] = top.get(rel.split("/")[0] if "/" in rel else ".", 0) + 1
        if rel.split("/")[-1] in ENTRY_NAMES:
            entries.append(rel)
    return {"languages": inv.languages, "frameworks": inv.frameworks, "entry_points": sorted(entries)[:6],
            "top_level": dict(sorted(top.items(), key=lambda kv: -kv[1])[:8]),
            "needs_confirmation": True}


class _Stages:
    """Wall-clock per stage (FR-3.17), plus an optional progress callback for the SSE stream."""

    def __init__(self, progress=None):
        self.timings: dict[str, float] = {}
        self._progress = progress
        self._t = time.perf_counter()

    def done(self, stage: str) -> None:
        now = time.perf_counter()
        self.timings[stage] = round(now - self._t, 3)
        self._t = now
        if self._progress:
            self._progress(stage)


def analyse_repo(target: str, me: list[str] | None = None, resume_keywords: list[str] | None = None,
                 workdir: str | None = None, fork_of: str | None = None, reference_corpus: str | None = None,
                 resume_claims: list[dict] | None = None, progress=None) -> dict:
    try:
        snap = snapshot.snapshot(target, workdir)
    except snapshot.EmptyRepo as exc:
        return empty_result(str(exc))
    try:
        return analyse_snapshot(snap, me, resume_keywords, fork_of, reference_corpus, resume_claims, progress)
    finally:
        snap.cleanup()


def empty_result(message: str) -> dict:
    return {"student": {"status": "empty", "message": message, "no_repo_path": selection.NO_REPO,
                        "project_round": no_repo.project_round([])}, "private": {}}


def _readme_text(root: Path) -> str:
    """The first README at the repository root, as text only (never executed); empty if there is none."""
    try:
        for p in sorted(root.iterdir(), key=lambda q: q.name):
            if p.name.lower().startswith("readme") and p.suffix.lower() in README_SUFFIXES and p.is_file():
                with open(p, encoding="utf-8", errors="replace") as fh:
                    return fh.read(README_CHARS)
    except OSError:
        pass
    return ""


def _valid_context_entry(v: dict) -> bool:
    """A cached entry is usable only if it has the current shape; anything else is rebuilt and overwritten."""
    d, t = v.get("diagrams"), v.get("tier1")
    return (isinstance(d, dict) and isinstance(d.get("graph"), dict) and isinstance(d.get("mermaid"), dict)
            and isinstance(d.get("notes"), list) and isinstance(t, dict) and isinstance(t.get("text"), str)
            and isinstance(t.get("tokens"), int) and not isinstance(t.get("tokens"), bool))


def _context_stage(snap: snapshot.Snapshot, analysed: list[str], languages: dict, cache_dir: Path | None) -> tuple[dict, dict]:
    """Tier 0/1 and the diagrams. Returns (student diagrams, audit context). One cache entry per SHA, plain JSON only."""
    root = snap.root

    def build() -> dict:
        t0 = repomap.build_tier0(root, analysed, languages)
        text, tokens = context.build_tier1(t0, _readme_text(root))
        return {"diagrams": visualise.diagrams(t0), "tier1": {"text": text, "tokens": tokens}}

    if cache_dir is None:
        value, hit = build(), False
    else:
        value, hit = context.cached(cache_dir, snap.sha, CONTEXT_CACHE_KIND, build, validate=_valid_context_entry)
    tokens = int(value["tier1"]["tokens"])
    return {**value["diagrams"], "repo_map_tokens": tokens}, {"tier1_tokens": tokens, "cache_hit": hit}


def analyse_snapshot(snap: snapshot.Snapshot, me: list[str] | None = None, resume_keywords: list[str] | None = None,
                     fork_of: str | None = None, reference_corpus: str | None = None,
                     resume_claims: list[dict] | None = None, progress=None, cache_dir: Path | None = None) -> dict:
    """Analyse a snapshot that is already on disk. The caller owns it, so it can be re-read (identity confirmation,
    the explain gate) without cloning again, and it stays pinned to one SHA."""
    stages = _Stages(progress)
    root = snap.root
    log = snapshot.export_log(root)
    stages.done("snapshot")
    inv = inventory.scan(root)
    stages.done("inventory")
    try:
        diagrams, context_audit = _context_stage(snap, inv.analysed, inv.languages, cache_dir)
        diagrams_note = None
    except Exception:                      # nothing here may fail or change an analysis
        diagrams = {"graph": {"nodes": [], "edges": [], "quality": "tree_only", "truncated": False},
                    "mermaid": {"modules": "flowchart LR", "imports": "flowchart LR", "entry_flow": "flowchart LR"},
                    "notes": [DIAGRAMS_UNAVAILABLE], "repo_map_tokens": 0}
        context_audit, diagrams_note = {"tier1_tokens": 0, "cache_hit": False}, DIAGRAMS_UNAVAILABLE
    stages.done("visualise")
    mine = [m.lower() for m in (me or [])]
    fork = forks.detect(root, snap.repo, snap.source, fork_of)
    upstream = fork.upstream_shas if fork.usable else None
    contrib = contribution.analyse(log, inv.analysed, root, mine or None, upstream)
    own_log = [c for c in log if c.sha not in upstream] if upstream else log
    blame = None
    if mine and contrib.history_usable and contrib.candidate_commits:
        blame = contribution.blame_lines_by_file(root, inv.analysed, set(mine))
    stages.done("contribution")
    found = decisions.detect_repo(root, inv.analysed)
    stages.done("decisions")
    corpus = reference.default_corpus(reference_corpus)
    found = ranking.score(found, root, inv.analysed, blame, resume_keywords, corpus)
    top = ranking.select_top(found)
    qs, skipped = questions.questions_for(top, root)
    qs_ok = {q.decision_id for q in qs}
    top = [d for d in top if d.id in qs_ok]
    stages.done("questions")
    secret_hits = secrets.scan_files(root, _secret_scan_paths(root, inv.analysed))
    stages.done("secrets")

    notes = list(snap.notes) + fork.notes + contrib.notes
    extra_questions: list[dict] = []
    if len(top) < 5:
        # FR-3.10 / section 10: fewer than five decisions is not a failure; the round is topped up, never shortened.
        extra_questions = no_repo.supplement(resume_claims or [], inv, needed=5 - len(top))
        notes.append("This repository is mostly configuration or has few decisions I can read. I will ask design questions instead."
                     if not top else
                     "I found fewer than five decisions here, so the round will add questions from your resume.")
    kinds_total = {}
    for d in found:
        kinds_total[d.kind] = kinds_total.get(d.kind, 0) + 1
    parsed = {"Python"} | ({"JavaScript", "TypeScript", "Java", "Go"} if ts_detect.available() else set())
    non_py = [lang for lang in inv.languages if lang not in parsed | {"Jupyter", "HTML", "CSS", "SQL", "Shell"}]
    if non_py:
        notes.append("I read " + ", ".join(non_py) + " with reduced depth (a short list of checks, not a full parse).")
    if "Jupyter" in inv.languages:
        notes.append("Notebook code counts toward line totals but I did not look for decisions inside notebooks.")
    if diagrams_note:
        notes.append(diagrams_note)

    result = {
        "student": {
            "status": "ok",
            "repo": snap.repo,
            "pinned_sha": snap.sha[:12],
            "understanding": understanding(inv),
            "inventory": {k: v for k, v in inv.to_dict().items() if k in (
                "total_files", "analysed_files", "excluded_files", "loc_total", "languages", "frameworks",
                "has_tests", "test_loc", "has_ci", "has_dockerfile", "has_readme", "licence")},
            "fork": None if not fork.is_fork else {
                **fork.to_dict(),
                "statement": forks.statement(fork, sum(a for c in own_log for a, _, p in c.files if inventory.is_code(p)
                                                       and not inventory.path_excluded(p)), len(own_log)) if fork.usable else None},
            "contribution": {
                "statement": contribution.describe(contrib),
                "history_usable": contrib.history_usable,
                "range": None if contrib.share_low is None else [contrib.share_low, contrib.share_high],
                "cadence": contrib.cadence,
                "active_days": contrib.active_days,
                "span_days": contrib.span_days,
                "primary_areas": contrib.primary_areas,
                "other_contributors": contrib.other_contributors,
                "identity_candidates": contribution.identity_candidates(own_log) if not mine else [],
            },
            "decisions": [{k: v for k, v in d.to_dict().items() if k in (
                "id", "path", "line_start", "line_end", "snippet", "kind", "summary", "interest_score", "detector")} for d in top],
            "questions": [q.to_dict() for q in qs],
            "supplementary_questions": extra_questions,
            "resume_links": resume_link.link(resume_claims or [], snap.repo, inv, top),
            "diagrams": diagrams,
            "notes": notes,
        },
        "private": {
            "secret_notices": [s.notice() for s in secret_hits],
            "audit": {"skipped_decisions": skipped, "decisions_found_by_kind": kinds_total,
                      "decisions_set_aside_for_reference": sum(1 for d in found if d.reference_match),
                      "exclusion_reasons": inv.exclusion_reasons, "blame_share": contrib.blame_share,
                      "additions_share": contrib.additions_share, "shallow": snap.shallow, "context": context_audit,
                      "timings_s": {**stages.timings, "total": round(sum(stages.timings.values()), 3)}},
        },
    }
    stages.done("assemble")
    return result



def render_markdown(result: dict) -> str:
    s = result["student"]
    if s.get("status") == "empty":
        nr = s["no_repo_path"]
        return f"# {nr['headline']}\n\n{nr['body']}\n\n" + "\n".join(f"- {b}" for b in nr["starter_builds"]) + "\n"
    u, inv, c = s["understanding"], s["inventory"], s["contribution"]
    out = [f"# {s['repo']} (read at {s['pinned_sha']})", ""]
    out += ["## What I understood", f"- Languages: " + ", ".join(f"{k} ({v:,} lines)" for k, v in u["languages"].items()) if u["languages"] else "- No source files recognised",
            f"- Frameworks: {', '.join(u['frameworks']) or 'none detected'}",
            f"- Entry points: {', '.join(u['entry_points']) or 'none found'}",
            f"- Top-level folders (files): " + ", ".join(f"{k} ({v})" for k, v in u["top_level"].items()),
            f"- {inv['analysed_files']} files read, {inv['excluded_files']} left out; tests: {'yes' if inv['has_tests'] else 'no'}; "
            f"CI: {'yes' if inv['has_ci'] else 'no'}", "  (Is this right? Tell me if not, and I will fix it.)", ""]
    if s.get("fork") and s["fork"].get("statement"):
        out += ["## A fork", s["fork"]["statement"], ""]
    out += ["## Your contribution", c["statement"], ""]
    if c["primary_areas"]:
        out.append("Most of your work is in: " + ", ".join(c["primary_areas"]) + "\n")
    if c["identity_candidates"]:
        out.append("Which of these are you?")
        out += [f"- {i['email']} ({', '.join(i['names'])}): {i['commits']} commits" for i in c["identity_candidates"][:8]]
        out.append("")
    out.append(f"## {len(s['decisions'])} things I could ask you about")
    qs_by = {}
    for q in s["questions"]:
        qs_by.setdefault(q["decision_id"], []).append(q)
    for d in s["decisions"]:
        first = qs_by.get(d["id"], [{}])[0]
        out += [f"### {d['path']}:{d['line_start']} ({d['kind'].replace('_', ' ')})", f"```\n{d['snippet']}\n```",
                f"> {first.get('question', '')}", ""]
    if s["notes"]:
        out += ["## Notes"] + [f"- {n}" for n in s["notes"]]
    return "\n".join(out) + "\n"
