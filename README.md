# M03 · GitHub Analyzer

Turns a student's repository into interview questions about their own code. It never gives a verdict.

## What it reports

| Question | Answer |
|---|---|
| What is in it? | Lines of code (minus vendored, generated and binary files), stack, tests, CI, Docker |
| How much did they write? | A range from two methods, with the method stated. Squashed history gives "I can't tell", never an invented number |
| What can we ask about? | Up to 12 decisions (a threshold, a hyperparameter, a bare `except`, a schema, a cache), each with a `file:line` citation, a four-step question ladder and a gentle fallback |

## Guarantees

- Repository code is never executed, and no model is used.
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

## Pipeline

`snapshot` → `inventory` → `contribution` → `decisions` → `ranking` → `questions`

| Stage | File |
|---|---|
| Safe access, history export, size and symlink checks | `snapshot.py` |
| Files, languages, stack | `inventory.py` |
| Share range, cadence, squashed and shallow history | `contribution.py` |
| Fork handling | `forks.py` |
| Committed secrets | `secrets.py` |
| Decisions (Python by `ast`; JS, TS, Java and Go by tree-sitter) | `decisions.py`, `ts_detect.py` |
| Import graph | `ranking.py`, `modgraph.py` |
| Reference matching (only ever removes questions) | `reference.py` |
| Question ladder, citation and wording checks | `questions.py` |
| Repo selection and the no-repo path | `selection.py` |
| Everything together | `pipeline.py` |

Every number and its source: [docs/M03_ALGORITHMS.md](docs/M03_ALGORITHMS.md).

## Status

- **Built:** everything above, with 136 tests passing.
- **Not validated:** no number has been checked against human judgement. One rater (the author) judged the Python detectors: about half to two-thirds of chosen decisions are worth asking and 6 to 10% are wrong. The tree-sitter detectors, fork detection and reference matching are unmeasured.
- **Not built:** GitHub login, the service and database layer, the model-written summary, scaffold detection and the "explain your own code" gate.
- **Limits:** other languages get a short list of regex checks, and the output says so. One test is skipped on Windows because it needs symlink permission.

Reference matching ships without a corpus, so it does nothing until you build one with `python -m gh_analyzer.reference build <folder> -o corpus.json`.
