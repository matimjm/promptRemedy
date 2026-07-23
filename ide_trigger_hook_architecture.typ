// ide_trigger_hook_architecture.typ — The Wait-Time Optimizer
// Stealth IDE trigger hook: a non-invasive background listener that detects a heavy
// Cursor task and opens a wait session — Cursor → detector → LangGraph → UiBridge → QML.
// Diagrams built with the `facade` package per project convention.

#import "@preview/facade:0.1.0": *

#set document(title: "Wait-Time Optimizer — Stealth IDE Trigger Hook Architecture")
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

// Subsystem palette. Cursor is the untouched external process (graphite); the detector
// is a new subsystem (indigo). Downstream colours are reused from the sibling blueprints:
// LangGraph violet, backend green, UI blue, SQLite orange, bridge neutral.
#let cursor-hd = rgb("#334155")
#let cursor-bg = rgb("#e2e8f0")
#let detect-hd = rgb("#3730a3")
#let detect-bg = rgb("#e0e7ff")

#align(center)[
  #text(size: 20pt, weight: "bold")[Wait-Time Optimizer]
  #v(0.2em)
  #text(size: 13pt)[Stealth IDE Trigger Hook Architecture]
  #v(0.1em)
  #text(size: 9pt, fill: luma(100))[Local · strict · robust — a native desktop system, no web wrappers]
]
#v(1.2em)

= Purpose and Position in the Pipeline

The three existing blueprints each begin their story with a wait already underway. The
backend schema opens on an `llm_runs` row that is simply *there*; the UI storyboard
surfaces the card "the moment a wait is detected"; the prompt-assembly document
starts when the engineer "dispatches a new LLM run." All three quietly assume the same
unstated prerequisite — that something announced the wait. This blueprint supplies it.

The gap matters because the heaviest waits an engineer endures are not the ones started
inside the Optimizer at all. They are started inside *Cursor*: a Plan Mode agent pass
reasoning across the repository, a Composer edit rewriting a dozen files, a background
build or test run kicked off from the integrated terminal. While Cursor grinds, the
engineer's attention is free — which is exactly the dead time the Optimizer exists to
fill — yet nothing inside our process knows the wait has begun. The trigger hook is the
sensor that closes that loop: a lightweight background listener that watches for the
side effects a heavy Cursor task leaves on the machine and, on recognising one, opens a
wait session and flips the orchestrator's `phase` from `IDLE` to `WAITING`. Everything
downstream — the workspace analysis, the questions panel, the run monitor, the profile
snapshot — then
runs precisely as the other documents already describe. The hook adds one thing only:
the *ignition* the pipeline was missing.

"Stealth" here is a promise about how *little* the detector touches, not about
concealment. It never attaches to, injects into, patches, or debugs the Cursor process.
It reads only the public tracks Cursor leaves — directory-change notifications and
process-table metadata — on the engineer's own machine, under the engineer's own
privileges, with no elevation and no network. The IDE never notices it is being watched
because there is genuinely nothing to notice: no code in Cursor's address space, no
hooked API, no injected DLL. Stealth is a synonym for *non-invasive*, and the whole
design is built to keep it that way (§7).

= The Signals a Heavy Cursor Task Leaves

Cursor is an Electron application built on the VS Code core, so it behaves like one: its
state lives in a well-known user-data tree, its subsystems journal to a log directory,
and its builds and terminals spawn ordinary child processes. A heavy task therefore
radiates three classes of externally observable trace, with very different
signal-to-noise characteristics.

#table(
  columns: (auto, 1fr, auto),
  align: (left, left, left),
  table.header([*Signal*], [*What it is*], [*Signal / noise*]),
  [Cursor state & log writes],
    [Directory-change events under `%APPDATA%\Cursor\logs\` (extension-host and main-process
     logs roll as a task runs) and under `…\User\workspaceStorage\` (the per-workspace
     `state.vscdb` is touched as agent / Composer state advances).],
    [*High* — these are low-traffic directories, so a burst there almost always means real
     activity.],
  [Workspace source writes],
    [File create / modify events in the active project tree as the agent edits code or a
     build emits artifacts.],
    [*Low* — autosave, formatters, git, and `node_modules` / build output churn here
     constantly; usable only behind a heavy ignore filter.],
  [Process-tree growth],
    [New child processes parented to Cursor's PID — `node`, `tsc`, a shell, a test runner —
     that hold sustained CPU for the duration of a build or agent tool call.],
    [*Medium–high* — cheap idle processes appear too, so the discriminator is *sustained
     CPU*, not mere existence.],
)

No single signal is trustworthy alone. Log writes are precise but can lag; workspace
writes are immediate but noisy; a hot child process confirms "heavy" but says nothing
about *what* is heavy. The detector therefore treats them as corroborating evidence
rather than independent triggers, and — importantly — reads none of their *contents*.
It observes that `state.vscdb` *changed*, never what changed inside it; it counts a burst
of workspace events, never the bytes written; it measures a child's CPU, never its
command line's secrets. The detector's entire input is timing and paths, which is what
keeps its privacy surface small enough to justify running it at all (§7).

= Choosing the Detection Technology

The requirements sort the field quickly. The listener must be *event-driven*, because a
tool that polls the filesystem or the process table on a timer pays CPU forever to learn
nothing most of the time — unacceptable for a utility whose whole pitch is that it costs
the engineer nothing while they work. It must be *cross-platform-friendly but
Windows-first*, since Windows 11 is the target. It must be *non-invasive* — the "stealth"
rule forbids anything that reaches into Cursor's process. And it must live *inside the
single PySide6 process*, per the project's one-process architecture, not as a separate
service to install and supervise.

#table(
  columns: (auto, auto, 1fr),
  align: (left, left, left),
  table.header([*Candidate*], [*Verdict*], [*Why*]),
  [Polling loop (`os.scandir` / `psutil` on a timer)], [rejected],
    [Burns CPU proportional to poll rate whether or not anything happens, and still misses
     short bursts between ticks. The exact opposite of "ultra-low-overhead."],
  [UI Automation / window-title scraping], [rejected],
    [Fragile and heavy — it drives Cursor's accessibility tree, breaks on every UI
     revision, and edges toward the invasive coupling the design forbids.],
  [API hooking / DLL injection into Cursor], [forbidden],
    [Would read the "true" state directly, but violates the stealth-as-non-invasive
     principle outright: code in Cursor's address space, elevation, and a support burden
     that changes with every Cursor build. Never considered beyond this line.],
  [`watchfiles` (Rust `notify`)], [alternative],
    [Excellent and even leaner than watchdog — coalesces events natively, is what
     `uvicorn --reload` uses. A strong swap-in; we prefer watchdog only for its mature
     pattern-matching handlers.],
  [`psutil` process introspection], [chosen — corroborator],
    [The Python standard for reading the process tree. Used *event-gated* — only sampled
     briefly once a filesystem burst has armed the detector — so it never polls in a hot
     loop.],
  [*`watchdog`* (native `ReadDirectoryChangesW`)], [*chosen — backbone*],
    [The de-facto Python filesystem-events library. On Windows its observer rides the
     native `ReadDirectoryChangesW` completion-port API: fully event-driven, near-zero
     idle CPU, with `PatternMatchingEventHandler` ignore globs to filter noise at the
     source.],
)

The backbone is `watchdog` because it turns the operating system into the busy-waiter:
the OS notifies *us* when a watched directory changes, and the detector thread otherwise
sleeps. `psutil` supplies the one thing filesystem events cannot — a "yes, this is
genuinely heavy" confirmation — but only when already woken, so the two together cost
essentially nothing at rest and answer the real question ("has a substantial Cursor task
begun?") when it matters. `watchfiles` remains a drop-in alternative for an even smaller
footprint should the pattern-matching richness of watchdog prove unnecessary.

= The Detection Mechanism — a Layered Signal Pipeline

The detector is three layers stacked from noisy input to a single clean decision. Each
layer discards ambiguity so the next sees a stronger signal: raw OS events enter at the
bottom, and exactly two verbs leave the top — `waitStarted` and `waitEnded`.

#figure(
  dg-rect(
    header: text(fill: white, weight: "bold")[Trigger Detector — layered signal pipeline (background thread)],
    header-fill: detect-hd,
    fill: rgb("#eef2ff"),
    inset: (x: 12pt, y: 12pt),
    dg-col(
      gap: 0.55em,
      align-items: "center",
      dg-rect(
        header: text(fill: white, weight: "bold", size: 8.5pt)[Layer 1 · signal sources — scoped, ignore-filtered],
        header-fill: detect-hd,
        fill: detect-bg,
        dg-row(
          gap: 0.7em,
          align-items: "start",
          dg-rect([`%APPDATA%\Cursor\logs\` #linebreak() #text(size: 8pt, fill: luma(90))[high signal]], fill: white, stereotype: "watch"),
          dg-rect([`…\workspaceStorage\` #linebreak() #text(size: 8pt, fill: luma(90))[`state.vscdb` touched]], fill: white, stereotype: "watch"),
          dg-rect([active workspace tree #linebreak() #text(size: 8pt, fill: luma(90))[heavy ignore filter]], fill: white, stroke: stroke-dashed),
          dg-rect([Cursor process tree #linebreak() #text(size: 8pt, fill: luma(90))[event-gated sample]], fill: white, stroke: stroke-dashed),
        ),
      ),
      flow-arrow([native `ReadDirectoryChangesW` events · gated `psutil` samples]),
      dg-rect(
        header: text(fill: white, weight: "bold", size: 8.5pt)[Layer 2 · debounce & coalesce],
        header-fill: detect-hd,
        fill: detect-bg,
        dg-row(
          gap: 0.8em,
          dg-rect([burst counter #linebreak() #text(size: 8pt, fill: luma(90))[`arm_burst` within `arm_window_s`]], fill: white),
          dg-rect([single-shot timer #linebreak() #text(size: 8pt, fill: luma(90))[collapse thousands of events → one]], fill: white),
        ),
      ),
      flow-arrow([one armed signal per burst — never one per file]),
      dg-rect(
        header: text(fill: white, weight: "bold", size: 8.5pt)[Layer 3 · classifier state machine],
        header-fill: detect-hd,
        fill: detect-bg,
        dg-rect([`IDLE → ARMED → TRIGGERED → ENDED` #linebreak() #text(size: 8pt, fill: luma(90))[corroborate heavy · debounce quiescence]], fill: white, stereotype: "decide"),
      ),
      flow-arrow([`waitStarted(workspace)` · `waitEnded(workspace)`]),
      dg-rect([queued Qt signal → LangGraph orchestrator], fill: white, status: green),
    ),
  ),
  caption: [The detector as a funnel. Dashed sources are noisy and corroborating; the
    solid sources are high-signal. Only two verbs leave the top of the stack.],
  kind: "diagram",
  supplement: [Figure],
)

Layer 1 is configured, not coded. Which directories to watch and what to ignore are
values, not control flow — the same data-first discipline the catalog tables and the
prompt templates follow — so retargeting the detector at a differently-laid-out project
never touches Python:

```python
from dataclasses import dataclass, field
from pathlib import Path

@dataclass(frozen=True)
class TriggerConfig:
    workspace_roots: tuple[Path, ...]          # user-designated active workspaces only
    cursor_storage: tuple[Path, ...]           # %APPDATA%/Cursor/logs, .../workspaceStorage
    ignore_globs: tuple[str, ...] = (
        "*/.git/*", "*/node_modules/*", "*/dist/*", "*/build/*",
        "*/.venv/*", "*/__pycache__/*", "*.tmp", "*.swp", "*~",
    )
    arm_burst: int = 6            # this many events...
    arm_window_s: float = 1.5     # ...inside this window arm the detector
    heavy_cpu_pct: float = 12.0   # a Cursor child at/above this = genuinely heavy
    quiescent_s: float = 8.0      # silence this long ends the wait
```

Layer 1's handler does one thing and reads nothing. `watchdog`'s
`PatternMatchingEventHandler` applies the ignore globs *at the source*, so filtered
subtrees never even wake the pipeline, and the handler forwards only the event's path
and type — never its contents — to the debouncer:

```python
from watchdog.events import PatternMatchingEventHandler

class _SignalHandler(PatternMatchingEventHandler):
    def __init__(self, sink, ignore):
        super().__init__(ignore_patterns=list(ignore), ignore_directories=False)
        self._sink = sink

    def on_any_event(self, event):
        # metadata only: (path, kind). The file's bytes are never opened.
        self._sink(event.src_path, event.event_type)
```

Layer 3's corroboration is the one place the detector touches the process table, and it
is deliberately cheap: it walks only Cursor's own descendants, samples CPU for a tenth
of a second, and short-circuits on the first hot child. Because it runs only after a
filesystem burst has armed the detector — never on a timer — its cost is paid a handful
of times per genuine wait and never at rest:

```python
import psutil

def cursor_has_hot_child(root_pids, cpu_pct):
    """True if any descendant of a Cursor root holds sustained CPU. Event-gated."""
    for root in root_pids:
        try:
            proc = psutil.Process(root)
        except psutil.NoSuchProcess:
            continue
        for child in proc.children(recursive=True):
            try:
                if child.cpu_percent(interval=0.1) >= cpu_pct:
                    return True
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
    return False
```

The classifier that ties them together is a four-state machine. A filesystem burst arms
it; corroboration (a hot child, or a burst that sustains past the debounce) promotes it
to `TRIGGERED` and emits `waitStarted`; and — symmetrically — a stretch of silence with
no hot child demotes it through `ENDED`, emitting `waitEnded`. That symmetry is what lets
the detector drive both ends of the wait, not just its start.

#figure(
  dg-rect(
    header: text(fill: white, weight: "bold")[Classifier state machine — arming, confirming, and ending a wait],
    header-fill: detect-hd,
    fill: rgb("#eef2ff"),
    inset: (x: 12pt, y: 12pt),
    dg-col(
      gap: 0.5em,
      align-items: "center",
      dg-circle([IDLE], fill: detect-bg),
      flow-arrow([FS burst #sym.gt.eq `arm_burst` within `arm_window_s`]),
      dg-circle([ARMED], fill: rgb("#c7d2fe")),
      flow-arrow([corroborated: hot child #sym.gt.eq `heavy_cpu_pct` — or burst sustains past debounce]),
      dg-rect([TRIGGERED #sym.arrow.r emit `waitStarted` #sym.arrow.r orchestrator flips `phase` to `WAITING`], fill: white, status: green),
      flow-arrow([quiescence: no events for `quiescent_s` *and* no hot child]),
      dg-rect([ENDED #sym.arrow.r emit `waitEnded` #sym.arrow.r `poll_llm_run` leaves the ask–capture loop], fill: white),
      flow-arrow([reset]),
      dg-circle([IDLE], fill: detect-bg),
    ),
  ),
  caption: [The classifier. Arming is cheap and reversible; only corroboration commits a
    `waitStarted`, and only sustained quiescence commits a `waitEnded` — so a stray save
    never trips a session, and a paused build never ends one early.],
  kind: "diagram",
  supplement: [Figure],
)

= The End-to-End Event Chain

With the detector emitting `waitStarted` / `waitEnded`, the rest of the chain is
assembly of parts the other blueprints already define. A detected wait is bound into the
*existing* `wait_session_graph` rather than a parallel mechanism: the orchestrator opens
an `llm_runs` row of a new external kind — `provider = "external:cursor"`, `prompt_hash`
left `NULL` because the prompt is Cursor's, not ours — and a `wait_sessions` row against
it, then flips `phase` to `WAITING`. The elegance is that the graph's `poll_llm_run`
node needs no new branch: for an external run its "run monitor" is simply the detector's
quiescence tracker. The run reads as `running` while the classifier sees activity and
reaches its terminal state the moment `waitEnded` fires, at which point the same
conditional edge that already ends an in-app wait — *run finished or queue empty* — ends
this one. The detector, in other words, is a new *source* wired into an unchanged
machine.

#figure(
  dg-rect(
    header: text(fill: white, weight: "bold")[Detected-wait event chain — external Cursor task to centered card],
    header-fill: luma(40),
    fill: luma(252),
    inset: (x: 12pt, y: 12pt),
    dg-col(
      gap: 0.55em,
      align-items: "center",
      dg-rect(
        header: text(fill: white, weight: "bold", size: 9pt)[Cursor IDE — external process, never touched],
        header-fill: cursor-hd,
        fill: cursor-bg,
        dg-row(
          gap: 0.8em,
          dg-rect([Plan Mode / agent pass], fill: white),
          dg-rect([Composer multi-file edit], fill: white),
          dg-rect([background build / terminal task], fill: white),
        ),
      ),
      flow-arrow([OS-level side effects only: directory-change events · child-process spawns]),
      dg-rect(
        header: text(fill: white, weight: "bold", size: 9pt)[Trigger Detector — background QThread (Python)],
        header-fill: detect-hd,
        fill: detect-bg,
        dg-col(
          gap: 0.5em,
          align-items: "center",
          dg-row(
            gap: 0.7em,
            dg-rect([`watchdog` observer #linebreak() #text(size: 8pt, fill: luma(90))[scoped signal dirs]], fill: white, stereotype: "sensor"),
            dg-rect([`psutil` corroboration #linebreak() #text(size: 8pt, fill: luma(90))[hot child under Cursor]], fill: white, stereotype: "sensor"),
          ),
          flow-arrow([debounced + classified]),
          dg-rect([classifier emits `waitStarted(workspace)`], fill: white, stereotype: "emit"),
        ),
      ),
      flow-arrow([queued Qt signal → orchestrator worker thread]),
      dg-rect(
        header: text(fill: white, weight: "bold", size: 9pt)[LangGraph — `wait_session_graph`],
        header-fill: rgb("#5b21b6"),
        fill: rgb("#ede9fe"),
        dg-row(
          gap: 0.6em,
          align-items: "center",
          dg-rect([open external `llm_runs` + `wait_sessions` #linebreak() #text(size: 8pt, fill: luma(90))[`provider="external:cursor"`]], fill: white, stereotype: "node"),
          text(size: 13pt, fill: luma(90))[#sym.arrow.r],
          dg-rect([`phase`: `IDLE` → `WAITING`], fill: white, status: green),
        ),
      ),
      flow-arrow([`sessionPhaseChanged("WAITING")` · `runStatusChanged("running")`]),
      dg-rect(
        header: text(fill: white, weight: "bold", size: 9pt)[`UiBridge(QObject)` — queued signals to the scene],
        header-fill: rgb("#166534"),
        fill: rgb("#dcfce7"),
        dg-row(
          gap: 0.8em,
          dg-rect([emits `sessionPhaseChanged`], fill: white, stereotype: "signal"),
          dg-rect([emits `runStatusChanged`], fill: white, stereotype: "signal"),
        ),
      ),
      flow-arrow([bound QML `state` change — no imperative UI code]),
      dg-rect(
        header: text(fill: white, weight: "bold", size: 9pt)[Qt Quick overlay — QML, GPU scene graph],
        header-fill: rgb("#1e40af"),
        fill: rgb("#dbeafe"),
        dg-row(
          gap: 0.7em,
          align-items: "center",
          dg-rect([hidden — in tray], fill: white),
          text(size: 13pt, fill: luma(90))[#sym.arrow.r],
          dg-rect([card appears at screen center · run monitor forward], fill: white, status: green),
        ),
      ),
    ),
  ),
  caption: [The full chain. The detector is the only new component; from the LangGraph box
    down, every step is machinery the sibling blueprints already specify. `waitEnded` runs
    the same chain in reverse, hiding the card back to the tray once the wait concludes.],
  kind: "diagram",
  supplement: [Figure],
)

The Qt seam is the same one the UI storyboard establishes for the bridge. The detector is
a `QObject` moved onto its own `QThread`, so its blocking watchdog observer and the brief
`psutil` samples never touch the GUI thread; its `waitStarted` / `waitEnded` signals cross
into the orchestrator through Qt's queued connections, delivery serialized and thread-safe
with no marshalling written by hand:

```python
from PySide6.QtCore import QObject, Signal

class TriggerDetector(QObject):
    waitStarted = Signal(str)   # workspace path that lit up
    waitEnded   = Signal(str)

    def start(self): ...        # build the watchdog Observer, schedule the watches
    def stop(self):  ...        # Observer.stop(); Observer.join() — clean teardown
```

= Service Lifecycle

The detector is not a Windows service and not a second process; it is a background thread
inside the one PySide6 process the whole application already is, which is what keeps the
project's "single local process boundary" literally true. It is constructed at startup
immediately after the `UiBridge`, and its `waitStarted` / `waitEnded` signals are
connected to the orchestrator before the QML engine loads, so the very first Cursor task
after launch is already covered. Starting it builds a single `watchdog` Observer and
schedules one recursive watch per configured directory; from that point the thread spends
its life asleep on the OS completion port, waking only when a watched directory actually
changes. Its watches are not static: when the engineer switches active workspace — or when
the app learns of a new Cursor workspace — the detector unschedules the stale roots and
schedules the new ones in place, without tearing down the observer, so retargeting is a
cheap reconfiguration rather than a restart. Shutdown is deterministic and prompt: on app
exit the detector calls `Observer.stop()` and then `join()`, releasing every native watch
handle before the process ends, so no orphaned directory handle and no dangling thread
outlives the window. Should the observer ever die — a watched drive is unmounted, a native
handle is invalidated — the thread notices the dead observer on its next wake and rebuilds
it from the same immutable `TriggerConfig`, because a detector that silently stops
detecting is worse than one that briefly restarts. Throughout, the thread owns no
application state; like the QML shell, it reports events and holds nothing, so it can be
stopped and restarted at any moment with no consequence beyond a momentary blind spot.

= Overhead Mitigation on Windows

Ultra-low overhead is not an aspiration bolted on at the end; it is the consequence of
several deliberate choices that each remove a class of cost. The foundation is that the
detector never polls: `watchdog`'s Windows observer is backed by `ReadDirectoryChangesW`
riding an I/O completion port, so the operating system does the waiting and the detector
thread consumes no cycles until a change actually arrives — the idle cost of watching is,
to a first approximation, zero. On top of that, scope does the heavy lifting. The
high-signal watches point at Cursor's own log and storage directories, which are
low-traffic by nature, so the events that reach the pipeline are meaningful rather than
incidental; the noisy workspace-tree watch is admitted only behind the ignore globs, and
those globs are applied *inside* watchdog's handler so that churn under `node_modules`,
`.git`, and build output is dropped before it can wake anything downstream. Bursts are the
next hazard — a single build can touch thousands of files in a second, and processing each
event would turn a cheap signal into an expensive one — so Layer 2 collapses any burst into
a single armed signal on a short one-shot timer, meaning the detector's *work* per wait is
constant regardless of how violently the filesystem shakes. The one genuinely expensive
probe, sampling process CPU through `psutil`, is strictly event-gated: it runs only after a
burst has already armed the detector, samples for a tenth of a second, and short-circuits on
the first hot child, so it is paid a handful of times per real wait and never once at rest.
Finally, everything above happens on the detector's own thread and crosses into the GUI only
as a queued signal, so not one millisecond of this work competes with the Qt scene graph
that must stay fluid for the overlay's animations. The net effect is a listener that is, in
the steady state, indistinguishable from a sleeping thread — which is the only kind of
background service that has any business running while an engineer is trying to work.

= Hook Security

The security posture follows directly from the meaning of "stealth" this design adopts:
because the detector is non-invasive, its threat surface is small enough to reason about
completely. It never writes to the filesystem, never opens a network socket, and never
touches a credential — the BYOK keys in the Windows Credential Manager are as invisible to
the detector as they are to the QML shell — so there is no exfiltration channel to worry
about and nothing for a compromise to steal. It never reaches into Cursor: no injected code,
no patched API, no attached debugger, no elevation, which means it cannot destabilise the
very IDE it watches and cannot be repurposed into a tool that manipulates it. Its read
surface is deliberately confined to two things — directory-change *metadata* (a path and an
event kind) and process *metadata* (a PID's descendants and their CPU) — and never file
contents; the detector learns *that* `state.vscdb` changed and *that* a child is busy, never
what a source file says or what an agent is doing, so the privacy cost of running it is
bounded to "a heavy task is underway" and nothing more. What it may watch at all is
allow-listed: the workspace roots are directories the engineer has explicitly designated,
plus Cursor's own well-known storage tree, so the listener can never quietly widen into
general filesystem surveillance — a directory it was not told about is a directory it cannot
see. And the trigger it produces is purely advisory: the worst a false positive can do is
surface a card the engineer did not need, because the signal's only power is to open a
wait session, never to run code, edit a file, or command Cursor. A detector bug fails safe
by construction — the blast radius of the entire subsystem is one spurious, dismissible
card — which is exactly the property that makes it acceptable to have it quietly watching
in the background of every coding session.
