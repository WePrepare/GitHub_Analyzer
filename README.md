# M03 · GitHub Analyzer

Turns a student's repository into interview questions about their own code. It never gives a verdict.

## What it reports

| Question | Answer |
|---|---|
| What is in it? | Lines of code (minus vendored, generated and binary files), stack, tests, CI, Docker |
| How much did they write? | A range from two methods, with the method stated. Squashed history gives "I can't tell", never an invented number |
| What can we ask about? | Up to 12 decisions (a threshold, a hyperparameter, a bare `except`, a schema, a cache), each with a `file:line` citation, a four-step question ladder and a gentle fallback |

## Guarantees

- Repository code is never executed, and no model is used for analysis.
- A bad or missing repo never changes a score.
- No student-facing text says "plagiarism", "copied" or "original".
- A committed secret appears only as a private "rotate it" notice.

## Run

```bat
pip install -r requirements.txt
python -m gh_analyzer <folder | owner/name | github link> --me you@example.com --md out.md
python -m pytest -q
```

The tests take about 2 minutes because many build real git repositories.

| Option | Effect |
|---|---|
| `--me <emails or names>` | Which commits are yours. Without it, identities are listed and no share is computed |
| `--keywords <words>` | Resume terms. Decisions that mention them rank higher |
| `--fork-of owner/name` | Parent repo, if it can't be found automatically |
| `--reference corpus.json` | Set aside code that matches reference material |
| `--json out.json` | Also write JSON |
| `--mermaid DIR` | Write the module, import and entry-flow diagrams (`.mmd`) and `graph.json` |

To run the service, use `start_github.bat`, or `uvicorn --factory gh_analyzer.agents_app:create_app`. Every request carries `X-Candidate-Id`, except `GET /v1/github/callback`.

## Pipeline

`snapshot` → `inventory` → `contribution` → `decisions` → `ranking` → `questions`

| Stage | File |
|---|---|
| Safe access, history export, size and symlink checks | `snapshot.py` |
| Files, languages, stack | `inventory.py` |
| Share range, cadence, squashed and shallow history | `contribution.py` |
| Fork handling: count only what was added on top of the parent | `forks.py` |
| Committed secrets: find, redact, report privately | `secrets.py` |
| Decisions (Python by `ast`; JS, TS, Java and Go by tree-sitter) | `decisions.py`, `ts_detect.py` |
| Import graph | `ranking.py`, `modgraph.py` |
| Reference matching (only ever removes questions) | `reference.py` |
| Ranking, question ladder, citation and wording checks | `ranking.py`, `questions.py` |
| Repo selection and the no-repo path | `selection.py`, `no_repo.py` |
| Intake: read-only GitHub sign-in, pasted links, rate-limit backoff | `intake.py` |
| Which commits are yours | `identity.py` |
| "Explain your own code": a 90-second coaching session on a function you wrote | `explain_gate.py` |
| Resume claims linked to the repo (no effect on any score) | `resume_link.py` |
| Competitive-programming profiles | `coding_profiles.py` |
| Everything together, with per-stage timings | `pipeline.py` |
| Jobs, SHA-pinned snapshots, per-commit cache | `service.py` |
| `/v1` HTTP routes and the last check before anything is sent | `api.py`, `guard.py` |

Every number and its source: [docs/M03_ALGORITHMS.md](docs/M03_ALGORITHMS.md).

## Coding profiles

A student links their Codeforces, LeetCode, CodeChef and HackerRank usernames. The public profile is read and the numbers become interview questions. There is no combined score, `score_effect` is always 0, and a platform that can't be read is "unavailable", never a mark against the student.

| Platform | Read through | If it breaks |
|---|---|---|
| Codeforces | Official API, one call per two seconds | Named error; the others still load |
| LeetCode | The site's public GraphQL endpoint (unofficial) | "Unavailable"; last good numbers stay, marked stale |
| CodeChef | Public profile page, parsed tolerantly | "Partial" or "unavailable" |
| HackerRank | The public JSON the profile page loads (unofficial) | "Partial" or "unavailable" |

Ownership: each handle gets a code (`gha-xxxxxxxx`) that the student puts in a public profile field and confirms with `/verify`. Until then the numbers show as self-reported. Reads are cached for six hours.

| Route | Does |
|---|---|
| `PUT /v1/coding-profiles` | Link, change or unlink handles (`""` unlinks); returns the verification codes |
| `POST /v1/coding-profiles/refresh` | Read all linked profiles now |
| `POST /v1/coding-profiles/verify` | Read again and look for the codes |
| `GET /v1/coding-profiles` | The profiles and every number read |
| `GET /v1/coding-profiles/insights` | Plain-sentence readings of those numbers, descriptive and never a mark |
| `GET /v1/coding-profiles/questions` | Interview questions from the numbers (hidden on screen for now) |
| `DELETE /v1/coding-profiles` | Forget everything |

## PR agent (opt-in)

Explains a branch before you open a pull request: what changed, a checklist of things to check (each with the evidence it rests on), and a suggested title and description. It needs a language model, set by `LLM_API_KEY` (required), `LLM_BASE_URL` (default Groq's OpenAI-compatible endpoint) and `LLM_MODEL`.

```bat
python -m gh_analyzer.agents pr <folder | owner/name | github link> --base main --head my-feature
```

It only reads: allowlisted read-only `git` commands, nothing pushed, commented, merged or executed. Everything sent to the model has secrets redacted. Each run is capped at 8 model steps, 6 file reads and 20,000 tokens. A checklist item without evidence is dropped, and it never affects any score. Exit code 0 means a report, 1 means the review couldn't finish, and 2 means the repo can't be read, the key is missing or the `--json` file can't be written.

In the service, `GET /v1/github/pr-helper/status` says whether it is available, `POST /v1/repos/{id}/agents/pr` starts a review and `GET /v1/repos/{id}/agents/pr/{job_id}` returns it. A repository allows 5 reviews per hour, one at a time. Reviews are kept in memory only.

## Configuration

| Setting | Purpose |
|---|---|
| `GITHUB_CLIENT_ID`, `GITHUB_CLIENT_SECRET`, `GITHUB_REDIRECT_URI` | Enable "Connect GitHub". The callback path is `/v1/github/callback` on the browser-facing origin (for example `http://127.0.0.1:5203/v1/github/callback`). OAuth state and tokens live in memory, so both requests must reach the same instance. State expires after 10 minutes and tokens after 8 hours |
| `GHA_STORAGE` | Persistent volume for the SQLite database (default `./gha_storage`) |
| `GHA_R2_BUCKET`, `GHA_R2_ENDPOINT_URL`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` | Private Cloudflare R2 bucket. Each snapshot is uploaded create-only under `derived_features/` as a redacted text tree with no binaries, secret files or Git history. Student deletion removes the object and the local record |
| `GHA_SUMMARY_API_KEY` (with `LLM_BASE_URL`, `LLM_MODEL`) | Enables the model-written architecture paragraph. Only bounded structural facts, module names and dependency edges are sent. Without it the file map and module graph still work |

## Status

- **Built:** everything above, with 716 tests collected and run in CI on every push to `todo` and every pull request.
- **Not validated:** no number has been checked against human judgement. One rater (the author) judged the Python detectors: about half to two-thirds of chosen decisions are worth asking and 6 to 10% are wrong. The tree-sitter detectors, fork detection and reference matching are unmeasured.
- **Outstanding:** live verification with a registered OAuth App, a private R2 bucket and a configured model. Scaffold detection, decisions inside notebooks and someone else's personal data in a repo (EC-3.13) remain open.
- **Limits:** other languages get a short list of regex checks, and the output says so. One test is skipped on Windows because it needs symlink permission.

Reference matching ships without a corpus, so it does nothing until you build one with `python -m gh_analyzer.reference build <folder> -o corpus.json`.
