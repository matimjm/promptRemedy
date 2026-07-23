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
Optimizer fills that dead time with short *multiple-choice questions* (MCQs) about the
repository the engineer is actually working in — how it is run and tested, what owns
what, which conventions are deliberate, which areas are risky. Every answer is captured
as a typed record, folded into a versioned *project profile*, and promoted to a durable
`project_knowledge` fact that later prompt assembly injects.

The backend is designed data-first around four principles:

+ *Questions are derived per workspace, not authored.* Each session sketches the active
  workspace locally (`repo_sketch`), turns that sketch into questions deterministically,
  and optionally upgrades them with a scoped model call (`question_gen`). The same app
  opened in two repositories asks two different sets of questions. Rows in
  `mcq_questions` are the output of that pipeline, not a hand-maintained catalog.
+ *Responses are append-only events.* We never overwrite an answer; each interaction is
  a new row keyed to a wait session. History is the source of truth.
+ *The profile is derived, never hand-edited.* `profile_snapshots` holds versioned,
  reproducible aggregations of the response log. Any snapshot can be recomputed from
  the events that precede it.
+ *Everything is local and crash-safe.* A single SQLite file in WAL mode; the LangGraph
  orchestrator's state is reconstructible from the database after a crash or restart.

= Interactive Input Model

== Workspace Analysis

Questions are produced per session by a two-lane pipeline, so they name real files in
the repository the engineer is working in.

*Lane D (deterministic, always runs).* `repo_sketch.sketch_workspace` walks the active
workspace with no network, no `git` subprocess and no third-party dependency, and
returns a capped, path-sorted `RepoSketch`:

```python
@dataclass(frozen=True)
class RepoSketch:
    workspace: str                              # basename only; no absolute path
    fingerprint: str                            # sha256 over (relpath, size) pairs
    file_count: int
    truncated: bool
    languages: tuple[tuple[str, int], ...]      # (".py", 41), count DESC
    top_dirs: tuple[tuple[str, int], ...]
    tree: tuple[str, ...]                       # <= 400 workspace-relative paths
    config_files: tuple[tuple[str, str], ...]   # (relpath, head <= 1200 chars)
    entrypoints: tuple[str, ...]
    doc_excerpt: str                            # README head, headings preserved
    facets: tuple[SketchFacet, ...]             # 4 scoped slices, <= 24 lines each
```

Every collection is sorted before it is frozen, so two sketches of an unchanged tree are
byte-identical and the fingerprint is a usable cache key. Paths are always
workspace-relative POSIX strings: the engineer's drive layout never leaves the machine,
and the privacy firewall's filesystem-path recognizer does not tokenize away the very
names the questions need to reference. Walk bounds (20k entries, 3s, depth 6) keep a
monorepo from stalling session ignition.

`question_gen.derive_fallback_questions` then turns the sketch into 3–6 MCQs by fixed
rules that fire only when their evidence exists — the test runner, the entrypoint, the
layering between the two largest code directories, the authoritative config file, the
outsized module, the sensitive path, domain terms from the README headings, and
test-versus-code ownership. This lane is the floor: it works with no API key, under
LOCKDOWN, and offline.

*Lane L (model, best-effort).* Each of the four sketch facets becomes at most one small
scoped call (~2.5 KB) through `GatewayService` on the zero-cost `test-free` profile,
asking for at most two questions as strict JSON. The model never mints an identifier —
it returns labels and tags only, and every `question_id` / `option_id` is constructed
locally. Drafts must survive validation before they are persisted: length and shape,
a *grounding* check that the prompt contains a token harvested from the sketch, a
vagueness blacklist, a provider-vocabulary blacklist, option sanity, and near-duplicate
rejection against both this session and prior answers. A rejected draft is
indistinguishable, from the engineer's seat, from the model not having run.

== Multiple-Choice Questions

Every question the engineer sees is an MCQ. Options carry a `profile_tag` — the token
the aggregator writes into the profile — so the mapping from answer to profile is data,
not code. Questions may be single- or multi-select (`multi_select` flag); a multi-select
answer simply produces several response rows.

For generated and derived questions the tag is *namespaced*, `knowledge_tag:answer_tag`
(for example `architecture:single_module`). The colon is the discriminator every
downstream consumer uses to keep codebase answers out of the provider profile, out of
`project_traits`, and out of the routing section of the report. A model can never
produce one: `answer_tag` is validated against `^[a-z][a-z0-9_]{2,31}$`. The seven
`knowledge_tag` values are `run_test`, `architecture`, `conventions`, `ownership`,
`risk`, `domain` and `constraints`.

Typical questions in this repository: _"Is `main.py` the only supported way to start
promptRemedy?"_, _"Is `backend/` allowed to import from `qml/`?"_, _"Does a change under
`backend/gateway.py` need review beyond the usual?"_ Opened against a different
checkout, the pipeline produces a different set entirely.

The four preference questions that predate this design (provider access tier, preferred
providers, data sensitivity, usage intensity) are retained in `mcq_questions` with
`active = 0` and `project_id IS NULL` so historical `mcq_responses` keep their RESTRICT
foreign key. They can never enter a queue: `build_question_queue` filters on
`project_id`. Routing is configured on the Settings tab instead.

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

-- Question catalog (derived per workspace) -----------------------------------

CREATE TABLE mcq_questions (
  question_id   TEXT PRIMARY KEY,
  prompt        TEXT NOT NULL,
  category      TEXT NOT NULL,       -- knowledge_tag for derived/generated rows
  multi_select  INTEGER NOT NULL DEFAULT 0,
  weight        REAL NOT NULL DEFAULT 1.0,
  active        INTEGER NOT NULL DEFAULT 1,
  project_id    TEXT REFERENCES projects(project_id),   -- NULL = retired seed
  session_id    TEXT,
  origin        TEXT NOT NULL DEFAULT 'seed'
                CHECK (origin IN ('seed','derived','generated')),
  knowledge_tag TEXT,
  why_this_matters TEXT,
  sketch_fingerprint TEXT,
  created_at    TEXT NOT NULL DEFAULT '1970-01-01T00:00:00Z'
);

CREATE TABLE mcq_options (
  option_id     TEXT PRIMARY KEY,
  question_id   TEXT NOT NULL REFERENCES mcq_questions(question_id),
  label         TEXT NOT NULL,
  profile_tag   TEXT NOT NULL,       -- token the aggregator writes to the profile
  sort_order    INTEGER NOT NULL DEFAULT 0
);

-- Append-only response log ---------------------------------------------------

CREATE TABLE mcq_responses (
  response_id   INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id    TEXT NOT NULL REFERENCES wait_sessions(session_id),
  question_id   TEXT NOT NULL REFERENCES mcq_questions(question_id),
  option_id     TEXT NOT NULL REFERENCES mcq_options(option_id),
  answered_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX idx_mcq_responses_session    ON mcq_responses(session_id);

-- Codebase analysis + durable project knowledge ------------------------------

CREATE TABLE repo_sketches (         -- one row per distinct workspace state
  fingerprint TEXT PRIMARY KEY,
  project_id  TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
  sketch_json TEXT NOT NULL,
  file_count  INTEGER NOT NULL,
  truncated   INTEGER NOT NULL DEFAULT 0,
  created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Deliberately not project_traits: codebase facts do not compete with provider
-- traits for the memory budget, and a multi-select answer writes one row per
-- selected option. They DO age: an answer suppresses its question for
-- KNOWLEDGE_RECONFIRM_DAYS (45) and then returns to be re-confirmed or
-- corrected, and _apply_decay retires one that is never re-confirmed. status
-- 'unknown' is an explicit "Not sure / varies": it suppresses re-asking for the
-- window but is never quoted into a prompt.
CREATE TABLE project_knowledge (
  knowledge_id      TEXT PRIMARY KEY,
  project_id        TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
  question_id       TEXT NOT NULL,
  knowledge_tag     TEXT NOT NULL,
  question_text     TEXT NOT NULL,
  answer_label      TEXT NOT NULL,
  answer_tag        TEXT NOT NULL,
  statement         TEXT NOT NULL,
  value_json        TEXT NOT NULL,
  confidence        REAL NOT NULL DEFAULT 0.55,
  evidence_count    INTEGER NOT NULL DEFAULT 1,
  first_seen        TEXT NOT NULL,
  last_confirmed    TEXT NOT NULL,
  status            TEXT NOT NULL DEFAULT 'active'
                    CHECK (status IN ('active','superseded','stale','unknown')),
  superseded_by     TEXT REFERENCES project_knowledge(knowledge_id),
  source_session_id TEXT
);

-- Covers 'unknown' too: a declined answer still needs exactly one live row per
-- (question, answer_tag), or the re-confirm lookup is non-deterministic.
CREATE UNIQUE INDEX idx_knowledge_one_active
  ON project_knowledge(project_id, question_id, answer_tag)
  WHERE status IN ('active','unknown');

-- What was offered this session: makes the streaming queue refill safe, since
-- a question already logged can never be offered twice.
CREATE TABLE session_question_log (
  session_id  TEXT NOT NULL REFERENCES wait_sessions(session_id) ON DELETE CASCADE,
  question_id TEXT NOT NULL,
  position    INTEGER NOT NULL,
  offered_at  TEXT NOT NULL,
  outcome     TEXT NOT NULL DEFAULT 'offered'
              CHECK (outcome IN ('offered','answered','skipped','timeout')),
  PRIMARY KEY (session_id, question_id)
);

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
    phase: Literal["IDLE", "PREPARING", "WAITING", "ASKING", "CAPTURING",
                   "AGGREGATING", "SNAPSHOT", "DONE"]
    question_queue: list[str]      # question_id, generated before derived
    answers_delta: list[dict]      # captured this session, not yet aggregated
    profile_version: int
    error: str | None
```

Node responsibilities:

#table(
  columns: (auto, 1fr, auto),
  align: (left, left, left),
  table.header([*Node*], [*Responsibility*], [*Writes*]),
  [`prepare_questions`], [Fill the queue from this workspace's analysis, waiting at most
   8s for the deterministic tranche. A pre-filled queue passes straight through, so a
   resumed checkpoint never re-runs prep.],
  [`poll_llm_run`], [Refresh `llm_run_status` from the run monitor.],
    [`llm_run_status`, `phase`],
  [`select_next_question`], [Refill from prep if it is still running, pop the
   highest-priority unasked question, and log it to `session_question_log`.],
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
status, leave the ask–capture loop and aggregate; if the queue holds a question, ask
it; if the queue is empty but prep is still writing, wait briefly (bounded by
`QUEUE_WAIT_TIMEOUT_S`) and re-read the database before deciding.* The loop therefore
ends the moment the engineer's prompt finishes — the app never holds the user hostage
to its own questionnaire — but it no longer ends *before* the model lane has landed
its questions, which on a small workspace used to strand every generated question the
session had just paid for. The edge only ever returns `ask` when the database really
holds an offerable question, because `select_next_question` raises on an empty queue.

`select_next_question` re-reads `build_question_queue` unconditionally on every pass,
not just while prep reports itself unfinished: prep's lifecycle flag answers "is the
thread alive", which is a different question from "are there better questions now".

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
          dg-rect([Questions panel #linebreak() #text(size: 8pt, fill: luma(90))[codebase MCQs]], fill: white),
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
              dg-rect(text(size: 8.5pt)[`repo_sketches`], stroke: 0.5pt + luma(150)),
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
              dg-rect(text(size: 8.5pt)[`mcq_responses`], stroke: 0.5pt + luma(150)),
              dg-rect(text(size: 8.5pt)[`session_question_log`], stroke: 0.5pt + luma(150)),
              dg-rect(text(size: 8.5pt)[`project_knowledge`], stroke: 0.5pt + luma(150)),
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
      dg-rect([`prepare_questions`], fill: white, stereotype: "node"),
      flow-arrow([question queue]),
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
          flow-arrow([input event (option pick / skip)]),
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

The derived profile itself is recursive data — a `codebase` section built from
namespaced MCQ `profile_tag`s, a `budget` section carrying the routing defaults the
gateway budget gate reads, and provenance linking every field back to the sessions that
produced it.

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
        header: text(size: 8pt, weight: "bold")[codebase],
        header-fill: rgb("#fed7aa"),
        fill: white,
        dg-col(
          gap: 0.4em,
          dg-rect(text(size: 8.5pt)[`architecture: [b_to_a]`], stroke: 0.5pt + luma(150)),
          dg-rect(text(size: 8.5pt)[`run_test: [full_suite]`], stroke: 0.5pt + luma(150)),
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
