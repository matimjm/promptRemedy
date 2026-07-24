// api_gateway_architecture.typ — The Wait-Time Optimizer
// Multi-provider API gateway & fallback router: in-process LiteLLM routing,
// failover state machine, Windows Credential Locker key storage, and
// cross-provider cost tracking. Diagrams built with `facade` per convention.

#import "@preview/facade:0.1.0": *

#set document(title: "Wait-Time Optimizer — Multi-Provider API Gateway & Fallback Router")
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
  #text(size: 13pt)[Multi-Provider API Gateway & Fallback Router]
  #v(0.1em)
  #text(size: 9pt, fill: luma(100))[Local · strict · robust — a native desktop system, no web wrappers]
]
#v(1.2em)

= Purpose and Position in the Pipeline

The prompt-assembly pipeline ends with a sealed, provider-agnostic prompt artifact and
a versioned profile snapshot that says what the project may spend and which providers
it may touch. The gateway is the component that turns that artifact into an actual
HTTPS call — and, crucially, into a *successful* one. Hosted LLM endpoints fail in
mundane, predictable ways: free tiers answer `429` the moment a quota window closes,
frontier APIs return `503` during load shedding, keys expire, networks stall. A desktop
tool that a single engineer runs all day cannot treat any of these as fatal; it must
route around them silently and account for every token it spends while doing so.

The gateway therefore owns four responsibilities, and nothing else: *dispatch* (turn a
sealed artifact plus a routing profile into a provider call), *failover* (retry,
cool down, and re-route across the two provider tiers when a call fails), *credentials*
(resolve provider API keys — free-tier and BYOK alike — from the Windows Credential
Locker at call time, never earlier and never onto disk), and *accounting* (record
tokens, latency, and dollar cost for
every attempt, successful or not, so the budget gate has real numbers to enforce).
It sits between the LangGraph orchestrator and the outside world; no other component
in the application is allowed to open a network connection to an LLM provider.

Two constraints carry over from the rest of the system unchanged. Everything runs in
the one local process — the gateway is a Python service object, not a sidecar or a
proxy daemon. And the zero-cost path is first-class: the `test-free` profile must be
able to drive the entire gateway, failover included, without a paid key or a single
billable token.

= Choosing the Routing Technology

Three candidate shapes were evaluated for the routing core. The first is the *LiteLLM
proxy server*, the industry's usual answer to multi-provider routing: a standalone
gateway process that speaks the OpenAI wire format and hides every provider behind it.
It is rejected here not on capability but on architecture — it is a second server to
install, start, monitor, and secure, which directly contradicts the single-process,
no-extra-services rule this project is built on. The second shape is a *hand-rolled
router*: provider-native SDKs wrapped in `tenacity` retry decorators and a small
dispatch table. This keeps dependencies minimal, but in practice it means
re-implementing exactly the things that are hard to get right — per-provider exception
taxonomies, fallback group semantics, cooldown bookkeeping, and a maintained price map
for cost attribution — and maintaining them forever as providers drift.

The decision is the third shape: the *LiteLLM Python SDK used in-process*, specifically
its `Router` class, wrapped in our own facade. `litellm.Router` gives us a unified
OpenAI-format calling convention across Anthropic, OpenAI, Google, Groq, OpenRouter,
and Mistral; deployment lists with per-deployment `rpm` caps; fallback groups with
automatic cooldown of failing deployments; and `completion_cost()` backed by a
maintained model price map. All of it runs inside the PySide6 host process as ordinary
Python. The wrapper — a single `GatewayService` class — is not ceremony: it is the
seam that keeps `litellm` an implementation detail. LangGraph nodes and the `UiBridge`
talk only to `GatewayService`; if LiteLLM is ever replaced, the blast radius is one
module. The facade also carries the three behaviours LiteLLM does not own: the budget
gate fed by profile snapshots, the keyring credential resolver, and the append-only
attempt log in SQLite.

At startup, `GatewayService` reads the active profile from `providers.toml`
(`--provider-profile test-free` swaps profiles wholesale, exactly as elsewhere in the
app) and compiles it into the Router's deployment list. Profiles are routing metadata
only — model names, fallback order, `rpm_cap` throttles. Secrets never appear in this
file.

= Gateway Overview

#figure(
  dg-rect(
    header: text(fill: white, weight: "bold")[Wait-Time Optimizer — single local process boundary
      #h(6pt) #text(size: 8pt, weight: "regular")[(dashed boxes are outside the process)]],
    header-fill: luma(40),
    fill: luma(252),
    inset: (x: 12pt, y: 12pt),
    dg-col(
      gap: 0.6em,
      align-items: "center",
      dg-row(
        gap: 0.8em,
        align-items: "start",
        dg-rect(
          header: text(fill: white, weight: "bold", size: 9pt)[LangGraph orchestrator],
          header-fill: rgb("#5b21b6"),
          fill: rgb("#ede9fe"),
          dg-rect([run dispatcher node #linebreak()
            #text(size: 8pt, fill: luma(90))[sealed artifact + profile snapshot]], fill: white),
        ),
        dg-rect(
          header: text(fill: white, weight: "bold", size: 9pt)[Settings panel (QML)],
          header-fill: rgb("#1e40af"),
          fill: rgb("#dbeafe"),
          dg-rect([key entry via `UiBridge` #linebreak()
            #text(size: 8pt, fill: luma(90))[`store_api_key` / `key_invalid` signals]], fill: white),
        ),
      ),
      flow-arrow([`complete(artifact, profile)` · key store & validation]),
      dg-rect(
        header: text(fill: white, weight: "bold", size: 9pt)[`GatewayService` — the only network-facing component],
        header-fill: rgb("#166534"),
        fill: rgb("#dcfce7"),
        dg-row(
          gap: 0.7em,
          dg-rect([budget gate #linebreak()
            #text(size: 8pt, fill: luma(90))[profile cost ceiling]], fill: white, stereotype: "guard"),
          dg-rect([credential resolver #linebreak()
            #text(size: 8pt, fill: luma(90))[keyring, call-time]], fill: white, stereotype: "service"),
          dg-rect([cooldown ledger #linebreak()
            #text(size: 8pt, fill: luma(90))[in-memory, TTL]], fill: white, stereotype: "service"),
          dg-rect([attempt logger #linebreak()
            #text(size: 8pt, fill: luma(90))[tokens · latency · cost]], fill: white, stereotype: "service"),
        ),
      ),
      flow-arrow([eligible deployments · resolved key (memory only)]),
      dg-rect(
        header: text(fill: white, weight: "bold", size: 9pt)[LiteLLM `Router` (in-process SDK)],
        header-fill: rgb("#5b21b6"),
        fill: rgb("#f5f3ff"),
        dg-col(
          gap: 0.5em,
          align-items: "center",
          dg-rect(
            header: text(size: 8pt, weight: "bold")[free open-endpoint tier — primary path · zero-cost · free signup token, no card],
            header-fill: rgb("#ddd6fe"),
            fill: white,
            dg-row(
              gap: 0.6em,
              dg-rect(text(size: 8.5pt)[Groq], stroke: 0.5pt + luma(150)),
              dg-rect(text(size: 8.5pt)[AI Studio #linebreak() free tier], stroke: 0.5pt + luma(150)),
              dg-rect(text(size: 8.5pt)[OpenRouter #linebreak() `:free`], stroke: 0.5pt + luma(150)),
              dg-rect(text(size: 8.5pt)[Mistral #linebreak() free tier], stroke: 0.5pt + luma(150)),
            ),
          ),
          flow-arrow([fallback group: free pool exhausted #sym.arrow.b BYOK frontier (only when a key exists)]),
          dg-rect(
            header: text(size: 8pt, weight: "bold")[BYOK frontier tier — optional upgrade · user's own keys],
            header-fill: rgb("#ddd6fe"),
            fill: white,
            dg-row(
              gap: 0.6em,
              dg-rect(text(size: 8.5pt)[Anthropic #linebreak() Claude], stroke: 0.5pt + luma(150)),
              dg-rect(text(size: 8.5pt)[OpenAI #linebreak() ChatGPT], stroke: 0.5pt + luma(150)),
              dg-rect(text(size: 8.5pt)[Google #linebreak() Gemini], stroke: 0.5pt + luma(150)),
            ),
          ),
        ),
      ),
      flow-arrow([reads & writes crossing the process boundary]),
      dg-row(
        gap: 0.8em,
        align-items: "start",
        dg-rect(
          header: text(size: 8pt, weight: "bold")[Windows Credential Locker],
          header-fill: rgb("#fecaca"),
          fill: white,
          stroke: stroke-dashed,
          dg-col(
            gap: 0.4em,
            dg-rect(text(size: 8.5pt)[per-user DPAPI vault], stroke: 0.5pt + luma(150)),
            dg-rect(text(size: 8.5pt)[via `keyring`], stroke: 0.5pt + luma(150)),
          ),
        ),
        dg-rect(
          header: text(size: 8pt, weight: "bold")[SQLite `optimizer.db`],
          header-fill: rgb("#fed7aa"),
          fill: white,
          dg-col(
            gap: 0.4em,
            dg-rect(text(size: 8.5pt)[`gateway_attempts`], stroke: 0.5pt + luma(150)),
            dg-rect(text(size: 8.5pt)[`llm_runs` rollup], stroke: 0.5pt + luma(150)),
          ),
        ),
        dg-rect(
          header: text(size: 8pt, weight: "bold")[Hosted provider endpoints],
          header-fill: rgb("#fecaca"),
          fill: white,
          stroke: stroke-dashed,
          dg-col(
            gap: 0.4em,
            dg-rect(text(size: 8.5pt)[HTTPS only], stroke: 0.5pt + luma(150)),
            dg-rect(text(size: 8.5pt)[keys in headers, never in URLs], stroke: 0.5pt + luma(150)),
          ),
        ),
      ),
    ),
  ),
  caption: [Gateway overview. `GatewayService` is the single seam between the
    application and the network; the LiteLLM Router beneath it fans out across the
    two provider tiers. Dashed containers live outside the process.],
  kind: "diagram",
  supplement: [Figure],
)

= The Failover State Machine

A gateway request is a small state machine, not a single call. It begins at the budget
gate, walks an ordered deployment list, and ends in exactly one of two terminal
states: `DELIVERED`, with usage recorded, or `EXHAUSTED`, with a structured error the
UI can explain. The machine's central discipline is that *the response status decides
the path* — a `429` and a `503` look identical to a naive retry loop, but they mean
different things and deserve different treatment.

#figure(
  placement: auto,
  dg-rect(
    header: text(fill: white, weight: "bold")[Failover state machine — one gateway request],
    header-fill: luma(40),
    fill: luma(252),
    inset: (x: 12pt, y: 12pt),
    dg-col(
      gap: 0.45em,
      align-items: "center",
      dg-circle(text(size: 8.5pt)[START], fill: rgb("#e5e7eb")),
      flow-arrow([sealed prompt artifact + routing profile]),
      dg-rect([`budget_gate` — profile ceilings checked *before* any network I/O],
        fill: white, stereotype: "guard"),
      flow-arrow([within budget (a \$0 ceiling keeps only zero-cost deployments eligible)]),
      dg-rect([`select_deployment` — next in fallback order, skipping cooldown-ledger entries],
        fill: white, stereotype: "state"),
      flow-arrow([HTTPS attempt through the LiteLLM deployment]),
      dg-rect([`attempt_call` — every attempt appended to `gateway_attempts`],
        fill: white, stereotype: "state"),
      flow-arrow([outcome classified by HTTP status]),
      dg-row(
        gap: 0.7em,
        align-items: "start",
        dg-rect(
          header: text(fill: white, weight: "bold", size: 8.5pt)[2xx — success],
          header-fill: rgb("#166534"),
          fill: rgb("#dcfce7"),
          dg-col(
            gap: 0.4em,
            align-items: "center",
            dg-rect(text(size: 8.5pt)[`record_usage` #linebreak()
              #text(size: 8pt, fill: luma(90))[tokens · latency · `completion_cost()`]], fill: white),
            flow-arrow([rollup into `llm_runs`]),
            dg-rect(text(size: 8.5pt)[`deliver` to caller], fill: white, status: green),
          ),
        ),
        dg-rect(
          header: text(fill: white, weight: "bold", size: 8.5pt)[429 rate limit · 503/502 unavailable · timeout],
          header-fill: rgb("#92400e"),
          fill: rgb("#fef3c7"),
          dg-col(
            gap: 0.4em,
            align-items: "center",
            dg-rect(
              header: text(size: 8pt, weight: "bold")[429 backoff loop
                #h(4pt) #sym.arrow.ccw #h(2pt) at most 2 re-attempts],
              header-fill: rgb("#fde68a"),
              fill: white,
              dg-col(
                gap: 0.35em,
                align-items: "center",
                dg-rect(text(size: 8.5pt)[honour `Retry-After` if #sym.lt.eq 20 s #linebreak()
                  #text(size: 8pt, fill: luma(90))[else exponential: 1 s base · 20 s cap · full jitter]],
                  stroke: 0.5pt + luma(150)),
                text(size: 8pt, style: "italic", fill: luma(90))[
                  #sym.arrow.ccw re-attempt same deployment],
              ),
            ),
            dg-rect(text(size: 8.5pt)[503 / 502: no same-deployment retry #linebreak()
              #text(size: 8pt, fill: luma(90))[timeout: one retry, then treat as 503]], fill: white),
            flow-arrow([retries spent]),
            dg-rect(text(size: 8.5pt)[cooldown ledger entry (TTL) #linebreak()
              #text(size: 8pt, fill: luma(90))[then fail over]], fill: white),
          ),
        ),
        dg-rect(
          header: text(fill: white, weight: "bold", size: 8.5pt)[401/403 auth · 400 invalid],
          header-fill: rgb("#991b1b"),
          fill: rgb("#fee2e2"),
          dg-col(
            gap: 0.4em,
            align-items: "center",
            dg-rect(text(size: 8.5pt)[401/403: pull deployment #linebreak()
              #text(size: 8pt, fill: luma(90))[`key_invalid` signal #sym.arrow.r Settings]], fill: white),
            dg-rect(text(size: 8.5pt)[400 context length: re-route to #linebreak()
              larger-context deployment only], fill: white),
            dg-rect(text(size: 8.5pt)[400 otherwise: fail the run #linebreak()
              #text(size: 8pt, fill: luma(90))[no failover — it fails everywhere]], fill: white),
          ),
        ),
      ),
      flow-arrow([failover #sym.arrow.ccw back to `select_deployment` with the next deployment — until none remain]),
      dg-row(
        gap: 1.2em,
        dg-circle(text(size: 8.5pt)[DELIVERED], fill: rgb("#bbf7d0")),
        dg-circle(text(size: 8.5pt)[EXHAUSTED], fill: rgb("#fecaca")),
      ),
    ),
  ),
  caption: [The failover state machine. The three outcome columns are the heart of the
    design: success records and delivers, throttling and outages back off then fail
    over, and non-retryable errors either re-route or fail fast. Only when the
    fallback order is exhausted does the request end in `EXHAUSTED`.],
  kind: "diagram",
  supplement: [Figure],
)

== Retry Policy

The retry logic is deliberately asymmetric across status classes. A `429` is the
provider saying *slow down, but do come back* — so the gateway waits, honouring an
explicit `Retry-After` header when the provider sends one and it is short enough to be
worth sleeping through (twenty seconds; a free tier asking for a five-minute wait is
better served by failing over). Absent a usable header, it applies exponential backoff
with full jitter — a first wait of about a second, doubling to a cap of twenty — and
re-attempts the same deployment at most twice, because on shared free endpoints the
quota window usually reopens within seconds and the jitter keeps a burst of retries
from stampeding in step. A `503` or `502` is a different message entirely: *this
service is down right now*, and immediate re-attempts mostly waste the user's waiting
time, so the gateway performs no same-deployment retry and fails over at once. Network
timeouts sit between the two — one immediate retry forgives a dropped packet, after
which they are treated exactly like a `503`.

Whenever retries are spent, the deployment is written into the *cooldown ledger*: an
in-memory map from deployment id to an expiry timestamp (sixty seconds after a `429`,
or the provider's own `Retry-After` if longer; thirty after a `503` or repeated
timeout). While the entry lives, `select_deployment` simply skips that deployment, so
a rate-limited free endpoint is never hammered by the very failover loop that just
backed away from it — the request moves on, and the *next* request quietly gets the
endpoint back once the TTL lapses. Auth failures are harsher: a `401` or `403` pulls
the deployment from rotation entirely until the key changes, and raises the
`key_invalid` signal so the Settings panel can tell the user which provider needs
attention rather than letting a dead key silently eat a failover slot on every run.

#table(
  columns: (auto, auto, 1.5fr, 1fr, 1fr),
  align: (left, left, left, left, left),
  table.header(
    [*Outcome*], [*Same-deployment retries*], [*Backoff*], [*Cooldown*], [*Then*],
  ),
  [`429`], [#sym.lt.eq 2], [`Retry-After` if #sym.lt.eq 20 s, else exponential: 1 s base, 20 s cap, full jitter],
    [60 s or `Retry-After`], [fail over],
  [`503` / `502` / `500`], [0], [—], [30 s], [fail over],
  [timeout], [1], [fixed 2 s], [30 s after 2nd], [fail over],
  [`401` / `403`], [0], [—], [out of rotation until key changes], [fail over + `key_invalid`],
  [`400` context length], [0], [—], [—], [re-route to larger-context deployment],
  [`400` other], [0], [—], [—], [fail the run — no failover],
)

The `test-free` profile exercises this machinery constantly and deliberately: free
tiers throttle early and often, which makes the zero-cost path not just a budget
necessity but the best failover test rig the project has. Its `rpm_cap` values are set
*below* each endpoint's published limit, so the Router's own client-side throttle
absorbs most pressure before a `429` ever crosses the wire.

= Secure Credential Storage and Retrieval

API keys are the only secrets this application handles, and the policy for them is
absolute: a key exists in exactly two places — the Windows Credential Locker, and
transiently in process memory during a call. It is never written to SQLite, never to
`providers.toml`, never to a log line, and never echoed back to the UI after entry.

The `keyring` library provides the bridge. On Windows it selects its `WinVaultKeyring`
backend automatically, which stores each secret as a *generic credential* in the
per-user Credential Locker — encrypted at rest by DPAPI under the user's Windows logon,
readable only from that user's session, and managed by the OS rather than by us. The
namespace is fixed: the service name is always `wait-time-optimizer`, and the username
is the provider id (`anthropic`, `openai`, `google`, or a free-endpoint id for
free-quota keys, which travel the identical path — the free tier merely makes them
optional rather than absent).

#figure(
  dg-rect(
    header: text(fill: white, weight: "bold")[Secure credential flow — `keyring` #sym.arrow.r Windows Credential Locker],
    header-fill: luma(40),
    fill: luma(252),
    inset: (x: 12pt, y: 12pt),
    dg-col(
      gap: 0.6em,
      align-items: "center",
      dg-row(
        gap: 0.9em,
        align-items: "start",
        dg-rect(
          header: text(fill: white, weight: "bold", size: 8.5pt)[storing a key — once, in Settings],
          header-fill: rgb("#1e40af"),
          fill: rgb("#dbeafe"),
          dg-col(
            gap: 0.5em,
            align-items: "center",
            dg-rect(text(size: 8.5pt)[QML key field #linebreak()
              #text(size: 8pt, fill: luma(90))[masked entry, never re-displayed]], fill: white),
            flow-arrow([`UiBridge` slot `store_api_key(provider, key)`]),
            dg-rect(text(size: 8.5pt)[validation ping #linebreak()
              #text(size: 8pt, fill: luma(90))[cheap list-models call, zero tokens]], fill: white, stereotype: "guard"),
            flow-arrow([valid — else `key_invalid`, nothing stored]),
            dg-rect(text(size: 8.5pt)[`keyring.set_password(` #linebreak()
              `"wait-time-optimizer",` #linebreak() `provider, key)`], fill: white),
          ),
        ),
        dg-rect(
          header: text(fill: white, weight: "bold", size: 8.5pt)[resolving a key — on every dispatch],
          header-fill: rgb("#166534"),
          fill: rgb("#dcfce7"),
          dg-col(
            gap: 0.5em,
            align-items: "center",
            dg-rect(text(size: 8.5pt)[`GatewayService` credential resolver], fill: white),
            flow-arrow([`keyring.get_password("wait-time-optimizer", provider)`]),
            dg-rect(text(size: 8.5pt)[held in process memory only #linebreak()
              #text(size: 8pt, fill: luma(90))[injected into the deployment at call time]], fill: white),
            flow-arrow([HTTPS `Authorization` header — never a URL parameter]),
            dg-rect(text(size: 8.5pt)[provider endpoint], fill: white, stroke: stroke-dashed),
          ),
        ),
      ),
      flow-arrow([both paths terminate in the same OS vault]),
      dg-rect(
        header: text(size: 8pt, weight: "bold")[Windows Credential Locker — per-user DPAPI encryption, OS-managed],
        header-fill: rgb("#fecaca"),
        fill: white,
        stroke: stroke-dashed,
        dg-row(
          gap: 0.6em,
          dg-rect(text(size: 8.5pt)[`wait-time-optimizer` / `anthropic`], stroke: 0.5pt + luma(150)),
          dg-rect(text(size: 8.5pt)[`wait-time-optimizer` / `openai`], stroke: 0.5pt + luma(150)),
          dg-rect(text(size: 8.5pt)[`wait-time-optimizer` / `google`], stroke: 0.5pt + luma(150)),
        ),
      ),
      dg-row(
        gap: 0.6em,
        dg-rect(text(size: 8.5pt)[never in SQLite], fill: rgb("#fee2e2"), stroke: 0.5pt + luma(150)),
        dg-rect(text(size: 8.5pt)[never in `providers.toml`], fill: rgb("#fee2e2"), stroke: 0.5pt + luma(150)),
        dg-rect(text(size: 8.5pt)[never in logs — redaction filter], fill: rgb("#fee2e2"), stroke: 0.5pt + luma(150)),
      ),
    ),
  ),
  caption: [The two credential paths. Storage happens once, behind a validation ping;
    retrieval happens on every dispatch and lives only in process memory. The
    Credential Locker (dashed) is the OS's vault, not ours.],
  kind: "diagram",
  supplement: [Figure],
)

The store path runs entirely behind the `UiBridge`: the Settings panel's masked field
hands the key to the `store_api_key` slot, which fires a *validation ping* — the
cheapest authenticated request the provider offers, typically a model-list call that
costs no tokens — before anything is persisted. A key that fails validation is
discarded on the spot and the panel is told why; a key that passes goes straight into
`keyring.set_password` and is immediately forgotten by the UI layer, which from then on
only ever displays *configured / not configured*. The retrieve path is symmetric and
lazy: the credential resolver asks `keyring.get_password` at dispatch time, hands the
value to the Router's deployment for the duration of the call, and caches it only in
process memory so that a key rotated in Settings takes effect on the next request
without a restart.

A defence-in-depth layer covers the inevitable accidents. A logging filter installed on
the root logger redacts anything matching known key shapes (`sk-` and `AIza` prefixes,
long base64 runs) before a record is formatted, so even a future dependency logging a
request object at debug level cannot leak a credential into the log file. The threat
model is stated honestly: this design protects keys from ending up on disk, in the
repository, in database backups, or in shared logs — it does not protect against
malware already running as the same Windows user, which DPAPI by definition cannot
prevent. That residual risk belongs to the OS account boundary, where it should.

= Cross-Provider Cost Tracking

Cost tracking is attempt-grained, not run-grained, because failover makes the two
different: a single logical run may spend tokens on a deployment that then times out,
fail over, and succeed elsewhere — and the tokens burned on the failed attempt are
still real money on a BYOK key. Every attempt the state machine makes therefore
appends one row to `gateway_attempts`, whatever its outcome:

```sql
CREATE TABLE gateway_attempts (
  attempt_id     INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id         TEXT NOT NULL REFERENCES llm_runs(run_id),
  deployment_id  TEXT NOT NULL,      -- e.g. "anthropic-frontier", "groq-free"
  fallback_index INTEGER NOT NULL DEFAULT 0,
  outcome        TEXT NOT NULL CHECK (outcome IN
                   ('delivered','rate_limited','unavailable','timeout',
                    'auth_failed','invalid_request','budget_blocked')),
  http_status    INTEGER,            -- NULL for timeouts and budget blocks
  latency_ms     INTEGER,
  tokens_in      INTEGER NOT NULL DEFAULT 0,
  tokens_out     INTEGER NOT NULL DEFAULT 0,
  cost_usd       REAL NOT NULL DEFAULT 0.0,
  attempted_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX idx_gateway_attempts_run ON gateway_attempts(run_id);
```

Pricing comes from LiteLLM's maintained model cost map through `completion_cost()`,
with one strict override: every deployment in the free tier is registered with a
custom price of *zero* for both input and output tokens. This is not cosmetic — it is
what makes `SUM(cost_usd)` trustworthy. A month of heavy `test-free` usage sums to
exactly \$0.00, while the same month with a BYOK Claude deployment in the fallback
order prices each attempt from the live map at dispatch time, so the number the UI
shows is the number the provider will invoice. The per-run rollup (total tokens, total
cost, count of fallovers) is written onto the existing `llm_runs` row when the request
reaches a terminal state, keeping the run monitor's queries trivial while the
attempt log retains full forensic detail — which deployment failed, how often, and how
much each detour cost.

The same numbers close the loop with the settings system. Before any network I/O, the
budget gate sums the current month's `cost_usd` and the day's *priced* tokens from
`gateway_attempts` and compares them against `monthly_cost_ceiling` and
`daily_token_budget`, both read from `app_settings` where the Settings tab writes
them (the profile snapshot mirrors them so prompt assembly and routing see the same ceilings).
A request that would breach the ceiling is not sent in degraded form — deployments
that would bill are simply removed from the eligible list, and if nothing remains the
request ends as `budget_blocked` without touching the network. Because
`monthly_cost_ceiling` defaults to \$0, a fresh unfunded install is structurally
incapable of spending money: the gate strips every priced deployment before the first
byte leaves the machine, and the app runs entirely on the free tier until the user
both adds a key and raises the ceiling on the Settings tab.

Both ceilings gate *priced* deployments only. A zero-cost deployment is never removed
by the budget gate, and free-tier usage is not counted toward the daily token cap at
all. The two are one invariant with one purpose: background lanes — question
generation, the embedding drain, reflection — run on the free tier, so they can
never starve the engineer's own foreground run. A token cap exists to bound spend,
and no amount of free usage is spend.

= Gateway Profiles in `providers.toml`

Profiles bind the whole design together: a named fallback order over named
deployments, each deployment a provider, a model, and a client-side `rpm_cap`. The
file is routing metadata only — it can be committed, diffed, and shared, because
secrets live in the keyring and nowhere else.

```toml
# providers.toml — routing metadata only; secrets live in the OS keyring

[profiles.default]                    # free-first: paid frontier is last-resort
fallback_order = ["groq-free", "gemini-free",
                  "openrouter-free", "mistral-free",
                  "anthropic-frontier", "openai-frontier", "google-frontier"]

[profiles.test-free]                  # permanent zero-cost path (the active default)
fallback_order = ["groq-free", "gemini-free", "openrouter-free", "mistral-free"]

[deployments.anthropic-frontier]
provider = "anthropic"
model    = "claude-sonnet-5"
rpm_cap  = 30

[deployments.openai-frontier]
provider = "openai"
model    = "gpt-5"
rpm_cap  = 30

[deployments.google-frontier]
provider = "google"
model    = "gemini-2.5-pro"
rpm_cap  = 30

[deployments.gemini-free]
provider = "google"
model    = "gemini-2.5-flash"
rpm_cap  = 8                          # below the published free-tier limit
cost     = { input = 0.0, output = 0.0 }

[deployments.groq-free]
provider = "groq"
model    = "llama-3.3-70b-versatile"
rpm_cap  = 20
cost     = { input = 0.0, output = 0.0 }

[deployments.openrouter-free]
provider = "openrouter"
base_url = "https://openrouter.ai/api/v1"
model    = "meta-llama/llama-3.3-70b-instruct:free"
rpm_cap  = 15
cost     = { input = 0.0, output = 0.0 }

[deployments.mistral-free]
provider = "mistral"
model    = "mistral-small-latest"
rpm_cap  = 15
cost     = { input = 0.0, output = 0.0 }
```

At startup this file compiles directly into the Router's deployment list; the
`fallback_order` array becomes the fallback group, `rpm_cap` becomes the deployment's
client-side rate limit, and the explicit zero-cost entries become the price-map
overrides described above. Switching the entire application between tiers remains the
one-flag affair it is everywhere else: `--provider-profile test-free` swaps the
profile, and with it the fallback order, the throttles, and the guarantee that the
month's invoice is \$0.00.
