// prompt_assembly_architecture.typ — The Wait-Time Optimizer
// Dynamic prompt assembly: profile_snapshots → Jinja2 template set → sealed XML system prompt.
// Diagrams built with the `facade` package per project convention.

#import "@preview/facade:0.1.0": *

#set document(title: "Wait-Time Optimizer — Dynamic Prompt Assembly Architecture")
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
  #text(size: 13pt)[Dynamic Prompt Assembly Architecture]
  #v(0.1em)
  #text(size: 9pt, fill: luma(100))[Local · strict · robust — a native desktop system, no web wrappers]
]
#v(1.2em)

= Purpose and Position in the Pipeline

This is the final blueprint in the set, and it describes the payoff of everything the
other two documents build. The backend schema ends its story at `persist_snapshot`,
where a wait session's answers are folded into a new `profile_snapshots` row; the UI
storyboard renders that moment as a version chip ticking upward in the status bar. What
neither document explains is what a snapshot is *for*. The answer is prompt assembly:
every time the engineer dispatches a new LLM run, the latest profile snapshot is loaded
from SQLite, threaded through a template set, and rendered into the system prompt that
frames the run. The `prompt_hash` column that `llm_runs` has carried since the first
schema draft — and that the Run Monitor displays as truncated metadata — is the SHA-256
digest of exactly this rendered artifact, which is how the loop closes: answers become
a profile, the profile becomes a prompt, and the prompt's fingerprint is stored beside
the run it shaped.

The profile itself makes no assumptions about the engineer's machine. It captures how
the project may *access* models — which hosted providers are allowed, whether the
project runs on free tiers or the engineer's own API keys, what the spend and token
budgets are — never what silicon is under the desk. Assembly follows the same
discipline as the rest of the system. Templates are data files in a local `prompts/`
directory, not string fragments buried in Python, so re-wording an instruction never
requires a code change — the same principle that keeps questions in catalog
tables. Rendering is a pure function: the pair (snapshot version, template-set version)
always produces byte-identical output, and therefore an identical hash. And absence is
expressed by omission — a constraint the engineer has never answered simply does not
appear in the prompt, because an empty tag would assert "no constraint exists," which
is a much stronger claim than "we have not asked yet."

= Choosing the Assembly Technology

The requirements sort the candidate technologies quickly. The engine must run inside
the PySide6 process with no runtime beyond Python — CLAUDE.md's "no JavaScript web
wrappers" rule eliminates the Node-flavoured options (Handlebars, EJS, anything that
would smuggle a JS runtime into a native desktop app) before the technical comparison
even begins. It must support *conditional structure*, not just interpolation, because
whole instruction blocks appear and disappear with the profile. It must offer real
modularity — includes, inheritance, macros — so each instruction block can live in its
own reviewable file. And it must fail loudly: a template that references profile data
the snapshot does not contain should abort the render, never emit a blank.

#table(
  columns: (auto, auto, 1fr),
  align: (left, left, left),
  table.header([*Candidate*], [*Verdict*], [*Why*]),
  [f-strings / `str.format`], [rejected],
    [Interpolation only. Every conditional block would migrate into Python control
     flow, and prompts would stop being data.],
  [`string.Template`], [rejected],
    [Stdlib and safe, but substitution-only — no conditionals, loops, or includes.],
  [Mustache (`chevron`)], [rejected],
    [Logic-less by design. Sections can gate blocks, but there are no macros, no
     template inheritance, no filters, and whitespace control is poor — fatal for a
     format where blank lines are visible to the model.],
  [LangChain `PromptTemplate`], [boundary only],
    [A thin wrapper whose `jinja2` format delegates to Jinja anyway, while hiding the
     `Environment` we need to harden. We keep the raw engine under our control.],
  [*Jinja2*], [*chosen*],
    [The de-facto Python standard (Flask, Ansible, dbt) *and* the LLM ecosystem's
     lingua franca — Hugging Face chat templates are literally Jinja programs, and
     prompt-management systems such as Prompt Poet build directly on it. Inheritance,
     includes, macros, filters, `StrictUndefined`, and precise whitespace control.],
)

The deciding observation is the last row's middle clause: the industry has already
standardised on Jinja for exactly this job. When every Hugging Face tokenizer ships its
chat format as a Jinja template, choosing the same engine means our prompt files use an
idiom every ML engineer already reads fluently. Jinja is pure Python, vendors nothing,
and runs entirely offline — strict, local, robust.

The environment is constructed once at startup, hardened for prompt work rather than
web work:

```python
from pathlib import Path
from jinja2 import Environment, FileSystemLoader, StrictUndefined
from xml.sax.saxutils import escape as _xml_escape

TEMPLATE_SET_VERSION = "2.1.0"   # participates in the rendered text, hence the hash

def build_prompt_env(template_root: Path) -> Environment:
    env = Environment(
        loader=FileSystemLoader(template_root),  # local prompts/ tree, nothing remote
        undefined=StrictUndefined,               # missing profile data = hard error
        trim_blocks=True,                        # {% %} lines leave no blank lines
        lstrip_blocks=True,                      # tag indentation is cosmetic
        autoescape=False,                        # prompts are not HTML
        auto_reload=False,                       # the template set is immutable at runtime
    )
    # Quote-safe: saxutils.escape covers only & < >, and every interpolation
    # site below is inside a double-quoted XML attribute.
    env.filters["xml_escape"] = lambda v: _xml_escape(str(v), {'"': "&quot;"})
    env.globals["template_version"] = TEMPLATE_SET_VERSION
    return env
```

Two of these flags do most of the work. `StrictUndefined` turns every dangling
reference into a render-time exception, so a typo in a template or a malformed snapshot
can never produce a silently truncated prompt. The paired `trim_blocks` and
`lstrip_blocks` make control tags disappear without a trace, so a conditional block
that does not fire leaves no blank line behind — the rendered prompt reads as if the
block never existed, which is precisely the omission semantics the design demands.
(`autoescape` stays off deliberately: XML escaping is applied through an explicit,
visible `xml_escape` filter at each interpolation site rather than as invisible
magic. And because every template is a first-party file shipped with the app, the
`SandboxedEnvironment` that untrusted templates would demand is unnecessary.)

There is exactly one `xml_escape`, and it escapes the double quote as well as
`&`, `<` and `>`. A second, attribute-only filter would be more precise and
strictly worse: it reintroduces the possibility of the wrong filter at one of the
sixteen interpolation sites, which is how a single answered question containing a
quote — `In widgetco, is "Widget Ledger" a component?`, a shape the derived
`d7_domain` rule produces from a document heading — could render malformed XML
and make `ET.fromstring` fail every subsequent assembly for that project,
permanently. One always-safe filter cannot be misapplied.

= The Assembly Pipeline

The pipeline is a straight line with no branches: load, type, render, validate, seal,
dispatch. Each stage owns one responsibility and hands a stricter object to the next.

#figure(
  dg-rect(
    header: text(fill: white, weight: "bold")[Prompt assembly — snapshot to sealed artifact],
    header-fill: luma(40),
    fill: luma(252),
    inset: (x: 12pt, y: 12pt),
    dg-col(
      gap: 0.55em,
      align-items: "center",
      dg-rect(
        header: text(fill: white, weight: "bold", size: 9pt)[SQLite — `optimizer.db`],
        header-fill: rgb("#9a3412"),
        fill: rgb("#ffedd5"),
        dg-row(
          gap: 0.8em,
          dg-rect([`profile_snapshots` #linebreak() #text(size: 8pt, fill: luma(90))[latest `version` per project]], fill: white),
          dg-rect([`project_knowledge` #linebreak() #text(size: 8pt, fill: luma(90))[confirmed codebase facts]], fill: white),
          dg-rect([`mcq_options` #linebreak() #text(size: 8pt, fill: luma(90))[`profile_tag` vocabulary]], fill: white),
        ),
      ),
      flow-arrow([`SELECT … ORDER BY version DESC LIMIT 1`]),
      dg-rect(
        header: text(fill: white, weight: "bold", size: 9pt)[Context builder (Python service)],
        header-fill: rgb("#166534"),
        fill: rgb("#dcfce7"),
        dg-row(
          gap: 0.8em,
          dg-rect([Snapshot loader], fill: white, stereotype: "service"),
          dg-rect([`PromptContext` #linebreak() #text(size: 8pt, fill: luma(90))[frozen · typed · sorted]], fill: white, stereotype: "model"),
        ),
      ),
      flow-arrow([the typed context — the only object templates may read]),
      dg-rect(
        header: text(fill: white, weight: "bold", size: 9pt)[Jinja2 `Environment`],
        header-fill: rgb("#0f766e"),
        fill: rgb("#ccfbf1"),
        dg-col(
          gap: 0.5em,
          align-items: "center",
          dg-row(
            gap: 0.8em,
            dg-rect([`FileSystemLoader("prompts/")`], fill: white),
            dg-rect([`StrictUndefined`], fill: white),
            dg-rect([`xml_escape` filter], fill: white),
          ),
          flow-arrow([render `system_prompt.xml.j2`]),
          dg-rect([conditional `{% include %}` of instruction partials], fill: white),
        ),
      ),
      flow-arrow([rendered text]),
      dg-rect(
        header: text(fill: white, weight: "bold", size: 9pt)[Validation & sealing],
        header-fill: rgb("#9f1239"),
        fill: rgb("#ffe4e6"),
        dg-row(
          gap: 0.8em,
          dg-rect([XML well-formedness check], fill: white, stereotype: "gate"),
          dg-rect([`prompt_hash = sha256(text)`], fill: white, stereotype: "seal"),
        ),
      ),
      flow-arrow([sealed system prompt + fingerprint]),
      dg-rect(
        header: text(fill: white, weight: "bold", size: 9pt)[LLM run dispatch (LangGraph host)],
        header-fill: rgb("#5b21b6"),
        fill: rgb("#ede9fe"),
        dg-row(
          gap: 0.8em,
          dg-rect([new `llm_runs` row #linebreak() #text(size: 8pt, fill: luma(90))[stores `provider`, `model`, `prompt_hash`]], fill: white),
          dg-rect([provider adapter → model call], fill: white),
        ),
      ),
    ),
  ),
  caption: [The assembly pipeline. Each stage hands a stricter object to the next;
    the hash computed at the seal is the same `prompt_hash` the Run Monitor displays.],
  kind: "diagram",
  supplement: [Figure],
)

The context builder deserves the most attention, because it is the pipeline's type
boundary. The snapshot's `profile_json` is parsed, the project's active
`project_knowledge` rows are read, and the result is frozen into a `PromptContext` — the
*only* object the
template layer is ever handed. Templates cannot reach into SQLite, cannot see raw
response rows, and cannot observe anything the context does not deliberately expose.
Every collection inside the context is sorted at construction time, which is half of
the determinism guarantee (the other half is the immutable template set).

```python
@dataclass(frozen=True)
class KnowledgeFact:
    tag: str               # knowledge_tag: architecture, run_test, risk, ...
    question: str          # what the engineer was asked
    answer: str            # the option label they chose
    confidence: float

@dataclass(frozen=True)
class PromptContext:
    project_name: str
    profile_version: int
    generated_at: str                        # ISO-8601 UTC
    tags: dict[str, tuple[str, ...]]         # legacy MCQ category → profile_tags
    knowledge: tuple[KnowledgeFact, ...]     # confirmed codebase facts
```

Note what the context does *not* contain: guesses. A question the engineer never
answered contributes nothing, and a namespaced codebase tag is filtered out of `tags`
so it can only ever reach the model as a `KnowledgeFact`. The context carries confirmed
answers only, so the templates' conditional logic is always reasoning about real
engineer input.

= The Template Tree — Modular Instruction Blocks

The `prompts/` directory is a small tree with a single entry point. The envelope
template owns the document order; every instruction block lives in its own partial,
guarded by an `{% if %}` in the envelope, so reviewing a change to the budget-envelope
wording means reading one short file.

#figure(
  dg-rect(
    header: text(fill: white, weight: "bold")[`prompts/` — the template set (version 1.0.0)],
    header-fill: rgb("#0f766e"),
    fill: rgb("#f0fdfa"),
    inset: (x: 12pt, y: 12pt),
    dg-col(
      gap: 0.55em,
      align-items: "center",
      dg-rect([`system_prompt.xml.j2` #linebreak() #text(size: 8pt, fill: luma(90))[the ordered envelope]], fill: white, stereotype: "entry point"),
      flow-arrow([`{% include %}` — each guarded by an `{% if %}` on the context]),
      dg-row(
        gap: 0.8em,
        align-items: "start",
        dg-rect(
          header: text(size: 8pt, weight: "bold")[always included],
          header-fill: rgb("#99f6e4"),
          fill: white,
          dg-col(
            gap: 0.4em,
            dg-rect(text(size: 8.5pt)[`_identity.j2`], stroke: 0.5pt + luma(150)),
            dg-rect(text(size: 8.5pt)[`_response_contract.j2`], stroke: 0.5pt + luma(150)),
          ),
        ),
        dg-rect(
          header: text(size: 8pt, weight: "bold")[conditionally injected],
          header-fill: rgb("#99f6e4"),
          fill: white,
          dg-col(
            gap: 0.4em,
            dg-rect(text(size: 8.5pt)[`_provider_context.j2`], stroke: stroke-dashed),
            dg-rect(text(size: 8.5pt)[`_codebase_context.j2`], stroke: stroke-dashed),
          ),
        ),
        dg-rect(
          header: text(size: 8pt, weight: "bold")[shared helpers],
          header-fill: rgb("#99f6e4"),
          fill: white,
          dg-col(
            gap: 0.4em,
            dg-rect(text(size: 8.5pt)[`_memory_context.j2` #linebreak() #text(size: 7.5pt, fill: luma(90))[cross-session recall]], stroke: 0.5pt + luma(150)),
          ),
        ),
      ),
    ),
  ),
  caption: [The template set. Dashed partials render only when the profile carries the
    data they describe; the envelope alone decides order.],
  kind: "diagram",
  supplement: [Figure],
)

The envelope reads almost like the finished prompt. Each guarded include names the
context slice it depends on, so the conditional structure of the final document is
visible in a dozen lines:

```jinja
{#- system_prompt.xml.j2 — the ordered envelope -#}
<system_prompt template="{{ template_version }}">
{% include "_identity.j2" %}
<project_profile project="{{ ctx.project_name | xml_escape }}"
                 version="{{ ctx.profile_version }}"
                 generated_at="{{ ctx.generated_at }}">
{% if ctx.providers %}{% include "_provider_context.j2" %}{% endif %}
{% if ctx.knowledge %}{% include "_codebase_context.j2" %}{% endif %}
</project_profile>
{% include "_response_contract.j2" %}
</system_prompt>
```

A representative partial shows the other half of the idiom — a loop over one sorted
context slice, every interpolation escaped, the rigidity of the block declared as an
attribute the downstream model can key on:

```jinja
{#- _codebase_context.j2 — facts the engineer confirmed about their own repo -#}
<codebase_knowledge>
{% for fact in ctx.knowledge %}
  <fact tag="{{ fact.tag | xml_escape }}"
        confidence="{{ '%.2f' | format(fact.confidence) }}"
        question="{{ fact.question | xml_escape }}">{{ fact.answer | xml_escape }}</fact>
{% endfor %}
</codebase_knowledge>
```

Because `trim_blocks` and `lstrip_blocks` are set, the `{% for %}` scaffolding
contributes no whitespace, and the inline `{{- … -}}` markers collapse the wrapped
source onto a single output line: the rendered block is exactly the open tag, one
indented `fact` line per confirmed answer, and the close tag.

= Conditional Injection Logic

The injection rules are a small, total function from profile state to document
structure, and they are worth stating precisely because they encode the design's one
philosophical commitment: *the prompt never speaks for the engineer.* A block is
injected exactly when the snapshot contains at least one real answer in the category it
describes. When the condition fails the block is omitted entirely — no empty element,
no placeholder comment — because to a language model an empty `<codebase_knowledge/>`
reads as an assertion that nothing is known to be true of this repository, while a
missing block correctly reads as silence. Catalog defaults are never rendered as if they were
answers, and a question the engineer explicitly skipped stays skipped: the skip is
recorded in the response log, but it produces nothing here.

#table(
  columns: (auto, auto, auto, auto),
  align: (left, left, left, left),
  table.header([*Block*], [*Source*], [*Injected when*], [*When absent*]),
  [`<identity>`], [static partial], [always], [—],
  [`<provider_context>`], [`providers` (live `providers.toml` profile)],
    [a routing profile is resolvable], [omitted entirely],
  [`<codebase_knowledge>`], [`knowledge` (`project_knowledge`)],
    [≥ 1 confirmed codebase fact], [omitted entirely],
  [`<response_contract>`], [static partial], [always], [—],
)

Routing context is *not* derived from answers. It used to be read back from the four
preference MCQs in the seed catalog; those are retired, so every remaining answer
carries a namespaced `knowledge_tag:answer_tag` and the old `ctx.tags` dict is
permanently empty — the block had silently stopped rendering while
`_response_contract.j2` still instructed the model to honour `access_tier`. It now
comes from the authoritative source: the active `providers.toml` profile, typed as
`ProviderContext` rather than a flat tag bag so that `free_only`, `test-free` and
`groq-free` cannot appear as indistinguishable siblings. The XML stays flat and
repetitive on purpose: repeated homogeneous `<provider>` children are trivially
parseable and leave no ambiguity about how many deployments are in the fallback order.

= The Final Prompt Structure

#figure(
  dg-rect(
    header: text(fill: white, weight: "bold")[Rendered system prompt — fixed top-to-bottom order],
    header-fill: luma(40),
    fill: luma(252),
    inset: (x: 12pt, y: 12pt),
    dg-col(
      gap: 0.5em,
      align-items: "center",
      dg-rect([`<identity>` #linebreak() #text(size: 8pt, fill: luma(90))[stable persona & mission — never varies with the profile]], fill: white),
      dg-rect(
        header: text(fill: white, weight: "bold", size: 8.5pt)[`<project_profile project version generated_at>`],
        header-fill: rgb("#0f766e"),
        fill: rgb("#f0fdfa"),
        dg-col(
          gap: 0.4em,
          align-items: "center",
          dg-rect([`<provider_context>` — access tier & allowed providers as repeated `<tag>` children], fill: white, stroke: stroke-dashed),
          dg-rect([`<codebase_knowledge>` — layout, conventions, risk, how to run], fill: white, stroke: stroke-dashed),
        ),
      ),
      dg-rect([`<response_contract>` #linebreak() #text(size: 8pt, fill: luma(90))[output format & refusal rules — last, for recency]], fill: white),
      text(size: 8pt, style: "italic", fill: luma(90))[dashed = conditionally injected; absent blocks are omitted, never emptied],
    ),
  ),
  caption: [The sealed envelope. Identity anchors first, constraints precede any task,
    and the response contract sits last where recency weighs heaviest.],
  kind: "diagram",
  supplement: [Figure],
)

The ordering is an argument, not an accident. The identity block comes first because a
model's persona instructions anchor best at the top of the context. The profile sits in
the middle so that every constraint is established *before* the user's task arrives in
the conversation — the model reads the rules before the request. The response contract
comes last because instruction-following weighs recent tokens heavily, and the contract
is the block we can least afford to have drift out of attention. Within the profile,
routing tags precede codebase facts: the provider set is physics (a free tier's quota
cannot be negotiated with), while what the engineer knows about their repository is the
substance the model is meant to reason with.

A fully-rendered example, from a project where the engineer has confirmed three facts
about their codebase and the routing tags carry over from an older session:

```xml
<system_prompt template="2.1.0">
  <identity>
    <role>Wait-Time Optimizer assistant for this codebase</role>
    <mission>Apply what the engineer confirmed about their own
      repository: its layout, conventions, ownership, risky areas,
      and how it is run and tested.</mission>
  </identity>
  <project_profile project="promptRemedy" version="7"
                   generated_at="2026-07-17T14:02:11Z">
    <provider_context access_tier="free_only"
                     routing_profile="test-free">
      <provider>groq-free</provider>
    </provider_context>
    <codebase_knowledge>
      <fact tag="architecture" confidence="0.70"
            question="Is backend/ allowed to import from qml/?"
        >No, only qml/ may depend on backend/</fact>
      <fact tag="run_test" confidence="0.55"
            question="Before a change ships, what has to pass in tests?"
        >Full tests/ suite</fact>
      <fact tag="risk" confidence="0.55"
            question="Does a change under backend/gateway.py need extra review?"
        >Always; treat it as sensitive</fact>
    </codebase_knowledge>
  </project_profile>
  <response_contract>
    Treat every codebase_knowledge fact as authoritative for this
    repository, even where it contradicts a general convention.
    Cite only facts present in this system prompt; do not invent
    conventions, owners, or ceilings. If a fact you need is missing,
    say so explicitly rather than guessing.
  </response_contract>
</system_prompt>
```

The example is the design's honesty test. Each fact carries the question that produced
it, so a downstream model can tell a confirmed answer from an inference, and the
`confidence` attribute shows how often it has been reconfirmed. Nothing here could have
been written by someone who had not opened this particular repository — which is the
entire point of replacing the old preference questionnaire.

= The Provider Layer and the Free-Tier Path

Assembly is deliberately provider-agnostic: the sealed artifact contains no provider
credentials, no endpoint URLs, and no wire-format details, so the same bytes — and
therefore the same `prompt_hash` — can be dispatched to any backend. Where a run
actually goes is decided one layer down, by a dispatcher that recognises two tiers of
target:

#table(
  columns: (auto, 1fr, 1fr),
  align: (left, left, left),
  table.header([*Tier*], [*Targets*], [*Keys & role*]),
  [Bring-your-own-key], [Anthropic Claude (Messages API) · OpenAI ChatGPT ·
     Google Gemini],
    [The engineer's own API keys, stored in the Windows Credential Manager via
     `keyring` — never in SQLite, never in a config file. The full-quality path,
     entered only when an engineer deliberately opts in.],
  [Free endpoints], [Google AI Studio free tier · Groq · OpenRouter `:free` models ·
     Mistral La Plateforme free tier],
    [No key, or a zero-cost key. The out-of-box default and the funding-free
     development path.],
)

The free tier is not a degraded afterthought — it is the first-run experience. Nobody
installs a wait-time utility and then hands it a paid API key before it has proven
itself; asking for one at first launch (or silently burning the engineer's metered
tokens on questionnaire plumbing) is the fastest way to lose the user. The app
therefore works with zero configuration: on first run the dispatcher points at a free
endpoint, and bring-your-own-key is presented later as an upgrade, never a
prerequisite. Implementation stays small because the free endpoints all speak the
OpenAI wire format — one OpenAI-compatible client with a configurable `base_url`
covers the whole tier — while LangChain's `init_chat_model` handles the three
frontier providers natively.

Named provider profiles make the tier switch a one-flag affair:

```toml
# providers.toml — named dispatch profiles; secrets live in the OS keyring

[profile.default]        # BYOK — key looked up in Windows Credential Manager
provider = "anthropic"
model    = "claude-sonnet-5"

[profile.test-free]      # zero-cost path — development, CI, and demos
provider = "openrouter"
model    = "meta-llama/llama-3.3-70b-instruct:free"
base_url = "https://openrouter.ai/api/v1"
rpm_cap  = 10            # respect the free tier's rate limit
```

Launching with `--provider-profile test-free` swaps the entire application — the runs
the Run Monitor watches, the end-to-end test suite, every demo — onto free quotas,
which is precisely how an unfunded project stays testable: development never requires
a paid key, and the dispatcher throttles itself to the profile's `rpm_cap` so testing
never trips a free tier's rate limiter. The chosen `provider` and `model` are recorded
on the `llm_runs` row beside `prompt_hash`, so the experiment log always states not
just *what* prompt framed a run but *where* it was sent.

= Validation, Sealing, and Reproducibility

Three gates stand between a render and a dispatch, and each one fails loudly.
`StrictUndefined` is the first: any reference to context data that does not exist
aborts the render with a named error, so a schema drift between aggregator and
templates is caught on the first assembly, not discovered in a degraded prompt weeks
later. The second gate parses the rendered text with `xml.etree.ElementTree` — a pure
well-formedness check, no schema, no external tooling — which catches the class of
bug the `xml_escape` filter exists to prevent, in case a future template forgets to
apply it. The third gate is the golden-file test suite: fixture snapshots at
characteristic profile states (empty, knowledge-only, tags-only, fully answered,
multi-select) each pin an expected byte-exact rendering, so any template edit shows up
in review as a readable diff of the actual prompt text — and the whole suite runs
offline, then end-to-end under the `test-free` profile, costing nothing.

Sealing is deliberately simple: `prompt_hash` is the SHA-256 of the rendered bytes and
nothing else. Because the template-set version and the profile version are both stamped
*inside* the rendered text as attributes, they participate in the hash automatically —
there is no side-channel of "hash inputs" to keep in sync. Two runs with equal hashes
were framed by byte-identical system prompts, full stop — even when one was dispatched
to Claude on a paid key and the other to a free Groq endpoint, which is what makes
free-tier test runs honest rehearsals of paid ones. That single property makes the
`llm_runs` table an honest experiment log: the Run Monitor's truncated hash chip
answers "was this run shaped by the same profile as the last one?", and the dispatcher
can cheaply detect that a re-run with an unchanged profile needs no new prompt at all.
Reproducibility follows from the two immutability commitments made earlier —
`auto_reload=False` freezes the template set for the process lifetime, and the
`PromptContext` sorts every collection at construction — so assembly remains what the
first section promised: a pure function from (snapshot, template set) to bytes.
