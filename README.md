# my-harness: a planner, worker and verifier agent for Physical-Engineering's Last Exam

Agent harness for the Kaggle competition
[Google - Agent Harness on Physical-Engineering's Last Exam](https://www.kaggle.com/competitions/physical-engineerings-last-exam).
The benchmark (PLE) has 85 long-horizon tasks in structural, civil, electrical and mechanical engineering.
Each task gives the agent a messy project folder and asks for engineering deliverables
(calculation memos, spreadsheets, IFC models and similar files) saved at exact paths.

This harness is based on the competition's `plan-verify` starter and adds engineering-specific
guidance. It is **work in progress**. No benchmark scores are claimed yet.

<p align="center">
  <img src="docs/architecture.svg" alt="Animated diagram: the evaluator sends a task to the planner, worker and verifier inside serve.py, which call a language model; deliverables go to the graders and done returns to the evaluator" width="100%">
</p>

## One task, step by step

```mermaid
sequenceDiagram
    participant E as Evaluator
    participant S as serve.py
    participant P as Planner
    participant W as Worker
    participant V as Verifier
    participant M as Language model

    E->>S: task + project files in /app (websocket)
    S->>P: task
    loop until the plan is ready
        P->>M: history so far
        M-->>P: tool call (bash or read_file)
        P->>P: run the tool, keep the result
    end
    P-->>S: structured plan
    S->>W: task + plan
    loop until the deliverables exist
        W->>M: history so far
        M-->>W: tool call (bash, read_file, write_file)
        W->>W: run the tool, keep the result
    end
    W-->>S: summary
    S->>V: task + plan + summary (fresh conversation)
    V->>M: inspect the generated files
    alt issues found (max 2 rounds)
        V-->>W: numbered list of issues
        W->>W: fix and update the files
    else PASS
        V-->>S: PASS
    end
    S-->>E: done
    Note over E: graders score the deliverables
```

```mermaid
flowchart LR
    A[Task arrives] --> B[Planner writes plan]
    B --> C[Worker builds files]
    C --> D{Verifier: PASS?}
    D -- yes --> E[Send done]
    D -- no, rounds left --> C
    D -- no, out of rounds or time --> E
```

## How it works

The agent is a loop. The harness sends the task and the history so far to a language model, the
model answers with a tool call (run a shell command, read a file, write a file), the harness
executes it, and the result goes back to the model. This repeats until the model finishes and
the harness sends `done` to the evaluator.

`serve.py` runs this loop in three roles, each in its own conversation:

1. **Planner** (`bash`, `read_file`) explores the project files and writes a plan: each required
   deliverable, its path and format, the engineering method, and how to verify it.
2. **Worker** (`bash`, `read_file`, `write_file`) follows the plan, produces the deliverables
   and writes a summary used as the final message.
3. **Verifier** (`bash`, `read_file`) starts a fresh conversation with only the task, the plan
   and the worker's summary. It inspects the generated files and replies `PASS` or a numbered
   list of issues. Issues go back to the worker for a fix round (up to two verify-and-fix rounds).

### Time budget

The time split is inherited from the starter and is set by constants at the top of `serve.py`.

| Step      | Wraps up when                                  |
| --------- | ---------------------------------------------- |
| Planner   | 10% of total task time is used (`PLAN_SHARE`)  |
| Worker    | 25% of total task time remains (`CHECK_SHARE`) |
| Verifier  | 12.5% of total task time remains               |
| Fix round | 4 minutes remain (`WRAP_UP_SEC`)               |

A verify or fix step only starts if at least 2 minutes remain (`MIN_STEP_SEC`).

## What I changed from the starter

- `harness.py` holds `ENGINEERING_GUIDANCE`, a checklist the agent receives with the task:
  keep original units, check unit conversions, verify numbers with executable calculations,
  check geometry and clearances, never invent code requirements, confirm every deliverable
  exists and is non-empty before finishing, and avoid unnecessary model calls after completion.
- `serve.py` appends this guidance to the task instruction for the planner and worker.
- `.gitignore` keeps keys and local files out of the repository.

Planned next, driven by failures observed on the 29 public dev tasks: stronger unit and
file-existence checks, early-stopping detection, and ablations of each change.

## Files

| File                    | Purpose                                                  |
| ----------------------- | -------------------------------------------------------- |
| `serve.py`              | Multi-role loop, time budgeting and role prompts         |
| `harness.py`            | Engineering guidance text added to the task instruction  |
| `taskbridge.py`         | Serve protocol implementation from the competition kit   |
| `submission.yaml`       | Model declaration, env vars, build and start commands    |
| `requirements.txt`      | Pinned `openai` and `websockets` dependencies            |
| `tests/test_e2e.py`     | End-to-end tests (fake model + fake evaluator, no key/Docker) |
| `docs/protocol.md`      | The serve protocol these files implement                 |
| `docs/architecture.svg` | Architecture diagram                                     |
| `LICENSE`               | Apache-2.0                                               |

## Tests

Run the end-to-end suite (needs only `requirements.txt`; no API key, no Docker):

```bash
python -m unittest discover -s tests -v
```

`tests/test_e2e.py` runs the real `serve.solve` and `taskbridge` protocol over a local
WebSocket with a scripted model and a fake evaluator, covering: the happy path (planner →
worker → verifier PASS), a verifier issue that the worker fixes and then passes, the
2-fix-round limit, the empty-reply nudge, the short-task direct-worker path, and that no
extra model calls happen after a PASS.

## Run it locally

Use the PLE competition kit (clone `google-research/ple`) with this folder next to it:

```bash
cd ple
uv run python -m kit check ../my-harness --env-file local.env     # validate setup
uv run python eval/run.py ../my-harness --env-file local.env      # run the dev tasks
uv run python -m kit artifacts ../my-harness                      # validate artifacts/
```

`local.env` holds `MODEL_API_KEY` and is read only for local development.
It is never committed.

## Configuration

The code reads `OPENAI_BASE_URL`, `OPENAI_API_KEY`, `MODEL_NAME` and `MAX_OUTPUT_TOKENS`
(default `32000`, set under `env:` in `submission.yaml`).
Role prompts (`PLANNER`, `WORKER`, `VERIFIER`) and the time-share constants are at the top of `serve.py`.

## Models

- Local development: an OpenAI-compatible endpoint with `MODEL_NAME` (e.g. Gemini or Claude via compatible proxies).
- Final submission: `model_api` in `submission.yaml` (`google-cloud/gemini-3.8-flash`).
  In the competition's evaluation the evaluator supplies the model key. No key is stored here.

## Status

- [x] Harness imports and the server starts (verified by running `serve.py` directly)
- [x] Smoke test passing (`python -m unittest discover -s tests -v`)
- [ ] `kit check` (requires Docker and the PLE evaluation kit container)
- [ ] Dev-task run and `artifacts/`
- [ ] Failure analysis, ablations and a second-model comparison
- [ ] Kaggle Writeup

## License

Apache-2.0. See `LICENSE`.
