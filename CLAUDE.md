# Project: The "Wait-Time Optimizer" (promptRemedy)

A local, Windows-first, tray-resident desktop companion. While the engineer waits
on a model run, it asks a few multiple-choice questions **about their own
repository** and folds the answers into a durable, git-tracked codebase brief that
future LLM sessions can read. It is not a preference tuner and not a chat client.

Keep this file short enough that an agent actually reads all of it. When something
here and the code disagree, the code wins — fix whichever is wrong.

## Stack & process model

- **PySide6 + Qt Quick (QML)** UI, **Python** backend, **LangGraph** orchestration.
- **One process.** UI and backend share it, connected through `backend/bridge.py`
  (`UiBridge`) via Qt signals (Python→QML) and slots (QML→Python).
- **The UI holds no business state.** It renders whatever the last signal
  described and reports raw interactions back; the backend is the single source of
  truth. This is what keeps the shell trivially restartable.

## UI rules (do not regress these)

- The app ships its **own** Qt Quick Controls style, **`qml/Remedy`** (dark), built
  on `QtQuick.Templates` with **`Basic`** as the fallback. Selected in `main.py`
  via `QQuickStyle.setStyle("Remedy")` before the engine loads.
- **Do not reintroduce FluentWinUI3.** It is image-asset driven, documented by Qt
  as incomplete, and measurably slower to load (median 587 ms vs 404 ms for
  Remedy on the dev machine).
- Design tokens live in `qml/AppTheme/Theme.qml` (singleton `AppTheme`, referenced
  as `Theme.*`). The shell is `qml/Overlay.qml` plus `qml/parts/`.
- **The visible view is _derived_, never assigned:** it is a function of
  `bridge.sessionPhase` + the live question
  (`settingsMode → hasQuestion → PREPARING → DONE → run`). **There are no tabs.**
- **A live question always outranks everything else on screen** — no tab, no modal,
  no dismissed card may strand it while the orchestrator waits out its 300 s answer
  timeout. `onQuestionPayload` clears both `settingsMode` and `userHidden`.
  Regression-tested in `tests/test_overlay_shell.py`.
- The card is a centered, **opaque** frameless window (no Mica/acrylic backdrop);
  depth comes from a sibling shadow, not translucency.

## Questions

- Repo-specific MCQs. `backend/repo_sketch.py` walks the workspace locally
  (~200 ms, no network) into a capped deterministic sketch;
  `question_gen.derive_fallback_questions` turns that into 3–6 questions
  immediately (this tranche is written **before** the egress gate is consulted).
  If workspace analysis is enabled and policy + a free-tier key allow, the
  `QuestionGenerator` upgrade lane splices model-written questions ahead of the
  derived ones.
- Questions have a **kind**: `fact` (verifiable about the repo) vs `policy`
  (a deliberate convention/preference). Answerability validators keep unanswerable
  questions out, and the two kinds carry **different escape hatches** —
  `"Not sure / varies"` (fact) vs `"No preference"` (policy). A declined answer is
  stored `unknown`, suppresses re-asking for the window, but never reaches a prompt.
- Max 6 questions/session (`MAX_SESSION_QUESTIONS`). A fact suppresses its question
  for `KNOWLEDGE_RECONFIRM_DAYS` (45), then it returns to re-confirm or supersede.

## Knowledge / CODEBASE.md contract

- Structured truth lives in the **SQLite `project_knowledge`** table.
- After each wait session, `backend/reporter.py` (`ReportGenerator`) **regenerates**
  the tracked **`CODEBASE.md`** at the repo root — the *whole file* is rewritten
  from `status = 'active'` facts, grouped by knowledge tag. It is a **view** of the
  database, never a log, so it never grows a per-session diary and never duplicates.
- `CODEBASE.md` carries **only codebase facts** — never routing, budgets, providers,
  gateway attempts, digests, the profile JSON, or session identity — so it is safe
  to commit as LLM context. It **is tracked in git** (unlike the old
  `session_reports.md`, which is gone). Treat it as generated: **do not hand-edit.**
- `profile_snapshots` still exists **internally** for routing/versioning; it is not
  surfaced in Markdown. The `profileSnapshotCreated` toast reads
  **"Codebase brief updated"**, never "profile vN".

## Providers

- Hosted APIs only, two tiers: **BYOK** (Anthropic Claude / OpenAI ChatGPT / Google
  Gemini, keys in Windows Credential Manager via `keyring`) and free open endpoints
  as the zero-config default.
- **Always preserve the zero-cost `test-free` provider profile** (`providers.toml`).
- Settings owns keys, routing profile, spend ceilings, and workspace-egress consent.

## Efficiency notes worth keeping

- **Gate infinite animations on `visible`, not only on state.** `StackLayout` hides
  non-current pages but an infinite animation on a hidden page keeps the render loop
  awake at 60 fps (measured +28.5 % CPU behind a *static* question).
- **The card shadow is a sibling `RectangularShadow`, never `layer.effect`.**
  Layering rasterises the card and re-blurs it every frame its contents change.
- `font.pixelSize` is an **int** — a fractional value makes the component
  unavailable with no error at the use site.
- **Never name a QML property `on*`** (e.g. `onAccent`); QML parses it as a signal
  handler and the whole singleton fails to load.

## What NOT to do

- No FluentWinUI3. No JavaScript / web wrappers (this is a strict, local, robust
  native system). No tabs. Do not append a session diary to `CODEBASE.md`. Do not
  break the `test-free` zero-cost path. No local-hardware / VRAM assumptions.

## Docs & architecture

- **Architecture tool: Typst.** Use the `facade` package
  (`#import "@preview/facade:0.1.0": *`) for block diagrams and architecture
  overviews. House-style exemplar: `backend_architecture.typ`. Regenerate the
  sibling `*.pdf` whenever a `*.typ` changes (`typst compile <file>.typ`).

## Pointers

- `DESIGN.md` — the QML shell, bridge contract, visual/motion system.
- `CODEBASE.md` — generated per-repo brief (LLM context for *this* repo).
- `providers.toml` — provider profiles; `--provider-profile test-free`.
- `tests/` — `python -m pytest -q` with `QT_QPA_PLATFORM=offscreen`; CI installs
  EGL/GL/xcb libs on Ubuntu.
- `*.typ` / `*.pdf` — subsystem architecture docs and the UI/UX storyboard.
