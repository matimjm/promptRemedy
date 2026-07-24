// ui_ux_storyboard.typ — The Wait-Time Optimizer
// UI/UX component storyboard: PySide6 + Qt Quick (QML) shell rendered with the
// app's own Controls style (qml/Remedy), presented as a tray-resident, opaque
// centered card that surfaces only while a model wait is in flight.
// Diagrams built with the `facade` package per project convention.

#import "@preview/facade:0.1.0": *

#set document(title: "Wait-Time Optimizer — UI/UX Component Storyboard")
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

// Remedy dark palette, so the component-tree figures read like the
// dark UI they describe.
// Mirrors qml/AppTheme/Theme.qml exactly. Change both together.
#let ui-bg = rgb("#131316")       // the card fill
#let ui-panel = rgb("#1C1C21")    // raised: selected row, input well
#let ui-well = rgb("#1C1C21")     // same single raised step -- only two exist
#let ui-border = rgb("#2A2A31")   // hairline separator / control stroke
#let ui-edge = rgb("#2A2A31")     // the card's own hairline edge
#let ui-ink = rgb("#EDEDF0")      // text primary
#let ui-muted = rgb("#9C9CA6")    // text secondary
#let ui-faint = rgb("#6B6B75")    // text tertiary: labels, hints, chrome
#let ui-accent = rgb("#5AC8E8")   // interactive state only
#let ui-on-accent = rgb("#06232E") // text on accent fills
#let ui-success = rgb("#63C68A")  // terminal: succeeded
#let ui-danger = rgb("#E0708A")   // terminal: failed / cancelled

// Dark diagram helpers.
#let ui-node(body, ..args) = dg-rect(
  text(fill: ui-ink, size: 8.5pt, body),
  fill: ui-panel,
  stroke: 0.5pt + ui-border,
  ..args,
)
#let ui-note(body) = text(size: 8pt, style: "italic", fill: ui-muted, body)
// Note variant for accent-filled elements — dark ink, since the accent is light.
// A progress-ring state, drawn as a stroked ring with a glyph inside.
#let ui-ring(glyph, sub, color: ui-accent) = circle(
  radius: 24pt,
  stroke: 4pt + color,
  fill: ui-panel,
  align(center + horizon, stack(
    dir: ttb,
    spacing: 3pt,
    text(fill: ui-ink, weight: "bold", size: 12pt, glyph),
    text(fill: ui-muted, size: 6.5pt, sub),
  )),
)
#let ui-note-accent(body) = text(size: 8pt, style: "italic", fill: rgb("#28506b"), body)
#let ui-chip(body) = dg-rect(
  text(fill: ui-muted, size: 8pt, body),
  fill: ui-well,
  stroke: 0.5pt + ui-border,
  radius: 8pt,
  inset: (x: 7pt, y: 3pt),
)

#align(center)[
  #text(size: 20pt, weight: "bold")[Wait-Time Optimizer]
  #v(0.2em)
  #text(size: 13pt)[UI/UX Component Storyboard]
  #v(0.1em)
  #text(size: 9pt, fill: luma(100))[PySide6 · Qt Quick (QML) · custom `Remedy` Controls style · opaque centered card · tray-resident — local · strict · robust]
]
#v(1.2em)

= Design Language and Aesthetic Rules

The Wait-Time Optimizer is not an application the engineer switches to; it is a
companion that stays out of the way — resident in the system tray — until a
long-running LLM coding prompt starts, then surfaces for the seconds of downtime and
vanishes again. Every visual decision follows from that framing. While idle the window
is not on screen at all; the moment a wait is detected it appears as a compact,
borderless card at *screen center* — no OS title bar, no menu bar, no resize chrome —
rendered by the Qt Quick scene graph, which composites the whole surface on the GPU
through Qt's RHI (Direct3D on Windows), so motion costs nothing perceptible. It asks
for seconds of attention at a time, so it must look calm, legible at a glance, and it
must *never* steal keyboard focus from the tool the engineer is actually working in —
as a `Qt.Tool` window it shows without stealing activation. Focus is acquired only when
the engineer clicks or tabs into the card deliberately; `Esc` (or the close button)
dismisses it back to the tray, and when the run finishes the card hides itself after a
brief pause.

The UI is declarative end to end: the scene is a tree of QML components whose
properties are *bound*, never assigned imperatively. The Python side owns all state;
QML renders whatever the bindings currently evaluate to, exactly as a React tree
re-renders from props — except that Qt's bindings are fine-grained, so a changed
value invalidates only the nodes that read it. The visual foundation is the
app's *own* Controls style, `qml/Remedy`, selected once before the engine loads.
Each of its files re-implements one control against `QtQuick.Templates`, so
nothing on screen is a stock widget wearing a colour override; `Basic` catches
anything the style does not define. The stock FluentWinUI3 style was dropped
deliberately — it is image-asset driven and documented by Qt as incomplete, so
its ceiling was the style's rather than QML's, and it cost a measured median
587 ms to load against 404 ms for `Remedy`:

```python
import sys
from PySide6.QtWidgets import QApplication, QSystemTrayIcon  # QApplication: tray needs it
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtQuickControls2 import QQuickStyle

app = QApplication(sys.argv)
app.setQuitOnLastWindowClosed(False)        # tray-resident: hiding the card must not quit
QQuickStyle.setStyle("Remedy")              # qml/Remedy; Basic as the fallback
QQuickStyle.setFallbackStyle("Basic")       # resolved from the QML import path

engine = QQmlApplicationEngine()
engine.rootContext().setContextProperty("bridge", ui_bridge)  # UiBridge(QObject)
engine.load("qrc:/qml/Overlay.qml")

tray = QSystemTrayIcon(icon, app)           # menu: Open/Settings · Start · End · Quit
tray.show()                                 # the only always-present affordance
sys.exit(app.exec())
```

The window itself is frameless and transparent; the visible chrome — the 12 px
radius, the border — belongs to a root `Rectangle`, not to the OS. Its `visible` is a
binding, not a constant: the card is shown while a session is active (or when summoned
from the tray) and hidden otherwise, and it is positioned at screen center:

```qml
ApplicationWindow {
    id: overlay
    // Hidden while idle; shown centered during a wait or when summoned.
    visible: (sessionActive || panelOpen || doneLinger) && !userHidden
    x: Math.round((Screen.width  - width)  / 2)
    y: Math.round((Screen.height - height) / 2.3)
    color: "transparent"
    flags: Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool

    Rectangle {
        id: surface
        anchors.fill: parent
        radius: 14
        color: "#131316"          // opaque foreground fill — no translucency
        border.color: "#2A2A31"   // hairline edge; depth comes from the shadow
    }
}
```

The surface is deliberately *opaque*. An earlier build tinted it translucent and asked
the Windows compositor for a Mica/acrylic backdrop (`DWMWA_SYSTEMBACKDROP_TYPE =
DWMSBT_TRANSIENTWINDOW` via `ctypes`); centered on a busy desktop that made the card
read as part of the wallpaper rather than a foreground window, so the transient
backdrop was removed. The card now paints a solid fill a step lighter than the desktop
with a crisp border and reads unmistakably as a focused surface on every platform.
Color stays sparing and semantic: layer
fills a step lighter than the base for the title bar, cards and chips; recessed wells
a step darker; text on Remedy's three-step ink ramp (Segoe UI Variable, with
Cascadia Mono reserved for values, units, hashes and identifiers). One accent —
`#5AC8E8`, carrying dark ink on filled controls — is reserved
for *interactive state*: the selected MCQ option and its keycap,
the primary action, the category eyebrow, the indeterminate sweep of the run ring. Green and red appear in
exactly one place, the run monitor's terminal states, so a flash of color in
peripheral vision always means "your prompt finished."

Motion is where QML earns its keep, and restraint is still the rule. Every animated
property change flows through a declared `Behavior` — `NumberAnimation` or
`ColorAnimation`, 150–200 ms, `Easing.OutCubic` — so transitions are fluid by
construction rather than choreographed by hand: panel switches, the collapse and
expansion of the overlay, the accent flash acknowledging a committed answer. Nothing
else moves, and every animation is gated on `visible` as well as on state — an
infinite animation on a `StackLayout` page nobody can see keeps the render loop
awake at 60 fps, which measured 28.5% CPU behind a *static* question before it
was fixed. Depth is a sibling `RectangularShadow` rather than `layer.effect`, so
the card is never re-blurred frame by frame. Interaction is keyboard-first once
the overlay holds focus: `Shortcut` items map digits `1`–`5` to the MCQ options,
`Enter` confirms, `S` skips, `Esc` hides to the tray, and `Tab` walks the focus
chain. Every keycap drawn on screen has a real `Shortcut` behind it. The entire title bar is a `DragHandler` that delegates
to `overlay.startSystemMove()` — native window dragging with no geometry math — and a
checkable pin `ToolButton` controls the always-on-top flag for the rare session where
the overlay should yield.

= Overlay Shell — Visual Component Tree

The scene tree is deliberately shallow: a frameless transparent `ApplicationWindow`,
one rounded surface `Rectangle` that owns the opaque fill and border, and a
`ColumnLayout` dividing the card into its bands — title bar, an optional consent
disclosure, and the content stage.

There is no `TabBar`. The visible view is *derived* from the session phase and the
live question, never assigned:

#block(inset: (left: 6pt))[
  `settingsMode` → `settings` · a live question → `question` ·
  `PREPARING` → `prep` · `DONE` → `done` · otherwise → `run`
]

A question arriving clears both `settingsMode` and `userHidden`, so it always
reaches the screen. That ordering is the whole design: the earlier tabbed shell
could strand a live question behind the Settings tab, or render it into a window
the engineer had dismissed, until the orchestrator's 300 s answer timeout failed
the session. Both paths are now regression-tested in
`tests/test_overlay_shell.py`.

#figure(
  dg-rect(
    header: text(fill: white, weight: "bold", size: 9pt)[
      `ApplicationWindow` — `FramelessWindowHint` · `WindowStaysOnTopHint` · color `"transparent"`],
    header-fill: luma(40),
    fill: luma(252),
    inset: (x: 10pt, y: 10pt),
    dg-rect(
      header: text(fill: ui-ink, weight: "bold", size: 8.5pt)[
        `Rectangle #surface` — 14 px radius · opaque fill `#131316` · crisp border · GPU scene graph],
      header-fill: ui-well,
      fill: ui-bg,
      stroke: 0.8pt + ui-border,
      radius: 8pt,
      inset: (x: 10pt, y: 10pt),
      dg-col(
        gap: 0.55em,
        align-items: "stretch",
        dg-rect(
          header: text(fill: ui-muted, size: 8pt, weight: "bold")[
            top — title bar `RowLayout` · `DragHandler` → `startSystemMove()`],
          header-fill: ui-well,
          fill: ui-panel,
          stroke: 0.5pt + ui-border,
          dg-row(
            gap: 0.5em,
            align-items: "center",
            ui-node([glyph]),
            ui-node([`Label` "Wait-Time Optimizer" #linebreak() #ui-note[body-strong ramp]]),
            text(fill: ui-muted, size: 8pt)[#sym.arrow.l `Item Layout.fillWidth` #sym.arrow.r],
            ui-node([pin #linebreak() #ui-note[ToolButton checkable]]),
            ui-node([hide → tray #linebreak() #ui-note[minimize]]),
            ui-node([close → tray #linebreak() #ui-note[hides, not quit]]),
          ),
        ),
        dg-rect(
          header: text(fill: ui-muted, size: 8pt, weight: "bold")[
            center — `StackLayout` · exactly one view · DERIVED from phase + live question · no `TabBar`],
          header-fill: ui-well,
          fill: ui-panel,
          stroke: 0.5pt + ui-border,
          dg-col(
            gap: 0.55em,
            align-items: "stretch",
            text(fill: ui-muted, size: 7.5pt, style: "italic")[
              `settingsMode` → settings · live question → question · `PREPARING` → prep ·
              `DONE` → done · otherwise → run],
            dg-row(
              gap: 0.6em,
              align-items: "start",
              dg-rect(
                text(fill: ui-on-accent, size: 8.5pt)[QuestionView #linebreak() #ui-note-accent[active — a live question outranks all · § 3.2]],
                fill: ui-accent,
                stroke: 0.5pt + ui-accent,
              ),
              ui-node([StatusView #linebreak() #ui-note[prep / run / done · §§ 3.1, 3.3]]),
              ui-node([SettingsView #linebreak() #ui-note[§ 3.4]]),
            ),
          ),
        ),
        dg-rect(
          header: text(fill: ui-muted, size: 8pt, weight: "bold")[
            bottom — status bar `RowLayout`],
          header-fill: ui-well,
          fill: ui-panel,
          stroke: 0.5pt + ui-border,
          dg-row(
            gap: 0.5em,
            align-items: "center",
            ui-node([phase `Label` "ASKING" #linebreak() #ui-note[text: bridge.sessionPhase]]),
            text(fill: ui-muted, size: 8pt)[#sym.arrow.l spacer #sym.arrow.r],
            ui-chip([session `0197f…`]),
          ),
        ),
      ),
    ),
  ),
  caption: [Overlay shell component tree. The surface `Rectangle` owns all chrome;
    the three bands are permanent, and the content band shows exactly one view
    *derived* from the session phase and the live question — no `TabBar`, no bound index.],
  kind: "diagram",
  supplement: [Figure],
)

= Panel Storyboards

== Workspace Analysis Status

Before any question exists, the session has to read the repository. That work runs on a
daemon thread the instant a wait ignites, and the overlay's job is to be honest about
it rather than to show a spinner with no subject. The `PREPARING` phase resolves to
the prep view, and a dedicated `prepStatus` string — narrating "Reading the workspace…",
"Preparing questions about promptRemedy…", "Analysing promptRemedy… 3 ready" — sits
under the run label:

```qml
Label {
    text: bridge.prepStatus
    visible: text.length > 0
    color: Ui.textMuted
    wrapMode: Text.WordWrap
    horizontalAlignment: Text.AlignHCenter
}
```

`prepStatus` is deliberately its own channel. The session controller streams the graph
with `stream_mode: "values"` and rewrites both `sessionPhase` and `runStatusText` from
*every* chunk, so prose parked on either would be overwritten within milliseconds. The
prep worker emits `prepStatusChanged` and a queued slot performs the property write, so
QML only ever reads state mutated on the GUI thread.

The same string is what the engineer sees first while a question is still forming:
instead of a bare "Waiting for a question…", the card explains that the
workspace is being read, and — when workspace analysis has not been turned on, when
there is no API key, or when the network policy is LOCKDOWN — says exactly that while
still going on to ask locally-derived questions. Degradation is visible, never silent.

That honesty extends to the end of the session. A wait that produces no questions at
all — an unreadable workspace, a directory with nothing analysable in it — used to
run silently to `DONE` with no explanation of why. The graph now carries a reason
string out of `prepare_questions`, and the overlay keeps it on screen after the phase
returns to `IDLE`, so the engineer is told *why* rather than left to infer it from a
card that never appeared.

== Workspace Analysis Consent

The upgrade lane describes the engineer's repository to a third-party endpoint, so
it does not run until they have said it may. Before the first decision, a card sits
above the content stage — above, not inside the `StackLayout`, because the engineer
deserves to know why *this* session's questions are the plain ones regardless of
which view is on screen. It is deliberately not modal: it
must never compete with a live question for the click.

The card names what would leave in plain words — the folder name; file and folder
names, including ones named `auth`, `payment` or `secret`; per-folder counts; which
config files exist, by name only; README/CLAUDE.md headings; and the answers already
given — and then, just as plainly, what would not: no file contents, no code, no
absolute paths. Two buttons, *Share extracts* and *Keep it local*. Either one records
a decision and retires the card; there is no "ask me later", because the undecided
state exists only before the first click.

The same control lives permanently at the top of the SettingsView as a `Switch`, and
it is written with one unusual line:

```qml
onToggled: {
    const want = checked
    checked = Qt.binding(function () { return bridge.workspaceEgressEnabled })
    bridge.setWorkspaceEgress(want)
}
```

Clicking a `Switch` assigns `checked` imperatively and destroys the binding. Re-asserting
it before the call means the control renders backend-*confirmed* state: if the write
fails, the switch snaps back to the truth instead of sitting there claiming the extract
is shared. For a privacy control an optimistic UI is not a convenience, it is a lie.

== Categorical MCQ Panel

Categorical constraints arrive one question at a time, each rendered as a single
card — a `Frame` on Remedy's raised layer fill with an 8 px radius — that fills the content
band. Presenting one card rather than a form keeps each interruption answerable in
under five seconds, which is the entire premise of the app. The card header carries
the question prompt, a small category chip and the question's `why_this_matters`
line, so the engineer can see what an assistant will do differently once they answer;
the body lays the options out in a
`Flow` of checkable `Button`s bound to one `ButtonGroup` whose `exclusive` property
is itself a binding on the catalog's `multi_select` flag — the same delegate serves
both modes, swapping to a `Switch` list when several answers may hold at once. Every
option is prefixed with its digit shortcut. The footer offers exactly two paths — a
flat, low-emphasis *Skip* and an accent-filled *Confirm* (`highlighted: true`) —
because an unanswered question is a perfectly valid outcome that must never feel like
failure. Confirming invokes `mcqSelected`; a built-in `PageIndicator` below the card
tracks position within the session's question queue, and the card itself enters and
leaves through an `x`-translation `Behavior`, so the queue feels like a deck being
dealt rather than a form being paged.

#figure(
  dg-rect(
    header: text(fill: ui-ink, weight: "bold", size: 8.5pt)[
      MCQ panel — one card (`Frame`) per question · question 3 of 8],
    header-fill: ui-well,
    fill: ui-bg,
    stroke: 0.8pt + ui-border,
    radius: 8pt,
    inset: (x: 10pt, y: 10pt),
    dg-col(
      gap: 0.55em,
      align-items: "stretch",
      dg-rect(
        header: text(fill: ui-muted, size: 8pt, weight: "bold")[card header — `RowLayout`],
        header-fill: ui-well,
        fill: ui-panel,
        stroke: 0.5pt + ui-border,
        dg-col(
          gap: 0.35em,
          align-items: "stretch",
          dg-row(
            gap: 0.6em,
            align-items: "center",
            text(fill: ui-ink, size: 9pt, weight: "bold")[Is `backend/` allowed to import from `qml/`?],
            ui-chip([architecture]),
          ),
          text(fill: ui-muted, size: 7.5pt, style: "italic")[
            Decides where new code belongs instead of guessing the layering.],
        ),
      ),
      dg-rect(
        header: text(fill: ui-muted, size: 8pt, weight: "bold")[
          card body — `Flow` of checkable `Button`s · `ButtonGroup.exclusive: !multiSelect`],
        header-fill: ui-well,
        fill: ui-panel,
        stroke: 0.5pt + ui-border,
        dg-row(
          gap: 0.45em,
          ui-node([1 · yes, backend/ may]),
          dg-rect(
            text(fill: ui-on-accent, size: 8.5pt)[2 · no, only qml/ may #linebreak() #ui-note-accent[checked]],
            fill: ui-accent,
            stroke: 0.5pt + ui-accent,
          ),
          ui-node([3 · independent]),
          ui-node([4 · not sure]),
        ),
      ),
      dg-rect(
        header: text(fill: ui-muted, size: 8pt, weight: "bold")[card footer — `RowLayout`],
        header-fill: ui-well,
        fill: ui-panel,
        stroke: 0.5pt + ui-border,
        dg-row(
          gap: 0.5em,
          align-items: "center",
          ui-node([Skip #linebreak() #ui-note[Button flat · key S]]),
          text(fill: ui-muted, size: 8pt)[#sym.arrow.l spacer #sym.arrow.r],
          dg-rect(
            text(fill: ui-on-accent, size: 8.5pt)[Confirm #linebreak() #ui-note-accent[highlighted · Enter]],
            fill: ui-accent,
            stroke: 0.5pt + ui-accent,
          ),
        ),
      ),
      align(center, dg-row(
        gap: 5pt,
        align-items: "center",
        circle(radius: 2.5pt, fill: ui-muted),
        circle(radius: 2.5pt, fill: ui-muted),
        circle(radius: 2.5pt, fill: ui-accent),
        circle(radius: 2.5pt, fill: ui-border),
        circle(radius: 2.5pt, fill: ui-border),
        circle(radius: 2.5pt, fill: ui-border),
        circle(radius: 2.5pt, fill: ui-border),
        circle(radius: 2.5pt, fill: ui-border),
        text(fill: ui-muted, size: 7.5pt)[#h(4pt) `PageIndicator` — count 8, currentIndex 2],
      )),
    ),
  ),
  caption: [MCQ card storyboard. Digit keys check, `Enter` confirms, `S` skips;
    `multi_select` questions rebind the group and render as a `Switch` list.],
  kind: "diagram",
  supplement: [Figure],
)

== LLM Run Monitor

The run monitor answers the only question the engineer truly cares about — *is my
prompt done?* — and it answers it from across the room. Its centerpiece is a progress
ring driven by QML's state machine: the component declares three `State`s keyed
directly to the bridge's run status, and `Transition`s animate the ring between them.
While the status is `running` the ring is a hand-drawn `Shape` — a 90° accent-stroked
arc (`PathAngleArc`) over a full track ring, spun by an infinite `RotationAnimation`
into an indeterminate sweep (Remedy ships no `BusyIndicator`, and gating the animation
on `visible` keeps a settled card at zero wakeups). The terminal states swap in
a full `Shape` ring — an arc `ShapePath` stroked green for `succeeded`, red for
`failed` or `cancelled` — with the swap itself eased by an opacity `Transition`, so
the moment of completion reads as one smooth snap rather than a widget change.
Because progress of an LLM run is not meaningfully quantifiable, the ring never
pretends to show a percentage mid-run; honesty beats decoration. Below the ring, a
status `Label` binds to the human-readable state, a `Timer` ticks a Cascadia Mono
clock once per second, and two chips identify the project and the short `prompt_hash`
so parallel runs are never confused. The monitor is strictly an observer — every
property on it is a binding on bridge signals, and it invokes nothing.

#figure(
  dg-rect(
    header: text(fill: ui-ink, weight: "bold", size: 8.5pt)[
      Run monitor — centered `ColumnLayout` · `states` + `transitions` on run status],
    header-fill: ui-well,
    fill: ui-bg,
    stroke: 0.8pt + ui-border,
    radius: 8pt,
    inset: (x: 10pt, y: 10pt),
    dg-col(
      gap: 0.7em,
      align-items: "center",
      dg-row(
        gap: 2.2em,
        align-items: "start",
        dg-col(
          gap: 0.4em,
          align-items: "center",
          ui-ring(sym.arrow.ccw, [running], color: ui-accent),
          ui-note[`running` — `Shape` sweep, indeterminate],
        ),
        dg-col(
          gap: 0.4em,
          align-items: "center",
          ui-ring(sym.checkmark, [done], color: ui-success),
          ui-note[`succeeded` — `Shape` ring · `#63C68A`],
        ),
        dg-col(
          gap: 0.4em,
          align-items: "center",
          ui-ring(sym.times, [failed], color: ui-danger),
          ui-note[`failed` / `cancelled` — `Shape` ring · `#E0708A`],
        ),
      ),
      ui-node([status `Label` — "Refactoring the auth module…" #h(4pt) #ui-note[text: bridge.runStatusText]]),
      ui-node([elapsed `Label` — `00:04:12` #h(4pt) #ui-note[`Timer` 1 Hz · Cascadia Mono]]),
      dg-row(
        gap: 0.5em,
        ui-chip([project · checkout-service]),
        ui-chip([prompt `a3f9c2`]),
      ),
    ),
  ),
  caption: [Run monitor storyboard. One ring, three declared states; green or red in
    peripheral vision always means the wait is over.],
  kind: "diagram",
  supplement: [Figure],
)

== Settings Panel — Provider Tokens

The Settings panel is where the app's zero-cost promise is made concrete, and its
premise is inverted from the usual bring-your-own-key dialog: the *free* providers come
first. A "Free API tokens — recommended" section lists Groq, Google Gemini, OpenRouter
and Mistral — each reachable with a no-cost signup token, no credit card — above a
smaller "Paid — optional" section for Anthropic and OpenAI. Every row is a `Repeater`
delegate over the bridge's `apiKeyStatuses` model, split by the row's `tier` field: a
`FREE` badge, a `configured` status, a password `TextField`, `Save` / `Clear` buttons
and a "Get token ↗" link — a rich-text `Label` that opens the signup page through
`Qt.openUrlExternally` — make each provider self-explanatory. A key is validated with
one authenticated request, then handed to the Windows Credential Manager through
`keyring`; it is never written to SQLite or a config file and never echoed back. Above
the tiers a `ComboBox` bound to `providerProfiles` switches the whole routing profile
in one gesture, with `test-free` — the guaranteed zero-cost path — as the default. This
panel is the one surface summoned deliberately from the tray rather than by a wait, so
`sessionActive` need not hold for the card to show.

#figure(
  dg-rect(
    header: text(fill: ui-ink, weight: "bold", size: 8.5pt)[
      Settings panel — `ScrollView` → `ColumnLayout` · free-first tokens · routing `ComboBox`],
    header-fill: ui-well,
    fill: ui-bg,
    stroke: 0.8pt + ui-edge,
    radius: 8pt,
    inset: (x: 10pt, y: 10pt),
    dg-col(
      gap: 0.55em,
      align-items: "stretch",
      dg-rect(
        fill: ui-panel,
        stroke: 0.5pt + ui-border,
        dg-row(
          gap: 0.6em,
          align-items: "center",
          text(fill: ui-muted, size: 8pt)[Provider routing],
          dg-rect(
            text(fill: ui-ink, size: 8.5pt)[`test-free` #sym.triangle.b.small #h(3pt) #ui-note[zero-cost default]],
            fill: ui-well,
            stroke: 0.5pt + ui-border,
          ),
        ),
      ),
      dg-rect(
        header: text(fill: ui-success, size: 8pt, weight: "bold")[Free API tokens — recommended (no cost)],
        header-fill: ui-well,
        fill: ui-panel,
        stroke: 0.5pt + ui-border,
        dg-col(
          gap: 0.4em,
          align-items: "stretch",
          dg-rect(
            fill: ui-panel,
            stroke: 0.5pt + ui-border,
            dg-row(
              gap: 0.55em,
              align-items: "center",
              text(fill: ui-ink, size: 8.5pt)[Groq],
              dg-rect(text(fill: ui-on-accent, size: 7pt, weight: "bold")[FREE],
                fill: ui-success, stroke: 0.5pt + ui-success, inset: (x: 4pt, y: 1pt)),
              ui-chip([`••••••` paste key]),
              dg-rect(text(fill: ui-on-accent, size: 8pt)[Save], fill: ui-accent, stroke: 0.5pt + ui-accent),
              text(fill: ui-accent, size: 8pt)[Get token ↗],
            ),
          ),
          dg-rect(
            fill: ui-panel,
            stroke: 0.5pt + ui-border,
            dg-row(
              gap: 0.55em,
              align-items: "center",
              text(fill: ui-ink, size: 8.5pt)[Google Gemini],
              dg-rect(text(fill: ui-on-accent, size: 7pt, weight: "bold")[FREE],
                fill: ui-success, stroke: 0.5pt + ui-success, inset: (x: 4pt, y: 1pt)),
              text(fill: ui-success, size: 8pt)[Configured],
              dg-rect(text(fill: ui-muted, size: 8pt)[Clear], fill: ui-well, stroke: 0.5pt + ui-border),
            ),
          ),
          align(center, text(fill: ui-muted, size: 8pt)[#sym.dots.v #h(3pt)
            #ui-note[OpenRouter · Mistral — one delegate per free `apiKeyStatuses` row]]),
        ),
      ),
      dg-rect(
        header: text(fill: ui-muted, size: 8pt, weight: "bold")[Paid providers — optional],
        header-fill: ui-well,
        fill: ui-panel,
        stroke: 0.5pt + ui-border,
        dg-row(
          gap: 0.6em,
          align-items: "center",
          text(fill: ui-ink, size: 8.5pt)[Anthropic],
          ui-chip([PAID]),
          ui-chip([`••••••` paste key]),
          text(fill: ui-muted, size: 8pt)[#sym.dots.h #h(3pt) OpenAI],
        ),
      ),
    ),
  ),
  caption: [Settings panel storyboard. Free providers lead; each row carries a `FREE`
    badge, a password field and a "Get token" link. Keys live in the Windows
    Credential Manager, never in SQLite.],
  kind: "diagram",
  supplement: [Figure],
)


== Settings Panel — Spend Ceilings

Below the token rows sits the one control that decides whether a paid key can ever be
used. The gateway's budget gate reads a monthly USD ceiling and a daily k-token budget
before every dispatch and removes any deployment that would bill when the ceiling
leaves no headroom. Those two numbers used to be written by the continuous-slider
panel; when the sliders were retired the readers stayed and the writer vanished, so
the ceiling sat at \$0 forever and a BYOK key was structurally unreachable with no UI
to fix it. They now live in `app_settings` and are edited here.

The card carries a live badge — `ZERO SPEND` while the ceiling is \$0, `BILLING
ENABLED` above it — because the difference matters more than the number. Both fields
bind `enabled: acceptableInput`: `Number('') === 0` in JavaScript, so a Save with an
empty field would silently reset the ceiling to zero, which is the failure mode most
likely to look like a bug in the gateway rather than a slip in the UI.

Raising the ceiling also changes what the app claims about itself. The zero-spend
commitment injected into every system prompt follows the active routing profile, so an
engineer who authorises \$10/month no longer has prompts asserting they run
exclusively on free-tier quotas.

= The UI Bridge — Signals and Slots

Moving the shell into PySide6 collapses the old two-process design into one: the
Qt Quick scene and the LangGraph orchestrator now share a single Python process,
which makes the backend document's "single local process boundary" literally true.
What used to be a localhost socket is now `UiBridge(QObject)`, exposed to QML once
via `setContextProperty`. The event vocabulary survives unchanged — it simply changes
clothes: backend events become Qt *signals* the QML tree handles declaratively, and
raw interactions become *slot* invocations on the bridge. The orchestrator runs its
asyncio loop on a worker thread, so every signal crosses into the GUI thread through
Qt's queued connections — delivery is serialized and thread-safe with no marshalling
code written by hand. The shell still holds no business state: it renders whatever
the last signal described and reports raw interactions back, which is what keeps the
UI trivially restartable and the backend the single source of truth.

```qml
Connections {
    target: bridge
    function onQuestionPayload(q)      { session.currentQuestion = q }
    function onRunStatusChanged(s)     { runMonitor.state = s }
    function onSessionPhaseChanged(p)  { overlay.phase = p }
    function onPanelRequested(mode)    { overlay.panelOpen = true }   // tray → show
}
```

#figure(
  dg-rect(
    header: text(fill: white, weight: "bold", size: 9pt)[
      `UiBridge(QObject)` — queued signal/slot connections across the GUI #sym.arrow.l.r worker thread boundary],
    header-fill: luma(40),
    fill: luma(252),
    inset: (x: 10pt, y: 10pt),
    dg-row(
      gap: 0.7em,
      align-items: "center",
      dg-rect(
        header: text(fill: white, weight: "bold", size: 9pt)[Qt Quick scene — QML, GPU-rendered],
        header-fill: rgb("#1e40af"),
        fill: rgb("#dbeafe"),
        dg-col(
          gap: 0.4em,
          align-items: "stretch",
          dg-rect([MCQ cards], fill: white, stereotype: "invokes"),
          dg-rect([Run monitor], fill: white, stereotype: "binds"),
          dg-rect([Status bar], fill: white, stereotype: "binds"),
        ),
      ),
      dg-col(
        gap: 0.5em,
        align-items: "stretch",
        align(center, text(size: 7.5pt, fill: luma(60))[`uiReady()` #h(2pt)
          #text(size: 10pt, fill: luma(90), sym.arrow.r)]),
        align(center, text(size: 7.5pt, fill: luma(60))[`mcqSelected(questionId, optionIds)` #h(2pt)
          #text(size: 10pt, fill: luma(90), sym.arrow.r)]),
        align(center, text(size: 7.5pt, fill: luma(60))[`questionSkipped(questionId)` #h(2pt)
          #text(size: 10pt, fill: luma(90), sym.arrow.r)]),
        align(center, text(size: 7.5pt, fill: luma(60))[#text(size: 10pt, fill: luma(90), sym.arrow.l)
          #h(2pt) `questionPayload(question)`]),
        align(center, text(size: 7.5pt, fill: luma(60))[#text(size: 10pt, fill: luma(90), sym.arrow.l)
          #h(2pt) `runStatusChanged(status)`]),
        align(center, text(size: 7.5pt, fill: luma(60))[#text(size: 10pt, fill: luma(90), sym.arrow.l)
          #h(2pt) `sessionPhaseChanged(phase)`]),
        align(center, text(size: 7.5pt, fill: luma(60))[#text(size: 10pt, fill: luma(90), sym.arrow.l)
          #h(2pt) `profileSnapshotCreated(version)`]),
        align(center, text(size: 7.5pt, fill: luma(60))[#text(size: 10pt, fill: luma(90), sym.arrow.l)
          #h(2pt) `panelRequested(mode)` · `panelHidden()` #h(2pt) #text(fill: luma(120))[tray]]),
      ),
      dg-rect(
        header: text(fill: white, weight: "bold", size: 9pt)[Python backend — `wait_session_graph`],
        header-fill: rgb("#166534"),
        fill: rgb("#dcfce7"),
        dg-col(
          gap: 0.4em,
          align-items: "stretch",
          dg-rect([`present_question`], fill: white, stereotype: "node"),
          dg-rect([`capture_response`], fill: white, stereotype: "node"),
          dg-rect([`poll_llm_run`], fill: white, stereotype: "node"),
          dg-rect([`persist_snapshot`], fill: white, stereotype: "node"),
        ),
      ),
    ),
  ),
  caption: [Bridge event flow. Left-to-right are slot invocations from QML; right-to-left
    are Qt signals the scene renders declaratively. The shell holds no business state.],
  kind: "diagram",
  supplement: [Figure],
)

= Session Choreography

The overlay's states are a direct projection of the LangGraph `phase` field, declared
as QML `states` on the overlay root with `Transition`s between them, so the UI never
invents state of its own and every phase change arrives as one animated, interruptible
motion. While the session is `IDLE` there is nothing on screen at all — the app rests
in the system tray. The moment a wait is detected the card appears at screen center
while the workspace is read (`PREPARING`), settles into the run monitor (`WAITING`),
and slides to the question card the moment the orchestrator selects one (`ASKING`).
A commit puts the session briefly in `CAPTURING`, acknowledged by the card flash, and the loop returns to the monitor between
questions. When the run reaches a terminal state or the queue empties, aggregation
happens invisibly (`AGGREGATING` → `SNAPSHOT`) except for a single transient toast —
"Codebase brief updated" — and the ring turns green or red as the session closes (`DONE`).
The card lingers for a couple of seconds so the outcome registers, then slips back to
the tray to wait for the next long prompt.

#table(
  columns: (auto, 1fr, auto),
  align: (left, left, left),
  table.header([*Phase*], [*Card state*], [*Driven by*]),
  [`IDLE`], [Hidden to the system tray; window not shown.], [—],
  [`PREPARING`], [Card appears at screen center; run monitor narrates the analysis.],
    [`sessionPhaseChanged` · `prepStatusChanged`],
  [`WAITING`], [Run monitor forward, ring indeterminate.],
    [`sessionPhaseChanged`],
  [`ASKING`], [Content band slides to the MCQ card.],
    [`questionPayload`],
  [`CAPTURING`], [Accent flash on the committed card.],
    [`mcqSelected` · `questionSkipped`],
  [`AGGREGATING` / `SNAPSHOT`], [No panel change; toast "Codebase brief updated".],
    [`profileSnapshotCreated`],
  [`DONE`], [Ring turns green or red; card lingers ~2.5 s, then hides to the tray.],
    [`sessionPhaseChanged`],
)
