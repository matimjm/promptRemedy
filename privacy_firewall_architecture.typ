// privacy_firewall_architecture.typ — The Wait-Time Optimizer
// Vault-and-Tokenize Privacy Firewall: Presidio-based bi-directional prompt
// scrubbing, AES-GCM vault with OS key custody, and the Strict Incognito /
// Secret Repo network lockdown. Diagrams built with `facade` per convention.

#import "@preview/facade:0.1.0": *

#set document(title: "Wait-Time Optimizer — Vault-and-Tokenize Privacy Firewall")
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
  #text(size: 13pt)[Vault-and-Tokenize Privacy Firewall]
  #v(0.1em)
  #text(size: 9pt, fill: luma(100))[Local · strict · robust — a native desktop system, no web wrappers]
]
#v(1.2em)

= Purpose and Threat Model

Every prompt this application dispatches is, by design, soaked in the user's codebase:
assembled context blocks quote source files, error messages carry absolute paths,
configuration excerpts embed connection strings, and the occasional pasted `.env` line
carries a live API key. The gateway sends all of it to hosted LLM endpoints — machines
the user does not control, operated under retention policies the user did not write.
For a public hobby repository that is a shrug; for an engineer pointing the optimizer
at an employer's proprietary codebase it is a data-exfiltration channel running on a
timer.

The firewall answers this with two tiers of defence, matching the two postures a user
actually has. The default tier is *scrubbed egress*: every outbound prompt passes
through a local detection-and-tokenization pipeline that finds sensitive spans — API
keys, proprietary framework names, filesystem paths, internal endpoints — and replaces
each with a reversible placeholder before a byte leaves the machine. The provider sees
structure, never substance; the real values wait in a local encrypted vault and are
stitched back into the response on arrival. The second tier is *Strict Incognito*,
a per-project "Secret Repo" designation that abandons scrubbing's compromise entirely:
total network lockdown, zero egress, with the UI shifted into an unmistakable visual
state so the user never has to wonder which mode they are in.

The threat model is stated honestly, as elsewhere in this project. Scrubbing protects
against *identifiable assets* reaching provider infrastructure, provider logs, and
provider training pipelines: the key that would be revoked, the codename that would
confirm a project's existence, the path that names an employer. It does not prevent a
model from inferring the general shape of the code around the placeholders — no
token-level filter can. When that residual inference is itself unacceptable, the answer
is not a cleverer filter; it is the lockdown tier, which is why both live in the same
component and the same UI. Everything below runs inside the single local process,
adds no services, and works identically on the zero-cost `test-free` profile.

= Position in the Pipeline

The firewall is one seam class, `PrivacyFirewall`, with two methods and a hard
guarantee. `scrub(artifact, run_id)` accepts the sealed prompt artifact produced by
prompt assembly, runs detection and tokenization, and returns a scrubbed artifact
stamped with a *scrub certificate* — the firewall version, the active recognizer-set
hash, the mapping count, and a SHA-256 over the scrubbed text. `restore(response,
run_id)` performs the inverse on whatever the provider returns. The guarantee is
enforced at the choke point that already exists: `GatewayService`, the only component
allowed to open a network connection, refuses to dispatch any artifact whose scrub
certificate is missing or whose hash does not match the text it is about to send.
An unscrubbed prompt cannot reach the LiteLLM `Router` by construction, not by
convention.

The stamp has a second job: `llm_runs.prompt_hash` is computed over the *scrubbed*
text, so the append-only run log — and anything ever derived from it — contains no
value that was ever secret. The same rule covers the gateway's attempt log and the
root logger's redaction filter downstream: by the time any other subsystem touches the
prompt, the sensitive spans are already gone. Scrubbing runs on the gateway worker
thread, adding low-millisecond latency to a dispatch that is about to wait seconds for
a hosted model; the trade is invisible.

#figure(
  dg-rect(
    header: text(fill: white, weight: "bold")[Bi-directional scrubbing pipeline — single local process boundary
      #h(6pt) #text(size: 8pt, weight: "regular")[(dashed boxes are outside the process)]],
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
          header: text(fill: white, weight: "bold", size: 8.5pt)[outbound — scrub before egress],
          header-fill: rgb("#0e7490"),
          fill: rgb("#cffafe"),
          dg-col(
            gap: 0.5em,
            align-items: "center",
            dg-rect(text(size: 8.5pt)[sealed prompt artifact #linebreak()
              #text(size: 8pt, fill: luma(90))[from prompt assembly]], fill: white),
            flow-arrow([`scrub(artifact, run_id)`]),
            dg-rect(text(size: 8.5pt)[Presidio `AnalyzerEngine` #linebreak()
              #text(size: 8pt, fill: luma(90))[built-in + custom recognizers]], fill: white, stereotype: "service"),
            flow-arrow([spans: entity · offsets · score]),
            dg-rect(text(size: 8.5pt)[`AnonymizerEngine` #linebreak()
              #text(size: 8pt, fill: luma(90))[`VaultTokenize` operator]], fill: white, stereotype: "service"),
            flow-arrow([placeholders in · plaintext to vault]),
            dg-rect(text(size: 8.5pt)[scrubbed artifact + scrub certificate #linebreak()
              #text(size: 8pt, fill: luma(90))[`GatewayService` asserts the stamp, then dispatches]],
              fill: white, stereotype: "guard"),
          ),
        ),
        dg-rect(
          header: text(fill: white, weight: "bold", size: 8.5pt)[inbound — restore on arrival],
          header-fill: rgb("#166534"),
          fill: rgb("#dcfce7"),
          dg-col(
            gap: 0.5em,
            align-items: "center",
            dg-rect(text(size: 8.5pt)[raw LLM response (stream) #linebreak()
              #text(size: 8pt, fill: luma(90))[via `GatewayService`]], fill: white),
            flow-arrow([placeholder scan — hold-back buffer for split tokens]),
            dg-rect(text(size: 8.5pt)[`restore(response, run_id)` #linebreak()
              #text(size: 8pt, fill: luma(90))[vault lookup · AES-GCM decrypt]], fill: white, stereotype: "service"),
            flow-arrow([real values spliced, memory only]),
            dg-rect(text(size: 8.5pt)[restored response #sym.arrow.r `UiBridge` #sym.arrow.r QML #linebreak()
              #text(size: 8pt, fill: luma(90))[persistence keeps only the scrubbed text]], fill: white),
          ),
        ),
      ),
      flow-arrow([both directions meet in the vault — plaintext never travels with the artifact]),
      dg-row(
        gap: 0.8em,
        align-items: "start",
        dg-rect(
          header: text(size: 8pt, weight: "bold")[SQLite `optimizer.db`],
          header-fill: rgb("#fed7aa"),
          fill: white,
          dg-col(
            gap: 0.4em,
            dg-rect(text(size: 8.5pt)[`vault_mappings` — ciphertext only], stroke: 0.5pt + luma(150)),
            dg-rect(text(size: 8.5pt)[`privacy_glossary` — deny-list terms], stroke: 0.5pt + luma(150)),
          ),
        ),
        dg-rect(
          header: text(size: 8pt, weight: "bold")[Windows Credential Locker],
          header-fill: rgb("#fecaca"),
          fill: white,
          stroke: stroke-dashed,
          dg-rect(text(size: 8.5pt)[`vault-master-key` (DPAPI)], stroke: 0.5pt + luma(150)),
        ),
        dg-rect(
          header: text(size: 8pt, weight: "bold")[Hosted provider endpoints],
          header-fill: rgb("#fecaca"),
          fill: white,
          stroke: stroke-dashed,
          dg-rect(text(size: 8.5pt)[see placeholders, never values], stroke: 0.5pt + luma(150)),
        ),
      ),
      dg-row(
        gap: 0.6em,
        dg-rect(text(size: 8.5pt)[wire carries placeholders only], fill: rgb("#fee2e2"), stroke: 0.5pt + luma(150)),
        dg-rect(text(size: 8.5pt)[`prompt_hash` over scrubbed text], fill: rgb("#fee2e2"), stroke: 0.5pt + luma(150)),
        dg-rect(text(size: 8.5pt)[no scrub certificate, no dispatch], fill: rgb("#fee2e2"), stroke: 0.5pt + luma(150)),
      ),
    ),
  ),
  caption: [The bi-directional scrubbing pipeline. The outbound column tokenizes
    sensitive spans before `GatewayService` will dispatch; the inbound column restores
    them from the vault on arrival. Only ciphertext touches SQLite, only placeholders
    touch the wire.],
  kind: "diagram",
  supplement: [Figure],
)

= Detection — the Presidio Analyzer

Detection is Microsoft Presidio's `AnalyzerEngine`, run in-process like every other
service in this application. Presidio earns its place the same way LiteLLM did at the
gateway: it owns the tedious, easy-to-get-wrong machinery — span offsets, overlapping
match resolution, confidence scoring, a pluggable recognizer registry — while our code
supplies only the domain knowledge of *what counts as sensitive in a codebase*.

The zero-config posture drives the NLP engine choice. Presidio's full pipeline wants a
spaCy language model for named-entity recognition and context words; a model download
on first run is exactly the kind of friction this project refuses. The default
configuration therefore mounts a *blank* English spaCy pipeline — tokenization only,
nothing to download — and relies entirely on pattern and deny-list recognizers, which
carry the detection weight for codebase assets anyway (a regex does not need a
transformer to find `AKIA` followed by sixteen capitals). If the user later installs
`en_core_web_sm`, the analyzer detects it and quietly enables `PERSON` recognition and
context-word score boosting; nothing else changes.

Four custom recognizers cover what the built-in set (of which only `EMAIL_ADDRESS` and
`IP_ADDRESS` remain enabled) does not know about:

#table(
  columns: (auto, 1.4fr, auto, auto),
  align: (left, left, left, left),
  table.header([*Entity*], [*Detected by*], [*Score*], [*Action*]),
  [`API_KEY`], [Provider key shapes (`sk-ant-`, `sk-`, `AIza…`, `gh?_`, `AKIA…`,
    `xox?-`), PEM private-key headers, generic `key/secret/token =` assignments],
    [0.60 – 1.0], [always tokenize],
  [`PROPRIETARY_TERM`], [Deny-list from `privacy_glossary` — internal framework names,
    project codenames, employer identifiers; user-maintained in Settings #sym.arrow.r Privacy],
    [1.0], [always tokenize],
  [`FILESYSTEM_PATH`], [Absolute Windows drive paths and UNC shares; *relative paths
    are deliberately left alone* so quoted code keeps its meaning],
    [0.70], [tokenize],
  [`INTERNAL_ENDPOINT`], [Connection strings with embedded credentials, RFC-1918
    addresses, `.internal` / `.corp` hostnames],
    [0.85], [always tokenize],
)

The recognizers are ordinary Presidio `PatternRecognizer` subclasses — data, wrapped
thinly in code:

```python
from presidio_analyzer import Pattern, PatternRecognizer

class ApiKeyRecognizer(PatternRecognizer):
    PATTERNS = [
        Pattern("anthropic",  r"sk-ant-[A-Za-z0-9\-_]{20,}",           0.95),
        Pattern("openai",     r"sk-[A-Za-z0-9]{20,}",                  0.90),
        Pattern("google",     r"AIza[0-9A-Za-z\-_]{35}",               0.95),
        Pattern("github",     r"gh[pousr]_[A-Za-z0-9]{36,}",           0.95),
        Pattern("aws",        r"AKIA[0-9A-Z]{16}",                     0.95),
        Pattern("pem",        r"-----BEGIN [A-Z ]*PRIVATE KEY-----",   1.00),
        Pattern("assignment", r"(?i)(?:api[_-]?key|secret|token|password)"
                              r"\s*[=:]\s*['\"]?[A-Za-z0-9+/\-_.]{16,}", 0.60),
    ]

    def __init__(self) -> None:
        super().__init__(supported_entity="API_KEY", patterns=self.PATTERNS)


def build_registry(glossary: PrivacyGlossary) -> RecognizerRegistry:
    registry = RecognizerRegistry()
    registry.add_recognizer(ApiKeyRecognizer())
    registry.add_recognizer(PatternRecognizer(
        supported_entity="PROPRIETARY_TERM",
        deny_list=glossary.active_terms(),   # rows from privacy_glossary
    ))
    registry.add_recognizer(FilesystemPathRecognizer())
    registry.add_recognizer(InternalEndpointRecognizer())
    return registry
```

The glossary follows the project's catalogs-are-rows rule: which proprietary terms
exist is data in `privacy_glossary`, edited from the Settings panel, soft-deleted with
an `active` flag so a term removed today still explains yesterday's scrubbed prompts.
Matching is case-insensitive and word-boundary anchored, so a codename does not fire
inside an unrelated identifier. Spans returned by the analyzer are resolved
longest-match-wins — a connection string containing a password tokenizes as one
`INTERNAL_ENDPOINT`, not as three overlapping fragments — and anything scoring below
0.5 is dropped, keeping the low-confidence `assignment` pattern from mangling ordinary
code unless context pushes it over the line.

= Reversible Tokenization — the Anonymizer

Presidio's `AnonymizerEngine` applies an operator to each detected span. The stock
operators — redact, mask, hash — are all destructive, which is precisely wrong here:
the engineer asked the model a question about *their* code, and an answer full of
`<REDACTED>` is a broken product. The firewall instead registers one custom operator,
`VaultTokenize`, whose replacement is a reversible placeholder:

```text
[[VLT:<ENTITY_TYPE>:<ID6>]]           # e.g.  [[VLT:API_KEY:J7QF4A]]
                                      #       [[VLT:PROPRIETARY_TERM:M3XK9P]]
```

Three properties of this grammar are load-bearing. First, the entity type stays
visible: the model is told *this span is an API key* even though it cannot see which,
so it can still answer "your key is hard-coded, move it to the environment" — answer
quality survives scrubbing. Second, the delimiters are double square brackets, chosen
because the prompt-assembly format is XML (`provider_context`, `budget_envelope`, and
friends) and angle-bracket placeholders would collide with it; models also reproduce
bracketed tokens verbatim far more reliably than prose-like substitutions. Third, the
six-character identifier is *deterministic within a run*: it is
`HMAC-SHA256(master_key, run_id ‖ plaintext)` truncated and base32-encoded, so the
same secret appearing five times in one prompt becomes the same token five times, and
the model can reason about identity ("both files read the same key") without ever
holding the value. Because the id is keyed, it reveals nothing — without the master
key it is indistinguishable from random, and identical secrets in different runs
produce unrelated tokens.

The alternative Presidio offers out of the box — the `encrypt` operator, which embeds
AES ciphertext directly in the text and reverses it with the `DeanonymizeEngine` — was
considered and rejected. Inline ciphertext leaks the length and position of every
secret to the provider, inflates token spend on every request, and couples key
material to the egress path, since the text itself becomes decryptable. Vault
indirection sends a short opaque handle and keeps the ciphertext at home, which is
better on all three axes.

= The Vault — Local Encryption and Key Custody

The vault is where the project's "no secrets in SQLite" policy meets the firewall's
need to survive a crash. Mappings must outlive process memory — a LangGraph checkpoint
can resume a run after a restart, and the response arriving then still needs
deanonymizing — so they land in `optimizer.db`. The reconciliation is that *only
ciphertext ever lands*: every plaintext value is sealed with AES-256-GCM before the
`INSERT`, under a master key that lives solely in the Windows Credential Locker.

```sql
CREATE TABLE vault_mappings (
  token        TEXT PRIMARY KEY,     -- "[[VLT:API_KEY:J7QF4A]]"
  run_id       TEXT NOT NULL REFERENCES llm_runs(run_id),
  entity_type  TEXT NOT NULL,
  ciphertext   BLOB NOT NULL,        -- AES-256-GCM sealed plaintext
  nonce        BLOB NOT NULL,        -- 96-bit, fresh per row, never reused
  created_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX idx_vault_run ON vault_mappings(run_id);

CREATE TABLE privacy_glossary (
  term_id      INTEGER PRIMARY KEY AUTOINCREMENT,
  term         TEXT NOT NULL UNIQUE,
  entity_type  TEXT NOT NULL DEFAULT 'PROPRIETARY_TERM',
  added_at     TEXT NOT NULL DEFAULT (datetime('now')),
  active       INTEGER NOT NULL DEFAULT 1
);
```

The cryptography is deliberately boring: `AESGCM` from the `cryptography` package, a
fresh 96-bit random nonce per row, and the token concatenated with the `run_id` as
GCM's associated data. The AAD binding matters — it makes each ciphertext valid only
in its own row, so a tampered or transplanted mapping fails authentication instead of
silently decrypting into the wrong response. The master key is a 256-bit random value
generated lazily on the first scrub and stored through the same `keyring` path the
gateway uses for API keys: service `wait-time-optimizer`, username `vault-master-key`,
DPAPI-encrypted under the user's Windows logon. It is resolved into process memory at
scrub and restore time, never written to disk by us, and never derivable from anything
in the database. The residual risk is the same one stated in the gateway document:
malware running as the same Windows user defeats DPAPI by definition, and that
boundary belongs to the OS.

Vault rows are short-lived by policy. When a run reaches a terminal state and its
response has been restored and delivered, the run's mappings are deleted in the same
transaction that closes the run; a startup janitor additionally purges any row older
than twenty-four hours, catching runs that died without a terminal state. The vault is
a working buffer, not an archive — history belongs to the scrubbed text and its
hashes, which contain nothing worth stealing.

#figure(
  dg-rect(
    header: text(fill: white, weight: "bold")[Vault crypto flow — one key, two directions, zero plaintext at rest],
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
          header: text(fill: white, weight: "bold", size: 8.5pt)[tokenizing a span — outbound],
          header-fill: rgb("#0e7490"),
          fill: rgb("#cffafe"),
          dg-col(
            gap: 0.5em,
            align-items: "center",
            dg-rect(text(size: 8.5pt)[detected plaintext span #linebreak()
              #text(size: 8pt, fill: luma(90))[entity type + offsets from the analyzer]], fill: white),
            flow-arrow([`HMAC-SHA256(master_key, run_id ‖ plaintext)`]),
            dg-rect(text(size: 8.5pt)[6-char token id #linebreak()
              #text(size: 8pt, fill: luma(90))[deterministic within the run]], fill: white),
            flow-arrow([AES-256-GCM · fresh nonce · AAD = token ‖ run_id]),
            dg-rect(text(size: 8.5pt)[`INSERT vault_mappings` #linebreak()
              #text(size: 8pt, fill: luma(90))[ciphertext + nonce only]], fill: white),
          ),
        ),
        dg-rect(
          header: text(fill: white, weight: "bold", size: 8.5pt)[restoring a token — inbound],
          header-fill: rgb("#166534"),
          fill: rgb("#dcfce7"),
          dg-col(
            gap: 0.5em,
            align-items: "center",
            dg-rect(text(size: 8.5pt)[placeholder found in response #linebreak()
              #text(size: 8pt, fill: luma(90))[strict `\[\[VLT:…\]\]` regex]], fill: white),
            flow-arrow([`SELECT` by token, scoped to `run_id`]),
            dg-rect(text(size: 8.5pt)[AES-256-GCM decrypt #linebreak()
              #text(size: 8pt, fill: luma(90))[AAD verified — tamper fails closed]], fill: white, stereotype: "guard"),
            flow-arrow([plaintext spliced into the response]),
            dg-rect(text(size: 8.5pt)[restored text, process memory only #linebreak()
              #text(size: 8pt, fill: luma(90))[vault rows purged at run close]], fill: white),
          ),
        ),
      ),
      flow-arrow([one key unlocks both directions — and it never touches the database]),
      dg-rect(
        header: text(size: 8pt, weight: "bold")[Windows Credential Locker — per-user DPAPI encryption, OS-managed],
        header-fill: rgb("#fecaca"),
        fill: white,
        stroke: stroke-dashed,
        dg-rect(text(size: 8.5pt)[`wait-time-optimizer` / `vault-master-key` — 256-bit, generated on first scrub],
          stroke: 0.5pt + luma(150)),
      ),
      dg-row(
        gap: 0.6em,
        dg-rect(text(size: 8.5pt)[ciphertext only in SQLite], fill: rgb("#fee2e2"), stroke: 0.5pt + luma(150)),
        dg-rect(text(size: 8.5pt)[purged at run end + 24 h janitor], fill: rgb("#fee2e2"), stroke: 0.5pt + luma(150)),
        dg-rect(text(size: 8.5pt)[AAD binds each row to its run], fill: rgb("#fee2e2"), stroke: 0.5pt + luma(150)),
      ),
    ),
  ),
  caption: [Vault key custody. Both directions of the firewall resolve the same
    master key from the Credential Locker (dashed — the OS's vault, not ours); the
    database holds only authenticated ciphertext with a bounded lifetime.],
  kind: "diagram",
  supplement: [Figure],
)

= Deanonymization — Stitching the Response

The inbound path is deliberately simpler than the outbound one: no analyzer, no
scoring, no NLP — just a strict regular expression over the response text matching the
exact placeholder grammar, a vault lookup scoped to the run, an authenticated decrypt,
and a splice. Simplicity is the security property here; a restore path that guessed at
near-miss tokens would be a path that could be steered.

Streaming makes the one real complication. Providers deliver responses in chunks, and
a placeholder can straddle a chunk boundary — the stream may end one chunk with
`[[VLT:API_` and begin the next with `KEY:J7QF4A]]`. The restorer therefore emits text
through a *hold-back buffer*: everything up to the last position that could not be the
start of a placeholder prefix flows to the `UiBridge` immediately, while a tail of at
most one maximum-length placeholder is retained until the next chunk resolves it. The
user sees a smooth stream with real values already stitched in; the cost is a few
dozen held-back characters of latency, invisible next to network jitter.

Models occasionally mangle what they are asked to echo — a placeholder comes back with
a digit transposed or an entity type reworded. The policy for an unmatched token is to
*leave it literal and say so*: the text is delivered untouched, and a `restoreWarning`
signal tells the QML layer to badge the message ("1 placeholder could not be
restored"). The firewall never fuzzy-matches a token to a vault row, because splicing
a secret into a position the model invented is strictly worse than showing the user an
opaque handle. Persistence follows the same asymmetry as the outbound path: what the
run history stores is the *scrubbed* response, so the database stays clean of restored
values; the stitched text exists in process memory and on the user's screen, which is
where it was always headed.

= Strict Incognito / Secret Repo

Some repositories should not be described to a hosted model at all — not scrubbed,
not summarized, not hinted at. For those, the firewall's second tier trades utility
for certainty: *Strict Incognito*, entered by a toggle or by opening a project marked
as a *Secret Repo*, is a total network lockdown. The two-state policy is small enough
to hold in one hand:

#table(
  columns: (auto, 1fr, 1fr),
  align: (left, left, left),
  table.header([*`NetworkPolicy`*], [*Meaning*], [*Gateway behaviour*]),
  [`SCRUBBED_EGRESS`], [Default. The firewall scrubs every outbound prompt; egress is
    permitted through `GatewayService` only.],
    [Dispatch proceeds; scrub certificate enforced.],
  [`LOCKDOWN`], [Strict Incognito. Zero egress of any kind — scrubbed or otherwise —
    for any provider, any tier.],
    [Dispatch refused before any network I/O; run parked as *held*; in-flight
    attempts aborted.],
)

Enforcement is backend truth, not UI decoration. A `NetworkPolicyService` object owns
the current policy as the single source of it, and the gateway's failover state
machine gains one guard, `network_policy_gate`, sitting *before* the budget gate —
the very first thing a request meets. Under lockdown the gate ends the request
immediately with the new `policy_blocked` outcome (added to the `gateway_attempts`
CHECK constraint by a `user_version` migration), and the run is parked as *held*
rather than failed. Held runs are never silently auto-sent: when the user later
returns to `SCRUBBED_EGRESS`, the run monitor offers each held run for explicit
release or discard, because a prompt written under the assumption of privacy should
not leave the machine on a policy change the user may have made for a different
project. Flipping the toggle mid-flight aborts active HTTPS attempts at the LiteLLM
client and parks those runs the same way. Everything local keeps working — the
wait-session questionnaire, the profile aggregator, and SQLite never needed the
network in the first place, which is the quiet payoff of the local-first rule.

The toggle's plumbing crosses the `UiBridge` with the same queued signal/slot
discipline as every other UI interaction:

#table(
  columns: (auto, auto, 1fr),
  align: (left, left, left),
  table.header([*Bridge member*], [*Direction*], [*Purpose*]),
  [`setNetworkPolicy(policy)`], [QML #sym.arrow.r backend],
    [Request a policy change from the title-bar toggle or Settings.],
  [`networkPolicyChanged(policy)`], [backend #sym.arrow.r QML],
    [Confirmed state; every visual binding derives from this, never from the
    toggle's own position.],
  [`runHeld(run_id)`], [backend #sym.arrow.r QML],
    [A dispatch was blocked or aborted under lockdown; run monitor shows it as held.],
  [`restoreWarning(run_id, count)`], [backend #sym.arrow.r QML],
    [Unrestorable placeholders in a delivered response; message is badged.],
)

The QML side renders *confirmed* state only: the switch binds its checked position to
`bridge.networkPolicy`, not to its own last click, so a security control never shows
an optimistic lie — if the backend has not confirmed lockdown, the UI does not claim
it. Marking a project as a Secret Repo persists to a `projects.secret_repo` column,
and opening such a project resolves the policy to `LOCKDOWN` during project load,
before the gateway will accept its first dispatch; the protection is in force before
any surface that could request egress exists. Turning the toggle *off* while a
Secret Repo project is open raises a confirmation dialog naming the project — one
deliberate click to protect, two to unprotect.

The visual language makes the mode impossible to miss without redesigning the app.
In the FluentWinUI3 dark theme, engaging lockdown swaps the accent color from the
application default to a dedicated incognito violet across every accent-tinted
control — toggle, progress rings, selection highlights — and pins a persistent
"SECRET REPO — NO EGRESS" badge beside the window title, under which a one-pixel
violet keyline runs the width of the title bar. Surfaces that exist to spend the
network grey out with inline explanations rather than disappearing: the provider
panel shows *providers unreachable by design*, the cost tracker shows *no spend
possible*, and the run monitor's status pill flips from the green "scrubbed egress"
to a violet "lockdown" with held runs listed beneath it. The questionnaire panels
keep their normal styling — they work, and looking normal is the honest signal that
they do. Disengaging reverses every shift in one repaint, driven by the same single
`networkPolicyChanged` binding, so the interface can never be half in and half out of
incognito.

#figure(
  dg-rect(
    header: text(fill: white, weight: "bold")[Strict Incognito — control path and enforcement],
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
          header: text(fill: white, weight: "bold", size: 8.5pt)[control path — backend-confirmed, never optimistic],
          header-fill: rgb("#1e40af"),
          fill: rgb("#dbeafe"),
          dg-col(
            gap: 0.5em,
            align-items: "center",
            dg-rect(text(size: 8.5pt)[title-bar toggle (QML `Switch`) #linebreak()
              #text(size: 8pt, fill: luma(90))[or `projects.secret_repo` on load]], fill: white),
            flow-arrow([`UiBridge` slot `setNetworkPolicy("lockdown")`]),
            dg-rect(text(size: 8.5pt)[`NetworkPolicyService` #linebreak()
              #text(size: 8pt, fill: luma(90))[single source of policy truth]], fill: white, stereotype: "guard"),
            flow-arrow([`networkPolicyChanged` — queued, to every bound surface]),
            dg-rect(text(size: 8.5pt)[QML re-renders from confirmed state #linebreak()
              #text(size: 8pt, fill: luma(90))[toggle position = backend state, always]], fill: white),
          ),
        ),
        dg-rect(
          header: text(fill: white, weight: "bold", size: 8.5pt)[visual state — LOCKDOWN engaged],
          header-fill: rgb("#6d28d9"),
          fill: rgb("#ede9fe"),
          dg-col(
            gap: 0.4em,
            dg-rect(text(size: 8.5pt)[accent swaps to incognito violet], fill: white, stroke: 0.5pt + luma(150)),
            dg-rect(text(size: 8.5pt)["SECRET REPO — NO EGRESS" badge + keyline], fill: white, stroke: 0.5pt + luma(150)),
            dg-rect(text(size: 8.5pt)[provider & cost panels greyed, explained inline], fill: white, stroke: 0.5pt + luma(150)),
            dg-rect(text(size: 8.5pt)[run-monitor pill: green #sym.arrow.r violet, held runs listed], fill: white, stroke: 0.5pt + luma(150)),
            dg-rect(text(size: 8.5pt)[questionnaire unchanged — local work continues], fill: white, stroke: 0.5pt + luma(150)),
          ),
        ),
      ),
      flow-arrow([policy consulted at the first gate of every gateway request]),
      dg-row(
        gap: 0.7em,
        align-items: "start",
        dg-rect(text(size: 8.5pt)[`network_policy_gate` #linebreak()
          #text(size: 8pt, fill: luma(90))[before the budget gate — first check]], fill: white, stereotype: "guard"),
        dg-rect(text(size: 8.5pt)[in-flight attempts aborted #linebreak()
          #text(size: 8pt, fill: luma(90))[LiteLLM client cancelled]], fill: white),
        dg-rect(text(size: 8.5pt)[runs parked as *held* #linebreak()
          #text(size: 8pt, fill: luma(90))[explicit release or discard, never auto-send]], fill: white),
      ),
      flow-arrow([exactly one policy state at any moment]),
      dg-row(
        gap: 1.2em,
        dg-circle(text(size: 8.5pt)[SCRUBBED #linebreak() EGRESS], fill: rgb("#bbf7d0")),
        dg-circle(text(size: 8.5pt)[LOCKDOWN], fill: rgb("#ddd6fe")),
      ),
    ),
  ),
  caption: [The Strict Incognito toggle. The control path runs through the backend's
    `NetworkPolicyService` and back — the UI renders only confirmed state — while the
    `network_policy_gate` enforces the policy ahead of any network I/O. The right
    panel lists the visual shifts that make lockdown unmistakable.],
  kind: "diagram",
  supplement: [Figure],
)

Taken together, the two tiers give the firewall its shape: a default that lets the
optimizer stay useful against hosted models while stripping every identifiable asset
from the wire, and an absolute mode for the repositories where usefulness is not worth
a single outbound byte. Both are enforced at the same choke point the gateway already
guards, both leave nothing sensitive at rest outside the OS's own vault, and both are
visible in the interface at a glance — which, for a privacy control, is half the
feature.

= Workspace Analysis — Consent and Minimisation

The firewall's two tiers answer *how* something leaves. Wait-session question
generation raised a third question the tiers do not answer: *whether* a particular
kind of content leaves at all. To write questions about the engineer's own
repository, the upgrade lane must describe that repository to a third-party free
endpoint. That is a category of egress the app had never performed before, and it
sits under SCRUBBED_EGRESS — the default — where the two-tier model would have
allowed it silently.

Two controls close it, and they are deliberately different in kind.

*Consent is a decision, not a notification.* `app_settings['workspace_analysis_egress']`
gates the model lane, and it is three-state — `on`, `off`, absent — because
"declined" and "never asked" deserve different sentences and only the second
justifies showing a disclosure. Absent means blocked. An unreadable settings table
also means blocked, so the gate fails closed by construction rather than by care.
The default is deny-until-asked: on first run the engineer is shown a card naming
exactly what would leave, and until they choose, questions are written locally
only. This costs one un-upgraded session, not a broken first run, because
`PrepService` persists the deterministic derived tranche *before* the gate is ever
consulted. The alternative — default-on with a disclosure — makes the card describe
something that has already happened, and there is no undo for bytes already at a
third party.

*Minimisation is structural, not a filter.* `SketchFacet.evidence` is the only field
of a `RepoSketch` that any prompt renders, so the invariant has exactly one
enforcement point, in `_build_facets`. An evidence line may contain workspace-relative
names, counts, literal words written in `repo_sketch.py` itself, and Markdown headings
from README/CLAUDE.md — and nothing read from a configuration or source file. This is
not fastidiousness. The recognizers in this document match credential *shapes*: an API
key, a credentialed URL, an absolute path, an email, an IP. They do not match
`POSTGRES_PASSWORD: hunter2` in a `docker-compose.yml` `environment:` block, an
`export AWS_SECRET_ACCESS_KEY=` in a `Makefile`, or an `--index-url` with an embedded
token in `requirements.txt` — all of which the conventions facet used to quote
verbatim. Names alone are enough for the feature to work, because grounding is
checked against `sketch_tokens`, which is built from names.

Where a config file genuinely carries signal, the emitted token comes from our own
closed vocabulary: `RUN_CONFIG_MARKERS` maps a matched line to a fixed label, so the
facet says `pyproject.toml declares pytest testpaths` rather than quoting
`testpaths = ["tests"]`. The scan reads the file; the output provably does not.

Two allowances are documented rather than accidental. `sensitive path:` lines survive
in the risk facet — they are file *names*, and the offline derived rule that produces
risk questions parses them directly; removing them would break the local lane this
work exists to protect. `doc heading:` lines survive for the same reason, and because
a Markdown heading is the file content least likely to be secret. Both are named
explicitly in the consent card, so the engineer approves what actually leaves.
