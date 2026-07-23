// context_memory_architecture.typ — The Wait-Time Optimizer
// Cross-session memory & context manager: capture → digest → consolidate → retrieve → inject.
// Diagrams built with the `facade` package per project convention.

#import "@preview/facade:0.1.0": *

#set document(title: "Wait-Time Optimizer — Cross-Session Memory & Context Manager Architecture")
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
  #text(size: 13pt)[Cross-Session Memory & Context Manager Architecture]
  #v(0.1em)
  #text(size: 9pt, fill: luma(100))[Local · strict · robust — a native desktop system, no web wrappers]
]
#v(1.2em)

= Purpose and Position in the Pipeline

The blueprints so far describe a system with an excellent short-term memory and no
long-term one. The backend schema captures every MCQ answer as an append-only event and
folds it into a versioned profile snapshot; the prompt assembly pipeline
renders the *latest* snapshot into a sealed system prompt; the gateway dispatches that
prompt and records where it went. Each of those stages reasons about the present tense.
What none of them addresses is time: the Wait-Time Optimizer is used across weeks of
engineering work, and the answers an engineer gave in May carry information the June
prompts should benefit from — which constraints have been stable for twenty sessions,
which were revised last Tuesday, what happened the last time a free endpoint timed out.
This document designs the layer that carries that knowledge forward: a cross-session
memory and context manager that captures what each wait session taught us, abstracts
durable project traits out of the noise, and injects a compact, auditable slice of that
history into every subsequent cloud API payload.

The danger with agent memory is that the naive versions of it are actively harmful.
Replaying history verbatim bloats the context window and buries the current constraints
under stale ones; free-running summaries drift, laundering yesterday's guess into
tomorrow's fact; and any memory the system cannot explain is a memory the engineer
cannot trust. The design below therefore commits to three rules before choosing any
technology. *Memory is derived, never primary* — every remembered item traces back to
rows in the append-only response log, so memory can always be rebuilt and never
disagrees with the data it came from. *Retrieval never blocks on the network* — the
read path that assembles a prompt must work offline and in the zero-cost profile,
because a memory system that fails when a free tier throttles is a liability, not a
feature. And *every injection is recorded* — the system can answer, for any past run,
exactly what it was told and why.

= A Memory Taxonomy for a Cloud-API Agent

Rather than inventing an ad-hoc store, the design adopts the memory taxonomy that the
cognitive-architecture literature (CoALA and its descendants) has converged on for
language agents, because it maps cleanly onto components this system already has.
*Working memory* is the state of the task in flight — for us, the LangGraph
`WaitSessionState` dict, checkpointed into SQLite by the graph's checkpointer. It
already exists, it already survives crashes, and the one design decision this document
adds is a boundary: working memory never crosses a session. When `finalize_session`
runs, the checkpoint is done evolving, and anything worth keeping must be explicitly
promoted into the tiers below. *Episodic memory* is the record of what happened, one
entry per closed wait session: which questions were asked, what changed, how the
watched LLM run ended. *Semantic memory* is what the episodes add up to — durable
project traits such as "this project runs exclusively on free tiers", held with an
explicit confidence that rises with confirmation and decays with silence. (The fourth
CoALA tier, procedural memory, is the prompt template set from the assembly blueprint —
versioned files on disk, deliberately outside this document's scope.)

#figure(
  dg-rect(
    header: text(fill: white, weight: "bold")[Memory tiers — one process, one database],
    header-fill: luma(40),
    fill: luma(252),
    inset: (x: 12pt, y: 12pt),
    dg-col(
      gap: 0.7em,
      align-items: "center",
      dg-row(
        gap: 0.8em,
        align-items: "start",
        dg-rect(
          header: text(fill: white, weight: "bold", size: 9pt)[Working memory],
          header-fill: rgb("#5b21b6"),
          fill: rgb("#f5f3ff"),
          dg-col(
            gap: 0.4em,
            dg-rect(text(size: 8.5pt)[`WaitSessionState` dict], fill: white),
            dg-rect(text(size: 8.5pt)[LangGraph checkpoints], fill: white),
            text(size: 8pt, style: "italic", fill: luma(90))[lifespan: one wait session #linebreak() never injected across sessions],
          ),
        ),
        dg-rect(
          header: text(fill: white, weight: "bold", size: 9pt)[Episodic memory],
          header-fill: rgb("#166534"),
          fill: rgb("#f0fdf4"),
          dg-col(
            gap: 0.4em,
            dg-rect(text(size: 8.5pt)[`session_digests`], fill: white),
            dg-rect(text(size: 8.5pt)[`digest_fts` (BM25)], fill: white),
            dg-rect(text(size: 8.5pt)[`digest_vectors`], fill: white, stroke: stroke-dashed),
            text(size: 8pt, style: "italic", fill: luma(90))[lifespan: forever, append-only #linebreak() loaded selectively, by relevance],
          ),
        ),
        dg-rect(
          header: text(fill: white, weight: "bold", size: 9pt)[Semantic memory],
          header-fill: rgb("#9a3412"),
          fill: rgb("#fff7ed"),
          dg-col(
            gap: 0.4em,
            dg-rect(text(size: 8.5pt)[`project_traits`], fill: white),
            dg-rect(text(size: 8.5pt)[`epoch_summaries`], fill: white),
            dg-rect(text(size: 8.5pt)[`profile_snapshots`], fill: white),
            text(size: 8pt, style: "italic", fill: luma(90))[lifespan: consolidated, decays #linebreak() confidence-ranked, always loaded],
          ),
        ),
      ),
      text(size: 8pt, style: "italic", fill: luma(90))[
        all three tiers live in the same WAL-protected `optimizer.db`;
        dashed = optional enrichment, absent when offline],
    ),
  ),
  caption: [The three memory tiers. Promotion is explicit and one-directional:
    working memory is digested into episodes at session close, episodes are
    consolidated into traits and epochs over time.],
  kind: "diagram",
  supplement: [Figure],
)

= Choosing the Retrieval Technology

The fashionable answer — embed everything, store it in a vector database, retrieve by
cosine similarity — deserves a fair hearing, because for many agent systems it is the
right one. It is worth being precise about why most of it is wrong for this one. The
corpus here is small and structured: after a year of daily use, a project accumulates a
few hundred digest rows of one hundred-odd tokens each, not millions of unstructured
documents. The queries are predictable: "the current constraints" (a primary-key
lookup), "the durable traits" (an indexed scan), and "past sessions relevant to this
task" (the only genuinely fuzzy question in the system). And the project's constraints
are unforgiving: retrieval sits on the path that assembles every prompt, so it must
work with no network, no GPU, and no budget.

#table(
  columns: (auto, auto, 1fr),
  align: (left, left, left),
  table.header([*Candidate*], [*Verdict*], [*Why*]),
  [Full-history replay], [rejected],
    [Token cost grows linearly with the response log and the payload changes every
     run, defeating provider prompt caches. Burying current constraints under stale
     ones is precisely the context drift this design exists to prevent.],
  [Rolling summary as the *only* memory], [rejected as sole store],
    [A summary of a summary of a summary is lossy in an unrecoverable, unauditable
     way. Adopted below strictly as a *compaction* layer over the append-only log,
     never as the source of truth.],
  [Managed cloud vector DB #linebreak() (Pinecone-class services)], [rejected],
    [Moves project memory off the engineer's machine, adds a paid dependency, and puts
     a network round-trip inside prompt assembly — three violations of local, strict,
     zero-cost. Absurd overkill for hundreds of rows.],
  [Local embedding model], [rejected],
    [Reintroduces the local-inference hardware assumption this project explicitly
     removed. Users are not expected to have GPUs, and shipping a model beside a Qt
     app is neither strict nor small.],
  [Cloud embedding API #linebreak() + local `sqlite-vec` store], [*adopted as enrichment*],
    [One tiny embedding call per digest, at *write* time only, through the same
     gateway the runs use (Gemini's free-tier embedding model by default). Vectors are
     cached forever in the same SQLite file. If the call fails or the app is offline,
     the vector is simply absent — retrieval degrades, never breaks.],
  [SQLite metadata queries #linebreak() + FTS5 (BM25)], [*chosen backbone*],
    [Zero network, zero cost, deterministic, and transactional with the very rows it
     indexes. FTS5 ships inside SQLite; BM25 ranking is one `ORDER BY rank` away.
     This is the path that must always work — and always does.],
)

The verdict is a hybrid with a deliberate asymmetry. Lexical search over SQLite is the
backbone because it satisfies every constraint unconditionally; semantic search is an
accelerator layered on top because it satisfies them conditionally. The two are fused
at query time with reciprocal rank fusion — the standard trick for combining ranked
lists without comparable scores — so when embeddings exist they sharpen recall, and
when they do not the system silently runs on BM25 alone. At this corpus size,
`sqlite-vec` answers a brute-force cosine scan in microseconds, which is the final
argument against any external vector infrastructure: the entire "vector database" is
one virtual table in a file the application already owns.

= The Memory Store — Schema Additions

Four tables and two virtual tables extend `optimizer.db`. Nothing existing changes:
the response log remains the source of truth, and every new row is derived from it.

```sql
-- Episodic memory: one digest per closed wait session -------------------------

CREATE TABLE session_digests (
  digest_id      TEXT PRIMARY KEY,               -- UUIDv7
  session_id     TEXT NOT NULL UNIQUE REFERENCES wait_sessions(session_id),
  project_id     TEXT NOT NULL REFERENCES projects(project_id),
  digest_json    TEXT NOT NULL,  -- structured delta: answers, run outcome, versions
  summary_text   TEXT NOT NULL,  -- two-sentence NL summary, the retrievable unit
  token_estimate INTEGER NOT NULL,
  created_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE VIRTUAL TABLE digest_fts USING fts5(     -- lexical index, always available
  digest_id UNINDEXED,
  summary_text
);

CREATE VIRTUAL TABLE digest_vectors USING vec0( -- optional sqlite-vec enrichment
  digest_id TEXT PRIMARY KEY,
  embedding FLOAT[768]          -- gemini-embedding-001, MRL-truncated to 768 dims
);

-- Semantic memory: consolidated, confidence-weighted project traits -----------

CREATE TABLE project_traits (
  trait_id       TEXT PRIMARY KEY,
  project_id     TEXT NOT NULL REFERENCES projects(project_id),
  trait_key      TEXT NOT NULL,     -- e.g. "budget.zero_spend_commitment"
  category       TEXT NOT NULL,     -- budget | service | quality | providers | workflow
  statement      TEXT NOT NULL,     -- one sentence, exactly what gets injected
  value_json     TEXT,              -- machine-readable payload for rule checks
  confidence     REAL NOT NULL,     -- 0..1: raised by confirmation, decayed by silence
  evidence_count INTEGER NOT NULL DEFAULT 1,
  first_seen     TEXT NOT NULL,
  last_confirmed TEXT NOT NULL,
  status         TEXT NOT NULL DEFAULT 'active'
                 CHECK (status IN ('active','decayed','superseded')),
  superseded_by  TEXT REFERENCES project_traits(trait_id)
);

CREATE UNIQUE INDEX idx_traits_one_active_per_key
  ON project_traits(project_id, trait_key) WHERE status = 'active';

CREATE TABLE epoch_summaries (      -- rolling summary of digests past the horizon
  epoch_id         TEXT PRIMARY KEY,
  project_id       TEXT NOT NULL REFERENCES projects(project_id),
  first_session_at TEXT NOT NULL,
  last_session_at  TEXT NOT NULL,
  session_count    INTEGER NOT NULL,
  summary_text     TEXT NOT NULL,   -- capped length, recursively re-rolled
  token_estimate   INTEGER NOT NULL,
  superseded       INTEGER NOT NULL DEFAULT 0,
  created_at       TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Audit: exactly what memory each run was given -------------------------------

CREATE TABLE memory_injections (
  injection_id  TEXT PRIMARY KEY,
  run_id        TEXT NOT NULL REFERENCES llm_runs(run_id),
  bundle_json   TEXT NOT NULL,      -- items, scores, token counts, as injected
  bundle_hash   TEXT NOT NULL,      -- sha256 of the canonical bundle_json
  token_total   INTEGER NOT NULL,
  created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);
```

Two schema decisions carry most of the design's weight. The partial unique index
enforces *one active trait per key* — the invariant that makes contradiction impossible
to represent, rather than merely discouraged. A trait is never edited in place: a
revision writes a successor row and points the old row's `superseded_by` at it, so the
full lineage of every belief survives while exactly one version of it can ever be
injected. And the `statement` column stores the trait in the natural-language form the
prompt will carry, written once at consolidation time — the read path formats nothing,
which keeps injection deterministic and byte-stable across runs.

= The Write Path — Capture, Digest, Consolidate

Capture is already solved: `capture_response` writes validated rows during the session,
and this document adds nothing there. The write path proper begins at
`finalize_session`, which gains one responsibility — building the session digest before
the graph reaches `END`. The digest builder is deterministic Python, not an LLM call:
it diffs the session's `answers_delta` against the prior profile version, notes the
watched run's provider, model, and terminal status, and renders a two-sentence
`summary_text` from templates ("Raised `latency_budget_ms` to 8000 after two Groq
timeouts; confirmed Gemini as preferred free provider."). The structured facts land in
`digest_json`; the sentence exists purely to be searched and injected. The digest row,
its FTS entry, and the session close commit in one transaction — a crash can never
produce a closed session without its episode.

Embedding is the step allowed to be unreliable, so it is queued, not inlined. After the
digest commits, an embedding request for `summary_text` is enqueued to the gateway
using whatever profile is active — under `test-free` that means Gemini's free-tier
embedding endpoint, truncated to 768 dimensions via the API's output-dimensionality
parameter to keep vectors small. On success the vector lands in `digest_vectors`; on
failure the queue retries on the next app launch with backoff. The digest is fully
functional the moment it commits — the vector only ever sharpens later recall. The
embedding model's identity and dimension are recorded once in a settings row, and
vectors from different models are never compared: if the configured model changes, old
vectors are dropped and lazily re-embedded rather than mixed.

#figure(
  dg-rect(
    header: text(fill: white, weight: "bold")[Write path — from answered question to abstracted trait],
    header-fill: luma(40),
    fill: luma(252),
    inset: (x: 12pt, y: 12pt),
    dg-col(
      gap: 0.55em,
      align-items: "center",
      dg-rect(
        header: text(fill: white, weight: "bold", size: 9pt)[`wait_session_graph` (LangGraph)],
        header-fill: rgb("#5b21b6"),
        fill: rgb("#f5f3ff"),
        dg-row(
          gap: 0.8em,
          dg-rect([`capture_response` #linebreak() #text(size: 8pt, fill: luma(90))[response rows, all session]], fill: white, stereotype: "node"),
          dg-rect([`finalize_session` #linebreak() #text(size: 8pt, fill: luma(90))[triggers the digest builder]], fill: white, stereotype: "node"),
        ),
      ),
      flow-arrow([session close — one transaction]),
      dg-rect(
        header: text(fill: white, weight: "bold", size: 9pt)[Digest builder (deterministic Python)],
        header-fill: rgb("#166534"),
        fill: rgb("#dcfce7"),
        dg-row(
          gap: 0.8em,
          dg-rect([structured delta → `digest_json`], fill: white, stereotype: "service"),
          dg-rect([templated summary → `summary_text`], fill: white, stereotype: "service"),
          dg-rect([embedding job → queue], fill: white, stroke: stroke-dashed, stereotype: "deferred"),
        ),
      ),
      flow-arrow([after every session · consolidation when triggers fire]),
      dg-rect(
        header: text(fill: white, weight: "bold", size: 9pt)[Consolidation — two lanes],
        header-fill: rgb("#0f766e"),
        fill: rgb("#f0fdfa"),
        dg-row(
          gap: 0.8em,
          align-items: "start",
          dg-rect(
            header: text(size: 8pt, weight: "bold")[rule lane · instant, offline],
            header-fill: rgb("#99f6e4"),
            fill: white,
            dg-col(
              gap: 0.4em,
              dg-rect(text(size: 8.5pt)[MCQ deltas → trait / knowledge upsert], stroke: 0.5pt + luma(150)),
              dg-rect(text(size: 8.5pt)[confirmation → confidence up], stroke: 0.5pt + luma(150)),
              dg-rect(text(size: 8.5pt)[contradiction → supersede], stroke: 0.5pt + luma(150)),
            ),
          ),
          dg-rect(
            header: text(size: 8pt, weight: "bold")[reflection lane · batched, `test-free`],
            header-fill: rgb("#99f6e4"),
            fill: white,
            dg-col(
              gap: 0.4em,
              dg-rect(text(size: 8.5pt)[distil run-outcome patterns], stroke: stroke-dashed),
              dg-rect(text(size: 8.5pt)[roll old digests → epoch], stroke: stroke-dashed),
            ),
          ),
        ),
      ),
      flow-arrow([SQL writes (WAL)]),
      dg-rect(
        header: text(fill: white, weight: "bold", size: 9pt)[SQLite — `optimizer.db`],
        header-fill: rgb("#9a3412"),
        fill: rgb("#ffedd5"),
        dg-row(
          gap: 0.8em,
          dg-rect([`session_digests` + `digest_fts`], fill: white),
          dg-rect([`digest_vectors`], fill: white, stroke: stroke-dashed),
          dg-rect([`project_traits`], fill: white),
          dg-rect([`epoch_summaries`], fill: white),
        ),
      ),
      flow-arrow([decayed traits re-enter the question queue]),
      dg-rect([Question scheduler — stale traits become the next session's re-confirmation questions],
        fill: rgb("#dbeafe"), stroke: stroke-dashed),
    ),
  ),
  caption: [The write path. The rule lane needs no network and runs at every session
    close; the reflection lane batches its small LLM calls onto the zero-cost profile.
    Decay closes the loop by generating questions instead of deleting data.],
  kind: "diagram",
  supplement: [Figure],
)

Consolidation runs in two lanes because the inputs deserve different machinery. The
*rule lane* handles everything structured, and structured answers are most of what this
application collects. The delta's `profile_tag` decides the lane: a namespaced tag
(`architecture:single_module`) is a codebase answer and lands in `project_knowledge`,
while the legacy preference vocabulary still folds into `project_traits`. Either way the
same answer confirmed again raises confidence and stamps `last_confirmed`; a different
answer to the same question supersedes its predecessor. Knowledge rows are deliberately
exempt from decay — how a repository is laid out does not go stale on a timer — and a
multi-select confirm writes one active row per selected option, superseding only rows
from *earlier* sessions. This lane is
pure Python over rows already in the database — instant, deterministic, and available
offline, which is why the system's core memory never depends on a model call. The
*reflection lane* handles what rules cannot: noticing that the last three Groq runs
ended in `failed`, or compressing ten aging digests into a paragraph. It batches these
into one small LLM call every five sessions, dispatched through the gateway under the
`test-free` profile so reflection costs nothing, and its outputs are marked as
model-derived so a suspicious trait can always be traced to its lane. If the free tier
is unreachable, reflection simply waits — the rule lane keeps the memory correct in the
meantime, merely less eloquent.

Decay is the design's answer to staleness, and it deliberately produces questions
rather than deletions. A trait's effective confidence halves every twenty-four sessions
without confirmation; when it falls below 0.35 the trait is marked `decayed`, leaves
the injection set — and is handed to the question scheduler, which asks the engineer to
re-confirm it during the next wait session's idle time. The app's core loop and its
memory hygiene turn out to be the same mechanism: dead time in front of a progress bar
is exactly when a "is USD 0 per month still the budget?" question is cheap to answer,
and a fresh answer re-enters through the rule lane as evidence. Memory maintenance is
thereby *driven by* the product instead of competing with it.

= The Read Path — Retrieval, Scoring, and the Bundle

Retrieval fires when a run is about to be dispatched, and it answers two different
questions with two different mechanisms. The *always-load tier* fetches what every
prompt needs regardless of task: the latest profile snapshot (a primary-key lookup the
assembly pipeline already performs) and the active traits, ranked by
`confidence × 0.5^(sessions_since_confirmed / 24)` and cut at twelve items. No query
enters into this — durable constraints are durable precisely because they apply to
everything. The *query-conditioned tier* is where relevance lives: the engineer's
outgoing prompt text is the query, matched against episode summaries so the payload can
carry the two or three past sessions that actually bear on today's task.

```text
lexical_rank(d)  BM25 over digest_fts          (always available)
vector_rank(d)   cosine KNN over digest_vectors (when embeddings exist)

rrf(d)      =  sum over available rankers of  1 / (60 + rank_r(d))
recency(d)  =  0.5 ^ (age_in_sessions(d) / 12)
score(d)    =  rrf(d) × recency(d)
```

The fusion is reciprocal rank fusion with the conventional constant of 60: each ranker
contributes by rank position rather than raw score, which sidesteps the fact that BM25
scores and cosine similarities live on incomparable scales. The recency factor is an
exponential half-life measured in sessions rather than wall-clock time, because a
project untouched for a month has not actually aged — session count is this system's
natural clock. When the vector table has no entry for a digest (offline write, queue
backlog), that ranker simply contributes nothing for it; when the whole vector table is
cold, retrieval is BM25 alone and remains correct. The top three episodes above a
minimal score threshold survive; on a genuinely novel task nothing matches, and the
episode tier is rightly empty rather than padded with noise.

#figure(
  dg-rect(
    header: text(fill: white, weight: "bold")[Read path — from dispatch trigger to injected context],
    header-fill: luma(40),
    fill: luma(252),
    inset: (x: 12pt, y: 12pt),
    dg-col(
      gap: 0.55em,
      align-items: "center",
      dg-rect([Run dispatch begins — the engineer's prompt text becomes the retrieval query],
        fill: rgb("#dbeafe")),
      flow-arrow([two tiers, queried in parallel]),
      dg-rect(
        header: text(fill: white, weight: "bold", size: 9pt)[Retrieval engine (Python service)],
        header-fill: rgb("#166534"),
        fill: rgb("#dcfce7"),
        dg-row(
          gap: 0.8em,
          align-items: "start",
          dg-rect(
            header: text(size: 8pt, weight: "bold")[always-load tier],
            header-fill: rgb("#bbf7d0"),
            fill: white,
            dg-col(
              gap: 0.4em,
              dg-rect(text(size: 8.5pt)[latest `profile_snapshots` row], stroke: 0.5pt + luma(150)),
              dg-rect(text(size: 8.5pt)[top-12 traits #linebreak() #text(size: 7.5pt, fill: luma(90))[confidence × recency decay]], stroke: 0.5pt + luma(150)),
              dg-rect(text(size: 8.5pt)[active epoch summary], stroke: 0.5pt + luma(150)),
            ),
          ),
          dg-rect(
            header: text(size: 8pt, weight: "bold")[query-conditioned tier],
            header-fill: rgb("#bbf7d0"),
            fill: white,
            dg-col(
              gap: 0.4em,
              dg-rect(text(size: 8.5pt)[FTS5 BM25 match], stroke: 0.5pt + luma(150)),
              dg-rect(text(size: 8.5pt)[`sqlite-vec` KNN], stroke: stroke-dashed),
              dg-rect(text(size: 8.5pt)[RRF fusion × recency → top-3 episodes], stroke: 0.5pt + luma(150)),
            ),
          ),
        ),
      ),
      flow-arrow([candidate items with scores]),
      dg-rect(
        header: text(fill: white, weight: "bold", size: 9pt)[Token budgeter],
        header-fill: rgb("#9f1239"),
        fill: rgb("#ffe4e6"),
        dg-row(
          gap: 0.8em,
          dg-rect([per-class caps from the dispatch profile's model window], fill: white, stereotype: "gate"),
          dg-rect([fixed trim order: epoch → episodes → traits], fill: white, stereotype: "gate"),
        ),
      ),
      flow-arrow([frozen, sorted, hashed]),
      dg-rect([`MemoryBundle` #linebreak() #text(size: 8pt, fill: luma(90))[typed · immutable · `bundle_hash` recorded in `memory_injections`]],
        fill: white, stereotype: "model"),
      flow-arrow([handed to prompt assembly as `ctx.memory`]),
      dg-rect(
        header: text(fill: white, weight: "bold", size: 9pt)[Prompt assembly → gateway],
        header-fill: rgb("#5b21b6"),
        fill: rgb("#ede9fe"),
        dg-row(
          gap: 0.8em,
          dg-rect([`_memory_context.j2` renders the bundle], fill: white),
          dg-rect([sealed envelope → provider adapter], fill: white),
        ),
      ),
    ),
  ),
  caption: [The read path. Everything left of the budgeter is candidate generation;
    everything right of it is deterministic. The bundle hash makes each run's memory
    slice reproducible and auditable.],
  kind: "diagram",
  supplement: [Figure],
)

The retrieval engine's output is a frozen, typed object — the same type-boundary
discipline the assembly pipeline applies to profile data. Collections are sorted at
construction, the natural-language fields are copied verbatim from the database, and
the canonical JSON form is hashed so that `memory_injections` can record precisely
what this run was told:

```python
@dataclass(frozen=True)
class TraitItem:
    trait_key: str
    statement: str          # verbatim from project_traits.statement
    confidence: float
    evidence_count: int
    last_confirmed: str

@dataclass(frozen=True)
class EpisodeItem:
    session_id: str
    summary: str            # verbatim from session_digests.summary_text
    relevance: float        # fused score, for the audit log and the XML attribute
    ended_at: str

@dataclass(frozen=True)
class MemoryBundle:
    consolidated_at: str            # ISO-8601 UTC of the last consolidation pass
    traits: list[TraitItem]         # sorted by trait_key — determinism, not rank
    epoch_summary: str | None
    episodes: list[EpisodeItem]     # sorted by ended_at, newest first
    token_estimate: int
    bundle_hash: str                # sha256 of the canonical JSON form
```

= Token Window Management and Compaction

The memory layer's token discipline rests on a compaction ladder in which each level is
roughly an order of magnitude smaller than the one below, and nothing is ever deleted —
levels stop being *loaded*, never stop existing. Level zero is the append-only response
log, the source of truth, unbounded and unread by prompts. Level one is the session
digest, capped at roughly 120 tokens. Level two is the trait store, one sentence per
belief. Level three is the epoch summary: once more than eight digests fall outside the
recent horizon, the reflection lane folds the oldest of them — together with the
previous epoch's summary — into a new epoch row of at most 300 tokens, supersedes the
old epoch, and the folded digests stop being loaded individually. This is recursive
summarisation in the MemGPT tradition, but anchored: because digests survive below it,
a mis-summarised epoch can always be recomputed, which is what makes an aggressive
compaction policy safe to run unattended.

The injection budget is computed per dispatch, from the model actually being targeted,
because the gateway's profiles span three orders of magnitude: frontier Claude and
Gemini models offer windows around a million tokens, while free endpoints can offer as
little as eight thousand. The rule is that the memory block may occupy at most fifteen
percent of the model's context window and never more than 2,000 tokens — memory
seasons the prompt, it must never crowd out the task. Within that ceiling, classes have
individual caps and a fixed trim order:

#table(
  columns: (auto, auto, auto, auto),
  align: (left, left, right, left),
  table.header([*Payload block*], [*Source*], [*Token cap*], [*Under pressure*]),
  [`<identity>` + `<response_contract>`], [static partials], [350], [never trimmed],
  [`<project_profile>`], [latest snapshot], [600], [never trimmed — constraints are the product],
  [`<memory_context>` / `<epoch>`], [active epoch summary], [300], [trimmed first — broad history, least task-specific],
  [`<memory_context>` / `<episode>`], [top-3 matched digests], [450], [trimmed second, lowest score first],
  [`<memory_context>` / `<trait>`], [top-12 active traits], [500], [trimmed last, never below the top 3],
)

On an 8k-window free model the arithmetic collapses the memory block to its trait floor
and hands everything else to the task — which is correct behaviour, not degraded
behaviour: a small model needs the three highest-confidence constraints far more than
it needs history. Token counts are produced by a deliberately boring estimator —
`ceil(len(text) / 4 × 1.15)` — chosen over the providers' token-counting endpoints for
the same reason retrieval is offline-first: a network call inside prompt assembly would
make the budget nondeterministic and the build fragile. The fifteen-percent margin in
the estimator absorbs tokenizer variance across providers; the estimator itself is
periodically calibrated in a maintenance task against Anthropic's `count_tokens`
endpoint, which is the correct place for a network call — telemetry, never the hot
path.

Determinism buys one further optimisation that matters unusually much for an unfunded
project: provider prompt caching. Anthropic caches byte-exact prompt prefixes at
explicit `cache_control` breakpoints (with minimum cacheable prefixes between one and
four thousand tokens depending on model, and a five-minute default TTL), OpenAI applies
automatic prefix caching above a similar threshold, and Gemini performs implicit prefix
caching of its own. All three reward the same property: bytes that do not change
between requests, positioned before bytes that do. Because the memory block is rendered
from a sorted, frozen bundle, it is byte-identical for every run between consolidation
passes — so ordering the envelope by *descending stability* lets consecutive runs share
a cached prefix covering identity, memory, and usually the profile. A well-behaved
memory layer does not merely avoid costing tokens; between snapshots it makes the
tokens it does cost nearly free.

= Injection into the Sealed Envelope

The final step is deliberately anticlimactic, because all the machinery above exists so
that injection can be trivial. The assembly pipeline's `PromptContext` gains one field
— `memory: MemoryBundle | None` — and the template set gains one guarded partial,
`_memory_context.j2`, bumping the set to version 1.1.0. The envelope's omission
semantics carry over unchanged: a project with no consolidated memory yet renders no
`<memory_context>` element at all, because an empty memory block would assert "nothing
has ever happened", which is a stronger claim than "we have not learned anything yet".

```jinja
{#- _memory_context.j2 — consolidated cross-session memory -#}
<memory_context consolidated_at="{{ ctx.memory.consolidated_at }}">
{% for t in ctx.memory.traits %}
  <trait key="{{ t.trait_key }}" confidence="{{ "%.2f" | format(t.confidence) }}"
         evidence="{{ t.evidence_count }}" last_confirmed="{{ t.last_confirmed }}">
    {{- t.statement | xml_escape -}}
  </trait>
{% endfor %}
{% if ctx.memory.epoch_summary %}
  <epoch>{{ ctx.memory.epoch_summary | xml_escape }}</epoch>
{% endif %}
{% for e in ctx.memory.episodes %}
  <episode session="{{ e.session_id }}" ended="{{ e.ended_at }}"
           relevance="{{ "%.2f" | format(e.relevance) }}">
    {{- e.summary | xml_escape -}}
  </episode>
{% endfor %}
</memory_context>
```

The provenance attributes are not decoration — they are the anti-drift mechanism made
visible to the model. A downstream model reading `confidence="0.97" evidence="9"`
against `confidence="0.55" evidence="1"` can calibrate how hard to lean on each claim,
and the `relevance` attribute tells it an episode was retrieved for this task rather
than always present. The engineer gets the same transparency from the other side: the
`memory_injections` row for any run in the Run Monitor expands to the exact bundle,
scores and all, that shaped it.

#figure(
  dg-rect(
    header: text(fill: white, weight: "bold")[Sealed envelope v1.1.0 — ordered by descending stability],
    header-fill: luma(40),
    fill: luma(252),
    inset: (x: 12pt, y: 12pt),
    dg-col(
      gap: 0.5em,
      align-items: "center",
      dg-rect([`<identity>` #linebreak() #text(size: 8pt, fill: luma(90))[static — changes only with the template set]], fill: white),
      dg-rect(
        header: text(fill: white, weight: "bold", size: 8.5pt)[`<memory_context consolidated_at>`],
        header-fill: rgb("#0f766e"),
        fill: rgb("#f0fdfa"),
        dg-col(
          gap: 0.4em,
          align-items: "center",
          dg-rect([`<trait>` × K — confidence, evidence, last-confirmed attributes], fill: white, stroke: stroke-dashed),
          dg-rect([`<epoch>` — one rolled summary of the distant past], fill: white, stroke: stroke-dashed),
          dg-rect([`<episode>` × 3 — task-matched recent sessions], fill: white, stroke: stroke-dashed),
          text(size: 8pt, style: "italic", fill: luma(90))[changes only at consolidation — cacheable across runs],
        ),
      ),
      dg-rect([`<project_profile>` #linebreak() #text(size: 8pt, fill: luma(90))[current constraints — changes with every snapshot version]], fill: white),
      dg-rect([`<response_contract>` #linebreak() #text(size: 8pt, fill: luma(90))[static, but last — recency outranks cache position here]], fill: white),
      text(size: 8pt, style: "italic", fill: luma(90))[
        dashed = present only when the bundle carries the data; absent blocks are omitted, never emptied],
    ),
  ),
  caption: [The revised envelope. Stability decreases top to bottom, maximising the
    shared prefix that provider caches can reuse; the response contract stays last
    because instruction recency outweighs its cache position.],
  kind: "diagram",
  supplement: [Figure],
)

A rendered fragment shows the end state of the whole pipeline — history compressed to
its load-bearing residue, every claim carrying its pedigree:

```xml
<memory_context consolidated_at="2026-07-17T09:41:02Z">
  <trait key="budget.zero_spend_commitment" confidence="0.97"
         evidence="9" last_confirmed="2026-07-16">
    The project runs exclusively on free-tier quotas; treat any paid
    recommendation as a constraint violation, not an upgrade suggestion.
  </trait>
  <trait key="providers.gemini_preferred" confidence="0.82"
         evidence="5" last_confirmed="2026-07-15">
    Google Gemini is the preferred free provider; Groq is acceptable
    for latency-tolerant runs only.
  </trait>
  <epoch>
    Fourteen sessions between May and late June established the free-only
    budget posture, tightened the latency budget twice, and recorded two
    provider switches away from rate-limited endpoints.
  </epoch>
  <episode session="0197f3a2-…" ended="2026-07-16" relevance="0.81">
    Raised latency_budget_ms to 8000 after two Groq timeouts; confirmed
    Gemini as preferred free provider.
  </episode>
</memory_context>
```

Because the bundle hash is stamped into `memory_injections` and the rendered block
participates in the envelope's existing `prompt_hash`, the reproducibility guarantee
from the assembly blueprint extends across time: two runs with equal prompt hashes were
shaped by byte-identical constraints *and* byte-identical memory, whichever week they
ran in. The memory layer thus ends where the rest of the system begins — a pure
function from the append-only log to a small, sealed, explainable slice of context,
strict and local in its bones, spending the network and the engineer's free quotas
only where they genuinely buy something.
