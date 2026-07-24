# Wait-Time Optimizer — UI Design

Declarative QML companion card mapped from `ui_ux_storyboard.typ`. The shell holds no business state: it binds to `bridge` properties/signals and reports raw interactions through slots.

## Controls style

The app ships its own Qt Quick Controls style, **`qml/Remedy`**, selected in
`main.py` before the engine loads:

```python
QQuickStyle.setStyle("Remedy")
QQuickStyle.setFallbackStyle("Basic")
```

It resolves from the QML import path the engine already adds (`qml/`), so no
`QT_QUICK_CONTROLS_STYLE_PATH` is needed. Each file re-implements one control
against `QtQuick.Templates`: `Button`, `ComboBox`, `ItemDelegate`, `ScrollBar`,
`Switch`, `TextField`. Anything not listed falls back to `Basic`.

The stock **FluentWinUI3** style was dropped. It is image-asset driven and
documented by Qt as incomplete, which capped how the app could look; measured on
this machine, loading the shell under it cost a median **587 ms** against
**404 ms** for `Remedy`.

## Component tree

```
ApplicationWindow (overlay)
  flags: FramelessWindowHint | Tool [| WindowStaysOnTopHint while pinned]
  color: transparent        size: follows the current view
  ├── RectangularShadow             (sibling, NOT layer.effect — see Efficiency)
  └── Rectangle #card  (radius 14, opaque #131316, hairline #2A2A31)
        └── ColumnLayout
              ├── parts/CardHeader     (drag → startSystemMove, End, pin,
              │                         settings, hide, close)
              ├── parts/ConsentBanner  (while !bridge.workspaceEgressDecided)
              ├── StackLayout — exactly one view
              │     ├── parts/QuestionView  (parts/OptionRow, parts/KeyCap)
              │     ├── parts/StatusView    (prep / run / done)
              │     └── parts/SettingsView  (workspace analysis, routing
              │                              profile, free + paid keys,
              │                              spend ceilings)
              └── parts/Toast          (brief-updated / key events)
```

| Component | Role |
|-----------|------|
| `QuestionView` | One question + `why_this_matters`; Skip / Confirm → bridge slots |
| `OptionRow` | One answer: keycap, label, selection rail |
| `StatusView` | Observer-only; state from `runStatusChanged`, prose from `prepStatus` |
| `SettingsView` | Consent switch, routing profile, provider keys, spend ceilings |
| `ProviderKeyCard` | One provider token row (free tier first, then paid) |
| `BudgetCard` | Monthly USD ceiling + daily k-token budget; `enabled: acceptableInput` |
| `ConsentBanner` | One-time disclosure; non-modal, never competes with a question |

### There are no tabs

Which view is on screen is **derived**, never assigned:

```qml
view = settingsMode          ? "settings"
     : hasQuestion           ? "question"
     : phase === "PREPARING" ? "prep"
     : phase === "DONE"      ? "done"
     :                         "run"
```

`onQuestionPayload` clears both `settingsMode` and `userHidden`. That is the
point of the ordering: a live question cannot be stranded behind another screen
or on a dismissed card while the orchestrator waits out its 300 s answer timeout.
The previous tabbed shell could, and did, in two separate ways — both are now
regression-tested in `tests/test_overlay_shell.py`.

## What the questions are

Wait sessions ask **multiple-choice questions about the user's own repository** —
how it is run and tested, what owns what, which conventions are deliberate, which
areas are risky, what the domain words mean. There are no sliders and no
provider/budget preference questions: routing is configured in Settings instead.

Questions come from `backend/prep.py`, which starts the moment a session ignites:

1. `backend/repo_sketch.py` walks the workspace locally (~200 ms, no network) and
   produces a capped, deterministic sketch.
2. `question_gen.derive_fallback_questions` turns that sketch into 3–6
   repo-specific questions immediately. This tranche always exists, and it is
   written **before** the egress gate is consulted — so a session that never
   dispatches is still a real session.
3. If the engineer has turned workspace analysis on, and the network policy and
   a free-tier API key permit, `QuestionGenerator` upgrades them with
   model-written questions — one small scoped call per sketch facet — which are
   spliced into the live queue ahead of the derived ones as they land.

`_llm_blocked_reason` evaluates in a fixed order, because the order decides which
single sentence the user is shown: `cancelled` → `no_gateway` →
`empty_workspace` → `lockdown` → **consent** → `no_api_key` → `cached`. LOCKDOWN
outranks consent (telling a locked-down user to flip a switch would be a lie);
consent outranks the key probe (the decision that is actually theirs must not be
masked by a missing credential).

Payload (`orchestrator._load_question_payload`), and the layout limits it implies:

| Field | Limit | Drives |
|-------|-------|--------|
| `prompt` | ≤160 chars | the 19 px display line |
| `options[].label` | ≤60 chars, 2–5 options | full-width `OptionRow`s |
| `why_this_matters` | ≤120 chars | one quiet line under the question |
| `category` | — | the accent eyebrow |
| `multi_select` | — | "Pick as many as apply." |

Max 6 questions per session (`MAX_SESSION_QUESTIONS`).

### What leaves the machine, and when

Nothing, until `app_settings['workspace_analysis_egress']` says `on`. The setting
is three-state — `on` / `off` / absent — because "declined" and "never asked"
need different sentences, and because an absent or unreadable value then fails
closed by construction.

When the upgrade lane does run, `SketchFacet.evidence` is the **only** sketch
field that reaches a prompt (`prompts/qgen_facet.j2` renders nothing else), and
an evidence line may contain only workspace-relative names, counts, words
written in `repo_sketch.py` itself, and Markdown headings. Never a line read
from a config or source file: those are the credential-bearing surface, and the
privacy firewall recognizes credential *shapes*, not ordinary `key = value`
lines. `RepoSketch.config_files` still holds file heads — for the offline
derived rules only.

Answers are a window, not a tombstone. A fact suppresses its question for
`KNOWLEDGE_RECONFIRM_DAYS` (45); after that the question returns and the answer
either re-confirms it (+0.15 confidence) or supersedes it. An explicit
"Not sure / varies" is stored with status `unknown`: it suppresses re-asking for
the same window but never reaches the prompt, because a declined answer is not
a fact.

## Keyboard

`1`–`5` select an option, `Enter` confirms, `S` skips, `Esc` hides to the tray.
Every on-screen `KeyCap` corresponds to a real `Shortcut` — the previous shell
printed `"1. "` prefixes with no shortcut behind them.

## State transitions (`bridge.sessionPhase`)

| Phase | View |
|-------|------|
| `IDLE` | Hidden to tray |
| `PREPARING` | `prep` — `prepStatus` narrates; ready count inside the ring |
| `WAITING` | `run` — indeterminate sweep |
| `ASKING` | `question` (driven by the question payload, not the phase) |
| `CAPTURING` | Accent pulse on the card border |
| `AGGREGATING` / `SNAPSHOT` | `run`; toast (`Codebase brief updated`) |
| `DONE` | `done` — terminal ring colour; hides to tray after 2.5s |

## Bridge contract

### Signals (Python → QML)

| Signal | Effect |
|--------|--------|
| `questionPayload(question)` | `session.currentQuestion`; clears settings/hidden |
| `runStatusChanged(status)` | `statusView.runState` |
| `sessionPhaseChanged(phase)` | bindings re-evaluate |
| `prepStatusChanged(text, ready)` | queued onto the GUI thread → `prepStatus` |
| `profileSnapshotCreated(version)` | toast (`Codebase brief updated`); the int version stays internal |
| `keyInvalid(scope, reason)` | toast; `scope` is a provider, `budget`, or `workspace` |
| `keyStored(provider)` | toast (`<provider>: key saved`) |
| `panelRequested(mode)` / `panelHidden` | tray → window control |

`prepStatus` is a separate channel on purpose: `_run_graph` rewrites phase and run
status from **every** streamed chunk, so prose placed there would be wiped.

### Properties

- `bridge.sessionPhase`
- `bridge.runStatusText`
- `bridge.prepStatus` / `bridge.prepQuestionsReady`
- `bridge.apiKeyStatuses`, `bridge.providerProfiles`, `bridge.activeProviderProfile`
- `bridge.budgetMonthlyUsd` / `bridge.budgetDailyTokensK`
- `bridge.workspaceEgressEnabled` / `bridge.workspaceEgressDecided`
- `bridge.trayAvailable` — drives whether the close button hides or quits

Both privacy- and money-shaped properties render **backend-confirmed** state, never
the control's own guess: the consent `Switch` re-asserts its `Qt.binding` in
`onToggled` before calling the slot, so a failed write can never leave the UI
claiming the extract is shared when it is not.

### Slots (QML → Python)

| Slot | When |
|------|------|
| `uiReady()` | `Component.onCompleted` |
| `mcqSelected(questionId, optionIds)` | Confirm / `Enter` |
| `questionSkipped(questionId)` | Skip / `S` |
| `storeApiKey` / `clearApiKey` / `setProviderProfile` | Settings |
| `setBudgetLimits(monthlyUsd, dailyTokensK)` | Settings — spend ceilings |
| `setWorkspaceEgress(enabled)` | Disclosure banner / Settings switch |
| `refreshBudget()` / `refreshWorkspaceEgress()` | `uiReady`, and on entering Settings |

Every one of these is fast SQLite or keyring work on the GUI thread, matching the
existing `setProviderProfile` pattern — except `storeApiKey`, which makes a real
HTTPS round trip and therefore runs on a daemon worker.

## Visual system

Tokens live in `qml/AppTheme/Theme.qml` (singleton module `AppTheme`, referenced
as `Theme.*`). Two elevations only — the card, and a selected or recessed row.

| Token | Value | Role |
|-------|-------|------|
| `base` | `#131316` | card fill |
| `raised` | `#1C1C21` | selected row, input well |
| `line` | `#2A2A31` | hairline |
| `ink` / `ink2` / `ink3` | `#EDEDF0` / `#9C9CA6` / `#6B6B75` | text ramp |
| `accent` / `inkOnAccent` | `#5AC8E8` / `#06232E` | interactive state only |
| `ok` / `bad` | `#63C68A` / `#E0708A` | terminal run states only |

Type: Segoe UI Variable Display 19 (the question), Text 13 (body), 12/10
(captions, eyebrows), Cascadia Mono for values and identifiers.

Two QML rules this shell learned the hard way, both fail at *load* time:

- `font.pixelSize` is an **int**. A fractional value makes the component
  unavailable, with no error at the use site.
- A property must never be named `on*` (e.g. `onAccent`). QML parses it as a
  signal handler; the whole singleton fails to load.

## Motion rules

1. Every animated property change uses a declared `Behavior` or `Transition`.
2. Duration **150ms**, easing **OutCubic**; the card arrives at **180ms** with a
   `0.965 → 1.0` scale and fade.
3. No imperative UI manipulation — only property bindings, `Connections`, and
   declarative states.

## Efficiency

Measured on this machine, real platform, real event loop:

| State | CPU (one core) |
|-------|----------------|
| IDLE, hidden to tray | **0.0 %** |
| Static question on screen | **2.2 %** |
| PREPARING, sweep animating | 20.4 % |

Two rules keep it there, both learned from measurement rather than assumed:

1. **Gate animations on `visible`, not only on state.** `StackLayout` hides the
   pages it is not showing, but an infinite animation on a hidden page keeps the
   render loop awake at 60 fps. This alone cost 28.5 % CPU while a *static*
   question was displayed.
2. **The card's shadow is a sibling `RectangularShadow`, not `layer.effect`.**
   Layering rasterises the card and re-runs the blur every frame its contents
   change, so any animation inside the card paid for a full-window blur pass.

## Codebase brief

After each wait session concludes, `ReportGenerator` **regenerates** a single
Markdown file, **`CODEBASE.md`** at the repo root, from the project's confirmed
codebase facts (`project_knowledge`, status `active`). It is a *view* of the
database, not a log: the whole file is rewritten each time, grouped by knowledge
tag, so it never grows a per-session diary and never duplicates knowledge.

It deliberately carries **only** codebase knowledge — never routing, budgets,
providers, gateway attempts, digests, the profile JSON, or session identity — so
it is safe to commit as LLM context for this repository, and is **tracked in
git** (unlike the old local `session_reports.md` log it replaces). Declined
(`unknown`), superseded and decayed (`stale`) facts are omitted, matching what
prompt assembly injects. The `profileSnapshotCreated` toast reads
`Codebase brief updated`; the profile snapshot itself remains an internal
routing-versioning mechanism and is no longer surfaced in Markdown.
