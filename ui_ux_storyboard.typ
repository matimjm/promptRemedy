// ui_ux_storyboard.typ — The Wait-Time Optimizer
// UI/UX component storyboard: PySide6 + Qt Quick (QML) shell, FluentWinUI3 dark
// style, presented as a borderless always-on-top overlay with a Mica backdrop.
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

// Fluent-dark-inspired palette, so the component-tree figures read like the
// dark UI they describe.
#let ui-bg = rgb("#202020")       // window base — Mica fallback color
#let ui-panel = rgb("#2b2b2b")    // layer fill: title bar, cards, chips
#let ui-well = rgb("#1a1a1a")     // recessed wells: tracks, section headers
#let ui-border = rgb("#3f3f3f")   // card / control stroke
#let ui-ink = rgb("#ffffff")      // text primary
#let ui-muted = rgb("#9d9d9d")    // text secondary
#let ui-accent = rgb("#60cdff")   // Fluent accent (light in dark theme)
#let ui-on-accent = rgb("#0b2436") // text on accent fills
#let ui-success = rgb("#6ccb5f")  // Fluent system success (dark theme)
#let ui-danger = rgb("#ff99a4")   // Fluent system critical (dark theme)

// Dark diagram helpers.
#let ui-node(body, ..args) = dg-rect(
  text(fill: ui-ink, size: 8.5pt, body),
  fill: ui-panel,
  stroke: 0.5pt + ui-border,
  ..args,
)
#let ui-note(body) = text(size: 8pt, style: "italic", fill: ui-muted, body)
// Note variant for accent-filled elements — dark ink, since the accent is light.
#let ui-note-accent(body) = text(size: 8pt, style: "italic", fill: rgb("#28506b"), body)
#let ui-chip(body) = dg-rect(
  text(fill: ui-muted, size: 8pt, body),
  fill: ui-well,
  stroke: 0.5pt + ui-border,
  radius: 8pt,
  inset: (x: 7pt, y: 3pt),
)
// A slider drawn to scale: filled track, thumb, remaining track.
#let ui-slider(frac, width: 84pt) = box(width: width, height: 9pt, stack(
  dir: ltr,
  spacing: 0pt,
  box(height: 9pt, width: frac * (width - 9pt), align(horizon,
    box(height: 3pt, width: 100%, fill: ui-accent, radius: 1.5pt))),
  box(height: 9pt, align(horizon,
    circle(radius: 4pt, fill: ui-accent, stroke: 1pt + ui-ink))),
  box(height: 9pt, width: (1 - frac) * (width - 9pt), align(horizon,
    box(height: 3pt, width: 100%, fill: ui-border, radius: 1.5pt))),
))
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

#align(center)[
  #text(size: 20pt, weight: "bold")[Wait-Time Optimizer]
  #v(0.2em)
  #text(size: 13pt)[UI/UX Component Storyboard]
  #v(0.1em)
  #text(size: 9pt, fill: luma(100))[PySide6 · Qt Quick (QML) · FluentWinUI3 dark · Mica · borderless overlay — local · strict · robust]
]
#v(1.2em)

= Design Language and Aesthetic Rules

The Wait-Time Optimizer is not an application the engineer switches to; it is a
companion that lives at the edge of the screen while a long-running LLM coding prompt
occupies their attention elsewhere. Every visual decision follows from that framing.
The window is a compact, borderless, always-on-top overlay — no OS title bar, no menu
bar, no resize chrome — rendered by the Qt Quick scene graph, which composites the
whole surface on the GPU through Qt's RHI (Direct3D on Windows), so blur, translucency
and motion cost nothing perceptible. It asks for seconds of attention at a time, so it
must look calm at rest, legible at a glance, and it must *never* steal keyboard focus
from the tool the engineer is actually working in. Focus is only acquired when the
engineer clicks or tabs into the overlay deliberately, and `Esc` always collapses it
back to an unobtrusive pill.

The UI is declarative end to end: the scene is a tree of QML components whose
properties are *bound*, never assigned imperatively. The Python side owns all state;
QML renders whatever the bindings currently evaluate to, exactly as a React tree
re-renders from props — except that Qt's bindings are fine-grained, so a changed
value invalidates only the nodes that read it. The visual foundation is the
*FluentWinUI3* style for Qt Quick Controls (with *Material* dark as the
cross-platform fallback), selected once before the engine loads, so every control
inherits the Fluent look without per-component styling:

```python
import sys
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtQuickControls2 import QQuickStyle

app = QGuiApplication(sys.argv)
QQuickStyle.setStyle("FluentWinUI3")        # Material as cross-platform fallback

engine = QQmlApplicationEngine()
engine.rootContext().setContextProperty("bridge", ui_bridge)  # UiBridge(QObject)
engine.load("qrc:/qml/Overlay.qml")
sys.exit(app.exec())
```

The window itself is frameless and transparent; the visible chrome — the 12 px
radius, the border, the shadow — belongs to a root `Rectangle`, not to the OS:

```qml
ApplicationWindow {
    id: overlay
    visible: true
    color: "transparent"
    flags: Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool

    Rectangle {
        id: surface
        anchors.fill: parent
        radius: 12
        color: "#202020"          // opaque fallback when Mica is unavailable
        border.color: "#3f3f3f"
    }
}
```

On Windows 11 the surface goes one step further: after the window is created, its
`winId()` is handed to `DwmSetWindowAttribute` with
`DWMWA_SYSTEMBACKDROP_TYPE = DWMSBT_TRANSIENTWINDOW` (via `ctypes`), which lets the
compositor paint the native Mica/acrylic blur behind the frameless window; `surface`
then drops to a translucent tint so the desktop glows through. Where the backdrop API
is unavailable — Windows 10, other platforms — the same tree renders over the opaque
`#202020` base and nothing else changes. Color stays sparing and semantic: layer
fills a step lighter than the base for the title bar, cards and chips; recessed wells
a step darker; text in Fluent's primary/secondary ramp (Segoe UI Variable, with
Cascadia Mono reserved for values, units, hashes and identifiers). One accent —
Fluent's light-on-dark `#60cdff`, carrying dark ink on filled controls — is reserved
for *interactive state*: the filled span of a slider track, the checked MCQ choice,
the selected tab, the indeterminate sweep of the run ring. Green and red appear in
exactly one place, the run monitor's terminal states, so a flash of color in
peripheral vision always means "your prompt finished."

Motion is where QML earns its keep, and restraint is still the rule. Every animated
property change flows through a declared `Behavior` — `NumberAnimation` or
`ColorAnimation`, 150–200 ms, `Easing.OutCubic` — so transitions are fluid by
construction rather than choreographed by hand: panel switches, the collapse and
expansion of the overlay, the accent flash acknowledging a committed answer. Nothing
else moves. Interaction is keyboard-first once the overlay holds focus: `Shortcut`
items map digits `1`–`9` to MCQ options, `Enter` confirms, `S` skips, the focused
`Slider` already understands arrow keys (one step) and `Shift`+arrows (ten), and
`Tab` walks the focus chain. The entire title bar is a `DragHandler` that delegates
to `overlay.startSystemMove()` — native window dragging with no geometry math — and a
checkable pin `ToolButton` controls the always-on-top flag for the rare session where
the overlay should yield.

= Overlay Shell — Visual Component Tree

The scene tree is deliberately shallow: a frameless transparent `ApplicationWindow`,
one rounded surface `Rectangle` that owns the backdrop, and a `ColumnLayout` dividing
the overlay into the three permanent bands — title bar, content, status bar. The
content band pairs a `TabBar` with a `StackLayout` whose `currentIndex` is bound to
the bar, so exactly one panel is instantiated visibly at a time and switching is a
single property change animated by a `Behavior`.

#figure(
  dg-rect(
    header: text(fill: white, weight: "bold", size: 9pt)[
      `ApplicationWindow` — `FramelessWindowHint` · `WindowStaysOnTopHint` · color `"transparent"`],
    header-fill: luma(40),
    fill: luma(252),
    inset: (x: 10pt, y: 10pt),
    dg-rect(
      header: text(fill: ui-ink, weight: "bold", size: 8.5pt)[
        `Rectangle #surface` — 12 px radius · Mica backdrop (fallback `#202020`) · GPU scene graph],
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
            ui-node([collapse]),
            ui-node([close #linebreak() #ui-note[ToolButton flat]]),
          ),
        ),
        dg-rect(
          header: text(fill: ui-muted, size: 8pt, weight: "bold")[
            center — `TabBar` + `StackLayout` · `currentIndex` bound · one panel visible at a time],
          header-fill: ui-well,
          fill: ui-panel,
          stroke: 0.5pt + ui-border,
          dg-col(
            gap: 0.55em,
            align-items: "center",
            dg-row(
              gap: 0.3em,
              ui-node([Sliders #linebreak() #ui-note[TabButton]]),
              dg-rect(
                text(fill: ui-on-accent, size: 8.5pt)[Questions #linebreak() #ui-note-accent[TabButton · selected]],
                fill: ui-accent,
                stroke: 0.5pt + ui-accent,
              ),
              ui-node([Run #linebreak() #ui-note[TabButton]]),
            ),
            dg-row(
              gap: 0.6em,
              align-items: "start",
              ui-node([Slider panel #linebreak() #ui-note[§ 3.1]]),
              ui-node([MCQ panel #linebreak() #ui-note[§ 3.2]]),
              ui-node([Run monitor #linebreak() #ui-note[§ 3.3]]),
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
            ui-chip([profile v7]),
            ui-chip([session `0197f…`]),
          ),
        ),
      ),
    ),
  ),
  caption: [Overlay shell component tree. The surface `Rectangle` owns all chrome;
    the three bands are permanent, and the content band swaps on one bound index.],
  kind: "diagram",
  supplement: [Figure],
)

= Panel Storyboards

== Continuous Slider Panel

The slider panel is where continuous constraints are tuned — spend ceilings, token
budgets, latency ceilings. Its structure mirrors the backend catalog exactly, and in QML
that correspondence is literal: a `Repeater` instantiates one delegate per row of the
model the bridge exposes from `slider_definitions`, grouped by category, so the panel
is entirely data-driven and never needs a code change when the catalog grows. Each
delegate is a `RowLayout` of caption, `Slider` and readout, where every visual detail
is a binding — the range from the definition record, the readout text from the live
`value`, its color from the `pressed` state — and each binding animates through a
declared `Behavior`:

```qml
component SliderRow: RowLayout {
    required property var def          // one slider_definitions row
    Label  { text: def.label }
    Slider {
        id: input
        from: def.min; to: def.max; stepSize: def.step
        snapMode: Slider.SnapAlways
        Layout.fillWidth: true
        onPressedChanged: if (!pressed) bridge.sliderCommitted(def.sliderKey, value)
    }
    Label {
        text: input.value + " " + def.unit
        font.family: "Cascadia Mono"
        color: input.pressed ? Ui.accent : Ui.textMuted
        Behavior on color { ColorAnimation { duration: 150 } }
    }
}
```

Dragging is cheap and local — the binding graph updates only the readout — and only
releasing the thumb *commits*: the `pressed` edge invokes the bridge slot, the row
flashes accent, and a `sliderCommitted` event enters the backend.

#figure(
  dg-rect(
    header: text(fill: ui-ink, weight: "bold", size: 8.5pt)[
      Slider panel — `ScrollView` → `ColumnLayout` · `Repeater` over the slider catalog],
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
          category section "budget" — `Label` + delegates],
        header-fill: ui-well,
        fill: ui-panel,
        stroke: 0.5pt + ui-border,
        dg-col(
          gap: 0.45em,
          align-items: "stretch",
          dg-rect(
            header: text(fill: ui-muted, size: 7.5pt)[`SliderRow` — `RowLayout` delegate · bindings on range, text, color],
            header-fill: ui-well,
            fill: ui-panel,
            stroke: 0.5pt + ui-border,
            dg-row(
              gap: 0.7em,
              align-items: "center",
              text(fill: ui-ink, size: 8.5pt)[Monthly API spend ceiling],
              ui-slider(0.12),
              text(fill: ui-accent, size: 8.5pt)[`25 USD`],
            ),
          ),
          dg-rect(
            fill: ui-panel,
            stroke: 0.5pt + ui-border,
            dg-row(
              gap: 0.7em,
              align-items: "center",
              text(fill: ui-ink, size: 8.5pt)[Daily token budget],
              ui-slider(0.30),
              text(fill: ui-muted, size: 8.5pt)[`250 k tokens`],
            ),
          ),
        ),
      ),
      dg-rect(
        header: text(fill: ui-muted, size: 8pt, weight: "bold")[
          category section "service"],
        header-fill: ui-well,
        fill: ui-panel,
        stroke: 0.5pt + ui-border,
        dg-row(
          gap: 0.7em,
          align-items: "center",
          text(fill: ui-ink, size: 8.5pt)[P95 response latency budget],
          ui-slider(0.26),
          text(fill: ui-muted, size: 8.5pt)[`8000 ms`],
        ),
      ),
      align(center, text(fill: ui-muted, size: 9pt)[#sym.dots.v #h(4pt)
        #ui-note[quality section follows — one delegate per active `slider_definitions` row]]),
    ),
  ),
  caption: [Slider panel storyboard. The accent fill and readout are live bindings on
    the thumb; releasing the thumb commits the value and invokes `sliderCommitted`.],
  kind: "diagram",
  supplement: [Figure],
)

== Categorical MCQ Panel

Categorical constraints arrive one question at a time, each rendered as a single
card — a `Frame` on Fluent's layer fill with an 8 px radius — that fills the content
band. Presenting one card rather than a form keeps each interruption answerable in
under five seconds, which is the entire premise of the app. The card header carries
the question prompt and a small category chip; the body lays the options out in a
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
        dg-row(
          gap: 0.6em,
          align-items: "center",
          text(fill: ui-ink, size: 9pt, weight: "bold")[How will this project access models?],
          ui-chip([access]),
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
          ui-node([1 · my own API keys]),
          dg-rect(
            text(fill: ui-on-accent, size: 8.5pt)[2 · free tiers only #linebreak() #ui-note-accent[checked]],
            fill: ui-accent,
            stroke: 0.5pt + ui-accent,
          ),
          ui-node([3 · mixed]),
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
While the status is `running` the ring is a `BusyIndicator` — FluentWinUI3 renders it
as the familiar indeterminate Fluent ring in accent blue. The terminal states swap in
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
          ui-note[`running` — `BusyIndicator`, indeterminate],
        ),
        dg-col(
          gap: 0.4em,
          align-items: "center",
          ui-ring(sym.checkmark, [done], color: ui-success),
          ui-note[`succeeded` — `Shape` ring · `#6ccb5f`],
        ),
        dg-col(
          gap: 0.4em,
          align-items: "center",
          ui-ring(sym.times, [failed], color: ui-danger),
          ui-note[`failed` / `cancelled` — `Shape` ring · `#ff99a4`],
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
          dg-rect([Slider delegates], fill: white, stereotype: "invokes"),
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
        align(center, text(size: 7.5pt, fill: luma(60))[`sliderCommitted(sliderKey, value)` #h(2pt)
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
motion. While the session is `IDLE` there is nothing on screen but a collapsed pill in
the corner. The moment a run is registered the pill expands into the overlay with the
run monitor forward (`WAITING`), and when the orchestrator selects a question the
content band slides to the appropriate panel (`ASKING`) — sliders for a continuous
item, a card for a categorical one. A commit puts the session briefly in `CAPTURING`,
acknowledged by the row or card flash, and the loop returns to the monitor between
questions. When the run reaches a terminal state or the queue empties, aggregation
happens invisibly (`AGGREGATING` → `SNAPSHOT`) except for a single transient toast —
"profile v8 saved" — and the ring turns green or red as the session closes (`DONE`).
The overlay then waits, collapsed and silent, for the next long prompt.

#table(
  columns: (auto, 1fr, auto),
  align: (left, left, left),
  table.header([*Phase*], [*Overlay state*], [*Driven by*]),
  [`IDLE`], [Collapsed pill; no panels instantiated.], [—],
  [`WAITING`], [Overlay expanded, run monitor forward, ring indeterminate.],
    [`runStatusChanged`],
  [`ASKING`], [Content band slides to slider panel or MCQ card.],
    [`questionPayload`],
  [`CAPTURING`], [Accent flash on the committed row / card.],
    [`sliderCommitted` · `mcqSelected`],
  [`AGGREGATING` / `SNAPSHOT`], [No panel change; toast "profile v#emph[N] saved".],
    [`profileSnapshotCreated`],
  [`DONE`], [Ring turns green or red; overlay collapses after 10 s.],
    [`sessionPhaseChanged`],
)
