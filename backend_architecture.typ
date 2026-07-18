// backend_architecture.typ — The Wait-Time Optimizer
// Data-first backend schema: input models, local database, LangGraph orchestration.
// Diagrams built with the `facade` package per project convention.

#import "@preview/facade:0.1.0": *

#set document(title: "Wait-Time Optimizer — Data-First Backend Schema")
#set page(paper: "a4", margin: (x: 2cm, y: 2.2cm), numbering: "1 / 1")
#set text(size: 10.5pt)
#set heading(numbering: "1.1")
#set table(stroke: 0.5pt + luma(200), inset: 5pt)
#show table: set text(size: 9pt)
#show raw.where(block: true): it => block(
  fill: luma(248),
  stroke: 0.5pt + luma(220),
  inset: 8pt,
  radius: 4pt,
  width: 100%,
  it,
)

// Labelled downward arrow used between diagram layers.
#let flow-arrow(label) = align(center, stack(
  dir: ttb,
  spacing: 3pt,
  text(size: 8pt, style: "italic", fill: luma(90), label),
  text(size: 13pt, fill: luma(90), sym.arrow.b),
))

#align(center)[
  #text(size: 20pt, weight: "bold")[Wait-Time Optimizer]
  #v(0.2em)
  #text(size: 13pt)[Data-First Backend Schema]
  #v(0.1em)
  #text(size: 9pt, fill: luma(100))[Local · strict · robust — a native desktop system, no web wrappers]
]
#v(1.2em)

= Purpose and Design Principles

While an engineer waits for a long-running LLM coding prompt to finish, the Wait-Time
Optimizer fills that dead time with short, structured questions — continuous *sliders*
and *multiple-choice questions* (MCQs). Every answer is captured as a typed record and
folded into a versioned *project profile* that downstream tooling (provider and model
selection, request routing) can consume.

The backend is designed data-first around four principles:

+ *Catalogs are rows, not code.* Which sliders and MCQs exist is data in the local
  database (`slider_definitions`, `mcq_questions`). Adding a question never requires a
  code change.
+ *Responses are append-only events.* We never overwrite an answer; each interaction is
  a new row keyed to a wait session. History is the source of truth.
+ *The profile is derived, never hand-edited.* `profile_snapshots` holds versioned,
  reproducible aggregations of the response log. Any snapshot can be recomputed from
  the events that precede it.
+ *Everything is local and crash-safe.* A single SQLite file in WAL mode; the LangGraph
  orchestrator's state is reconstructible from the database after a crash or restart.

= Interactive Input Model

== Slider Inputs

Sliders capture continuous project constraints. The *definition* (what can be asked) is
separated from the *response* (what was answered, when, in which session), so the
catalog can evolve without touching historical data.

A slider definition record:

```python
@dataclass(frozen=True)
class SliderDefinition:
    slider_key: str        # stable identifier, e.g. "monthly_cost_ceiling"
    label: str             # UI caption
    min_value: float
    max_value: float
    step: float
    unit: str | None       # "USD", "ms", "k tokens", "req/min"
    default_value: float
    category: str          # "budget" | "service" | "quality"
    active: bool           # soft-delete flag; history keeps referencing old keys
```

The seed catalog:

#table(
  columns: (auto, auto, auto, auto, auto, auto, auto, auto),
  align: (left, left, right, right, right, left, right, left),
  table.header(
    [*`slider_key`*], [*Label*], [*Min*], [*Max*], [*Step*], [*Unit*], [*Default*], [*Category*],
  ),
  [`monthly_cost_ceiling`], [Monthly API spend ceiling], [0], [200], [5], [USD], [0], [budget],
  [`daily_token_budget`], [Daily token budget], [10], [5000], [10], [k tokens], [250], [budget],
  [`latency_budget_ms`], [P95 response latency budget], [250], [30000], [250], [ms], [8000], [service],
  [`peak_requests_per_min`], [Peak request rate], [1], [60], [1], [req/min], [10], [service],
  [`min_context_window`], [Minimum context window], [8], [1024], [8], [k tokens], [128], [quality],
  [`quality_floor`], [Quality floor vs. cost], [0], [100], [5], [% frontier], [60], [quality],
)

A slider response is minimal — the definition carries all presentation metadata:

```python
@dataclass(frozen=True)
class SliderResponse:
    session_id: str        # wait session this answer belongs to
    slider_key: str
    value: float           # validated against min/max/step at capture time
    answered_at: str       # ISO-8601 UTC
```

== Multiple-Choice Questions

MCQs capture categorical constraints. Options carry a `profile_tag` — the token the
aggregator writes into the profile — so the mapping from answer to profile is also data,
not code. Questions may be single- or multi-select (`multi_select` flag); a multi-select
answer simply produces several response rows.

Seed examples: provider access tier (free tiers only / bring-your-own-key / mixed),
preferred providers (multi-select: Anthropic Claude / OpenAI ChatGPT / Google Gemini /
free open endpoints such as Groq or OpenRouter), data sensitivity (public / internal /
regulated / classified), and usage intensity (occasional / daily bursts / sustained).

= Local Database Schema (SQLite)

One local file, `optimizer.db`, opened with `PRAGMA journal_mode = WAL` and
`PRAGMA foreign_keys = ON`. Schema migrations are tracked via `PRAGMA user_version`.
All IDs are UUIDv7 strings (time-ordered, offline-safe); all timestamps are ISO-8601 UTC.

```sql
-- Identity & run tracking ----------------------------------------------------

CREATE TABLE projects (
  project_id    TEXT PRIMARY KEY,
  name          TEXT NOT NULL,
  created_at    TEXT NOT NULL DEFAULT (datetime('now')),
  archived      INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE llm_runs (              -- the coding prompt being waited on
  run_id        TEXT PRIMARY KEY,
  project_id    TEXT NOT NULL REFERENCES projects(project_id),
  provider      TEXT NOT NULL,       -- "anthropic" | "openai" | "google" | free endpoint id
  model         TEXT NOT NULL,
  prompt_hash   TEXT NOT NULL,
  status        TEXT NOT NULL CHECK (status IN
                  ('queued','running','succeeded','failed','cancelled')),
  started_at    TEXT NOT NULL,
  finished_at   TEXT
);

CREATE TABLE wait_sessions (         -- one interactive Q&A window per run
  session_id    TEXT PRIMARY KEY,
  run_id        TEXT NOT NULL REFERENCES llm_runs(run_id),
  phase         TEXT NOT NULL DEFAULT 'IDLE',
  started_at    TEXT NOT NULL,
  ended_at      TEXT
);

-- Question catalogs (data, not code) -----------------------------------------

CREATE TABLE slider_definitions (
  slider_key    TEXT PRIMARY KEY,
  label         TEXT NOT NULL,
  min_value     REAL NOT NULL,
  max_value     REAL NOT NULL,
  step          REAL NOT NULL,
  unit          TEXT,
  default_value REAL NOT NULL,
  category      TEXT NOT NULL,
  active        INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE mcq_questions (
  question_id   TEXT PRIMARY KEY,
  prompt        TEXT NOT NULL,
  category      TEXT NOT NULL,
  multi_select  INTEGER NOT NULL DEFAULT 0,
  weight        REAL NOT NULL DEFAULT 1.0,
  active        INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE mcq_options (
  option_id     TEXT PRIMARY KEY,
  question_id   TEXT NOT NULL REFERENCES mcq_questions(question_id),
  label         TEXT NOT NULL,
  profile_tag   TEXT NOT NULL,       -- token the aggregator writes to the profile
  sort_order    INTEGER NOT NULL DEFAULT 0
);

-- Append-only response log ---------------------------------------------------

CREATE TABLE slider_responses (
  response_id   INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id    TEXT NOT NULL REFERENCES wait_sessions(session_id),
  slider_key    TEXT NOT NULL REFERENCES slider_definitions(slider_key),
  value         REAL NOT NULL,
  answered_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE mcq_responses (
  response_id   INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id    TEXT NOT NULL REFERENCES wait_sessions(session_id),
  question_id   TEXT NOT NULL REFERENCES mcq_questions(question_id),
  option_id     TEXT NOT NULL REFERENCES mcq_options(option_id),
  answered_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX idx_slider_responses_session ON slider_responses(session_id);
CREATE INDEX idx_mcq_responses_session    ON mcq_responses(session_id);

-- Derived, versioned profile -------------------------------------------------

CREATE TABLE profile_snapshots (
  snapshot_id   INTEGER PRIMARY KEY AUTOINCREMENT,
  project_id    TEXT NOT NULL REFERENCES projects(project_id),
  version       INTEGER NOT NULL,
  profile_json  TEXT NOT NULL,       -- canonical aggregation, reproducible
  created_at    TEXT NOT NULL DEFAULT (datetime('now')),
  UNIQUE (project_id, version)
);
```

= LangGraph State Machine

A `StateGraph` named `wait_session_graph` drives each wait session. Its state is a
plain, serialisable dict — checkpointed by LangGraph's SQLite checkpointer into the
same database file, so a crash mid-session resumes exactly where it stopped.

```python
class WaitSessionState(TypedDict):
    session_id: str
    project_id: str
    run_id: str
    llm_run_status: Literal["queued", "running", "succeeded",
                            "failed", "cancelled"]
    phase: Literal["IDLE", "WAITING", "ASKING", "CAPTURING",
                   "AGGREGATING", "SNAPSHOT", "DONE"]
    question_queue: list[str]      # slider_key / question_id, priority order
    answers_delta: list[dict]      # captured this session, not yet aggregated
    profile_version: int
    error: str | None
```

Node responsibilities:

#table(
  columns: (auto, 1fr, auto),
  align: (left, left, left),
  table.header([*Node*], [*Responsibility*], [*Writes*]),
  [`poll_llm_run`], [Refresh `llm_run_status` from the run monitor.],
    [`llm_run_status`, `phase`],
  [`select_next_question`], [Pop the highest-priority unanswered item from the queue.],
    [`question_queue`, `phase`],
  [`present_question`], [Emit the question payload to the UI bridge; await the input event.],
    [`phase`],
  [`capture_response`], [Validate the answer, append it to `answers_delta`, write the response row.],
    [`answers_delta`],
  [`aggregate_profile`], [Fold `answers_delta` into the current profile dict.],
    [`profile_version`],
  [`persist_snapshot`], [Write a new `profile_snapshots` row (`version + 1`).],
    [`profile_version`],
  [`finalize_session`], [Close the `wait_sessions` row, set `phase = DONE`.],
    [`phase`],
)

The single conditional edge sits after `poll_llm_run`: *if the run reached a terminal
status, or the question queue is empty, leave the ask–capture loop and aggregate;
otherwise ask the next question.* The loop therefore ends the moment the engineer's
prompt finishes — the app never holds the user hostage to its own questionnaire.

= Data-Flow Diagrams

== System Overview

The system is three recursive layers inside one local process boundary — each container
in the diagram nests the components it owns.

#figure(
  dg-rect(
    header: text(fill: white, weight: "bold")[Wait-Time Optimizer — single local process boundary],
    header-fill: luma(40),
    fill: luma(252),
    inset: (x: 12pt, y: 12pt),
    dg-col(
      gap: 0.6em,
      align-items: "center",
      dg-rect(
        header: text(fill: white, weight: "bold", size: 9pt)[Desktop UI shell (PySide6 / QML)],
        header-fill: rgb("#1e40af"),
        fill: rgb("#dbeafe"),
        dg-row(
          gap: 0.8em,
          dg-rect([Slider panel #linebreak() #text(size: 8pt, fill: luma(90))[continuous inputs]], fill: white),
          dg-rect([MCQ panel #linebreak() #text(size: 8pt, fill: luma(90))[categorical inputs]], fill: white),
          dg-rect([Run monitor #linebreak() #text(size: 8pt, fill: luma(90))[LLM progress]], fill: white),
        ),
      ),
      flow-arrow([typed input events (`UiBridge` signals/slots)]),
      dg-rect(
        header: text(fill: white, weight: "bold", size: 9pt)[Python backend services (PySide6 host)],
        header-fill: rgb("#166534"),
        fill: rgb("#dcfce7"),
        dg-col(
          gap: 0.6em,
          align-items: "center",
          dg-row(
            gap: 0.8em,
            dg-rect([Input capture & validation], fill: white, stereotype: "service"),
            dg-rect([Question scheduler], fill: white, stereotype: "service"),
          ),
          flow-arrow([validated records]),
          dg-rect(
            header: text(fill: white, weight: "bold", size: 8.5pt)[LangGraph orchestrator],
            header-fill: rgb("#5b21b6"),
            fill: rgb("#ede9fe"),
            dg-row(
              gap: 0.6em,
              dg-rect([`wait_session_graph`], fill: white),
              dg-rect([Profile aggregator], fill: white),
            ),
          ),
        ),
      ),
      flow-arrow([SQL writes & reads (WAL)]),
      dg-rect(
        header: text(fill: white, weight: "bold", size: 9pt)[SQLite — single local file `optimizer.db`],
        header-fill: rgb("#9a3412"),
        fill: rgb("#ffedd5"),
        dg-row(
          gap: 0.8em,
          align-items: "start",
          dg-rect(
            header: text(size: 8pt, weight: "bold")[catalog],
            header-fill: rgb("#fed7aa"),
            fill: white,
            dg-col(
              gap: 0.4em,
              dg-rect(text(size: 8.5pt)[`slider_definitions`], stroke: 0.5pt + luma(150)),
              dg-rect(text(size: 8.5pt)[`mcq_questions`], stroke: 0.5pt + luma(150)),
              dg-rect(text(size: 8.5pt)[`mcq_options`], stroke: 0.5pt + luma(150)),
            ),
          ),
          dg-rect(
            header: text(size: 8pt, weight: "bold")[event log (append-only)],
            header-fill: rgb("#fed7aa"),
            fill: white,
            dg-col(
              gap: 0.4em,
              dg-rect(text(size: 8.5pt)[`llm_runs`], stroke: 0.5pt + luma(150)),
              dg-rect(text(size: 8.5pt)[`wait_sessions`], stroke: 0.5pt + luma(150)),
              dg-rect(text(size: 8.5pt)[`slider_responses`], stroke: 0.5pt + luma(150)),
              dg-rect(text(size: 8.5pt)[`mcq_responses`], stroke: 0.5pt + luma(150)),
            ),
          ),
          dg-rect(
            header: text(size: 8pt, weight: "bold")[derived],
            header-fill: rgb("#fed7aa"),
            fill: white,
            dg-col(
              gap: 0.4em,
              dg-rect(text(size: 8.5pt)[`profile_snapshots`], stroke: 0.5pt + luma(150)),
              dg-rect(text(size: 8.5pt)[graph checkpoints], stroke: stroke-dashed),
            ),
          ),
        ),
      ),
    ),
  ),
  caption: [System overview. Each container recursively nests the components it owns;
    arrows mark the one-way flow from interaction to derived profile.],
  kind: "diagram",
  supplement: [Figure],
)

== The Wait-Session Loop

The orchestrator's ask–capture cycle, with the loop rendered as a nested container.
The conditional exit after `poll_llm_run` guarantees the questionnaire yields to the
finished prompt.

#figure(
  dg-rect(
    header: text(fill: white, weight: "bold")[`wait_session_graph` (LangGraph StateGraph)],
    header-fill: rgb("#5b21b6"),
    fill: rgb("#f5f3ff"),
    inset: (x: 12pt, y: 12pt),
    dg-col(
      gap: 0.55em,
      align-items: "center",
      dg-circle([START], fill: rgb("#ddd6fe")),
      flow-arrow([wait session created]),
      dg-rect([`poll_llm_run`], fill: white, stereotype: "node"),
      flow-arrow([run active *and* queue non-empty]),
      dg-rect(
        header: text(fill: white, weight: "bold", size: 8.5pt)[ask–capture loop
          #h(4pt) #sym.arrow.ccw #h(2pt) repeats each cycle],
        header-fill: rgb("#7c3aed"),
        fill: rgb("#ede9fe"),
        dg-col(
          gap: 0.5em,
          align-items: "center",
          dg-rect([`select_next_question`], fill: white),
          flow-arrow([question payload]),
          dg-rect([`present_question` → UI bridge], fill: white),
          flow-arrow([input event (slider value / option pick)]),
          dg-rect([`capture_response` → response row], fill: white),
          text(size: 8pt, style: "italic", fill: luma(90))[
            #sym.arrow.ccw back to `poll_llm_run` after every capture],
        ),
      ),
      flow-arrow([run finished *or* queue empty]),
      dg-row(
        gap: 0.7em,
        dg-rect([`aggregate_profile`], fill: white, status: green),
        text(size: 13pt, fill: luma(90))[#sym.arrow.r],
        dg-rect([`persist_snapshot`], fill: white, status: green),
        text(size: 13pt, fill: luma(90))[#sym.arrow.r],
        dg-rect([`finalize_session`], fill: white),
      ),
      flow-arrow([session closed]),
      dg-circle([END], fill: rgb("#ddd6fe")),
    ),
  ),
  caption: [The wait-session state machine. The nested container is the ask–capture
    loop; the conditional edge after `poll_llm_run` decides between another cycle and
    aggregation.],
  kind: "diagram",
  supplement: [Figure],
)

== Profile Snapshot Composition

The derived profile itself is recursive data — nested categories built from slider
values and MCQ `profile_tag`s, plus provenance linking every field back to the sessions
that produced it.

#figure(
  dg-rect(
    header: text(fill: white, weight: "bold")[`profile_snapshots.profile_json` — version N],
    header-fill: rgb("#9a3412"),
    fill: rgb("#fff7ed"),
    inset: (x: 12pt, y: 12pt),
    dg-row(
      gap: 0.7em,
      align-items: "start",
      dg-rect(
        header: text(size: 8pt, weight: "bold")[providers],
        header-fill: rgb("#fed7aa"),
        fill: white,
        dg-col(
          gap: 0.4em,
          dg-rect(text(size: 8.5pt)[`access_tier: free_only`], stroke: 0.5pt + luma(150)),
          dg-rect(text(size: 8.5pt)[`providers: [gemini, ...]`], stroke: 0.5pt + luma(150)),
        ),
      ),
      dg-rect(
        header: text(size: 8pt, weight: "bold")[budget],
        header-fill: rgb("#fed7aa"),
        fill: white,
        dg-col(
          gap: 0.4em,
          dg-rect(text(size: 8.5pt)[`monthly_usd: 0`], stroke: 0.5pt + luma(150)),
          dg-rect(text(size: 8.5pt)[`daily_tokens_k: 250`], stroke: 0.5pt + luma(150)),
        ),
      ),
      dg-rect(
        header: text(size: 8pt, weight: "bold")[service & quality],
        header-fill: rgb("#fed7aa"),
        fill: white,
        dg-col(
          gap: 0.4em,
          dg-rect(text(size: 8.5pt)[`latency_p95_ms: 8000`], stroke: 0.5pt + luma(150)),
          dg-rect(text(size: 8.5pt)[`min_context_k: 128`], stroke: 0.5pt + luma(150)),
        ),
      ),
      dg-rect(
        header: text(size: 8pt, weight: "bold")[provenance],
        header-fill: rgb("#fed7aa"),
        fill: white,
        dg-col(
          gap: 0.4em,
          dg-rect(text(size: 8.5pt)[`session_ids: [...]`], stroke: 0.5pt + luma(150)),
          dg-rect(text(size: 8.5pt)[`response_counts`], stroke: 0.5pt + luma(150)),
        ),
      ),
    ),
  ),
  caption: [Composition of a profile snapshot. Every leaf traces back through
    provenance to the append-only response log, so any version is reproducible.],
  kind: "diagram",
  supplement: [Figure],
)
