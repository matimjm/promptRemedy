# Wait-Time Optimizer — UI Design

Declarative QML overlay mapped from `ui_ux_storyboard.typ`. The shell holds no business state: it binds to `bridge` properties/signals and reports raw interactions through slots.

## Component tree

```
ApplicationWindow (overlay)
  flags: FramelessWindowHint | WindowStaysOnTopHint | Tool
  color: transparent
  └── Rectangle #surface  (radius 12, Mica tint / #202020, border #3f3f3f)
        ├── MouseArea (pill) — visible when isPill
        └── ColumnLayout — visible when expanded
              ├── title bar (DragHandler → startSystemMove, pin, collapse, close)
              ├── TabBar — Sliders | Questions | Run
              ├── StackLayout
              │     ├── ScrollView + SliderRow Repeater (bridge.sliderCatalog)
              │     ├── McqPanel (session.currentQuestion)
              │     └── RunMonitor (BusyIndicator / Shape ring)
              ├── status bar (bridge.sessionPhase)
              └── toast (profileSnapshotCreated)
```

Reusable `component` blocks inside `Overlay.qml`:

| Component | Role |
|-----------|------|
| `SliderRow` | Continuous catalog row; commits on thumb release |
| `McqPanel` | Single question card; Skip / Confirm → bridge slots |
| `RunMonitor` | Observer-only; states from `runStatusChanged` |

Palette tokens live in `qml/AppTheme/Theme.qml` (singleton module `AppTheme`) and are referenced as `Theme.*`: `#202020`, `#2b2b2b`, `#60cdff`, `#6ccb5f`, `#ff99a4`, …

## Geometry

| Mode | Size | Position |
|------|------|----------|
| Expanded | 420 × 560 | bottom-right, 24px margin |
| Collapsed pill | 200 × 48 | same corner |

`isPill` is true when `userCollapsed`, `sessionPhase === IDLE`, or `DONE` after the 10s hold timer.

## State transitions (`bridge.sessionPhase`)

| Phase | Overlay |
|-------|---------|
| `IDLE` | Pill; no panels |
| `WAITING` | Expanded; Run tab; indeterminate ring |
| `ASKING` | Expanded; Sliders or Questions tab from `currentQuestion.kind` |
| `CAPTURING` | Accent flash on committed control |
| `AGGREGATING` / `SNAPSHOT` | Toast only (`profile vN saved`) |
| `DONE` | Terminal ring color; collapse after 10s |

QML `states` / `transitions` on `#surface` use **150ms** `NumberAnimation` / `ColorAnimation` with **`Easing.OutCubic`** (`ApplicationWindow` does not host states). Window size/position animate via `Behavior` on the overlay — no imperative geometry math.

## Bridge contract

### Signals (Python → QML)

| Signal | Effect |
|--------|--------|
| `questionPayload(question)` | `session.currentQuestion = q` |
| `runStatusChanged(status)` | `runMonitor.runState = s` |
| `sessionPhaseChanged(phase)` | bindings / states re-evaluate |
| `profileSnapshotCreated(version)` | toast |

### Properties

- `bridge.sessionPhase`
- `bridge.runStatusText`
- `bridge.sliderCatalog`

### Slots (QML → Python)

| Slot | When |
|------|------|
| `uiReady()` | `Component.onCompleted` |
| `sliderCommitted(sliderKey, value)` | Slider thumb released |
| `mcqSelected(questionId, optionIds)` | Confirm |
| `questionSkipped(questionId)` | Skip / `S` |

## Motion rules

1. Every animated property change uses a declared `Behavior` or `Transition`.
2. Duration **150ms**, easing **OutCubic**.
3. No imperative UI manipulation — only property bindings, `Connections`, and declarative states.

## Session report log

After each wait session concludes, `ReportGenerator` appends one Markdown entry
(profile constraints, provider fallback config, gateway attempts, digest, and the
profile JSON) to a single rolling file, **`session_reports.md`** at the repo root.
No Typst or PDF is produced — the report is a plain `.md` the user opens in any
editor.

