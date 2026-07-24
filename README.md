# promptRemedy — Wait-Time Optimizer

**A tray-resident desktop companion that turns model wait-time into durable
codebase knowledge.** While you wait on an LLM run, it pops a small centered card
and asks a few multiple-choice questions **about your own repository** — how it's
run and tested, what owns what, which conventions are deliberate, where the risk
is. Your answers are folded into a single git-tracked file, `CODEBASE.md`, that
future LLM sessions can read as context. It runs locally, native (PySide6 + Qt
Quick), and disappears to the system tray the rest of the time.

## Why

The dead minutes spent waiting on a model are the cheapest time you have to
capture what only you know about a codebase. promptRemedy spends them building
**durable, verifiable repo knowledge** — not preference sliders, not chat history.
The output is a plain Markdown brief you commit alongside the code, so every
assistant that opens the repo starts from the same ground truth.

## How it flows

```
IDLE (hidden in tray)
   └─▶ a model wait is detected  ─▶  PREPARING  (reads the workspace locally, ~200 ms)
                                        └─▶ asks 3–6 repo MCQs (Skip / Confirm)
                                              └─▶ regenerates CODEBASE.md  ─▶  back to IDLE
```

A live question always wins the screen — it can never be stranded behind Settings
or a dismissed card. The whole card is derived from the session phase plus the
current question; there are no tabs.

## Requirements

- **Python 3.11+**
- **Windows recommended** — the system tray and secure key storage (Windows
  Credential Manager via `keyring`) are first-class there. It runs on Linux/macOS
  for development, but the tray/keyring experience is best on Windows.
- **PySide6 ≥ 6.6** (installed for you by the steps below).

## Quick start

```text
python -m venv .venv
# activate it:
#   Windows (PowerShell):  .venv\Scripts\Activate.ps1
#   macOS / Linux:         source .venv/bin/activate
pip install -U pip
pip install -e ".[dev]"
python main.py
```

`python main.py` launches the tray app. Add `--provider-profile <name>` to pick a
routing profile from `providers.toml` (see [Provider profiles](#provider-profiles)).

## First run

- A ring-motif **tray icon** appears. Left-click it, or use its menu
  (**Open / Settings**, **Start session**, **End session**, **Quit**), to summon
  the card.
- Out of the box the app runs the **`test-free`** profile — **zero-cost, no paid
  key required.** Even with *no* key at all, every wait session still produces
  locally-derived questions, so it is useful offline on the first launch.
- **BYOK (optional):** in **Settings** you can paste keys for Anthropic Claude,
  OpenAI, or Google Gemini. Keys go straight into the OS keyring — never into
  SQLite, never into a file. Free-tier tokens (Groq / Gemini / OpenRouter /
  Mistral — no credit card) lead the list and unlock model-written question
  *upgrades*; paid keys are last-resort fallbacks gated by your spend ceiling.
- **Workspace-analysis consent:** the model-upgrade lane describes your repository
  to a third-party endpoint, so it does **not** run until you allow it. A one-time
  banner explains exactly what would leave (folder and file *names*, per-folder
  counts, which config files exist by name, README/CLAUDE.md headings — **never**
  file contents, code, or absolute paths) and lets you **Share extracts** or
  **Keep it local**. Left off, sessions still run using locally-derived questions.

## CODEBASE.md

`CODEBASE.md` at the repo root is **auto-generated** and **tracked in git**. After
each wait session, the reporter rewrites the *whole* file from your project's
confirmed facts — grouped by topic (architecture, conventions, build & test,
ownership, risk, domain, constraints). It is a **view** of the underlying
knowledge store, not a log: it never grows a per-session diary and never
duplicates.

- **Do not hand-edit it** — your edits are overwritten on the next session.
- The source of truth is the SQLite `project_knowledge` table; `CODEBASE.md` is
  the human- and LLM-readable projection of the `active` facts in it.
- It carries **only codebase facts** — no routing, budgets, providers, or session
  identity — which is exactly what makes it safe to commit as LLM context.

## Project layout

```
promptRemedy/
├── main.py              Entrypoint: tray, QML engine, wiring (python main.py)
├── backend/             Python backend (no UI state lives here or there)
│   ├── bridge.py        UiBridge — Qt signals/slots between Python and QML
│   ├── orchestrator.py  LangGraph ask→capture→aggregate flow
│   ├── prep.py          Starts the moment a wait ignites: sketch → questions
│   ├── repo_sketch.py   Local, deterministic workspace walk (no network)
│   ├── question_gen.py  Derived + LLM-upgraded repo MCQs
│   ├── gateway.py       Provider routing, budget gate, failover
│   ├── reporter.py      Regenerates CODEBASE.md from project_knowledge
│   └── …                database, privacy firewall, memory, budget, providers
├── qml/
│   ├── Overlay.qml      The shell (derives the visible view; holds no state)
│   ├── parts/           QuestionView, StatusView, SettingsView, Toast, …
│   ├── Remedy/          The app's own Qt Quick Controls style (Basic fallback)
│   └── AppTheme/        Theme.qml — design tokens (Theme.*)
├── prompts/             Jinja2 prompt templates (system prompt, question gen)
├── tests/               pytest suite (offscreen Qt)
├── providers.toml       Routing profiles / deployments (secrets stay in keyring)
├── CLAUDE.md            Agent brief for this repo
├── DESIGN.md            UI shell, bridge contract, visual/motion system
├── CODEBASE.md          Generated codebase brief (LLM context — do not hand-edit)
└── *.typ / *.pdf        Subsystem architecture docs + UI/UX storyboard (Typst)
```

## Development

Run the test suite headless (Qt needs an offscreen platform plugin):

```text
# macOS / Linux
QT_QPA_PLATFORM=offscreen python -m pytest -q

# Windows (PowerShell)
$env:QT_QPA_PLATFORM = "offscreen"; python -m pytest -q
```

CI runs the same command on `ubuntu-latest` after installing the EGL/GL/xcb
system libraries PySide6 links at import time (see `.github/workflows/ci.yml`).

Further reading:

- **`DESIGN.md`** — the QML shell, the `UiBridge` contract, the visual system,
  and the efficiency rules the UI is held to.
- **`*.typ` architecture docs** — subsystem overviews and the UI/UX storyboard,
  authored in [Typst](https://typst.app) with the `facade` diagram package.
  Regenerate a sibling PDF after editing: `typst compile <file>.typ`.

## Provider profiles

Routing lives in **`providers.toml`** (metadata only — no secrets). Two profiles
ship by default:

- **`test-free`** — the permanent zero-cost route (free deployments only). This is
  the default; never add a priced deployment to it.
- **`default`** — free-first, with paid frontier models as last-resort fallbacks
  that run only when a BYOK key exists and the budget gate has room.

Select one at launch:

```text
python main.py --provider-profile test-free
```

## Non-goals

- **Not a web app / not Electron.** It is a native PySide6 + Qt Quick process; no
  JavaScript or web wrappers.
- **Not a chat client** and **not a full IDE.** It captures repo knowledge during
  waits — nothing more.
- **Not a preference tuner.** No sliders; conventions and routing live in Settings
  and the knowledge store, not in a questionnaire.
