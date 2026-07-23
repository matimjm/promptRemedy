# Project: The "Wait-Time Optimizer" Desktop App
- Core Tech Stack: PySide6 + Qt Quick (QML) UI, Python backend, LangGraph for orchestration. UI and backend share one process, connected via `UiBridge` signals/slots.
- UI Style: the app's **own** Qt Quick Controls style, `qml/Remedy` (dark), built on `QtQuick.Templates` with `Basic` as the fallback. Do not reintroduce the stock FluentWinUI3 style — it is image-asset driven, documented by Qt as incomplete, and measurably slower to load. Design tokens live in `qml/AppTheme/Theme.qml`; the shell is `qml/Overlay.qml` plus `qml/parts/`.
- UI Rule: the visible view is **derived** from `sessionPhase` + the live question, never assigned. A live question must always outrank whatever else is on screen — no tabs, no modal that can hold the card while the orchestrator waits out its 300s answer timeout.
- LLM Access: hosted APIs only, two tiers — BYOK (Anthropic Claude / OpenAI ChatGPT / Google Gemini, keys in Windows Credential Manager via `keyring`) and free open endpoints as the zero-config default. Always preserve the zero-cost `test-free` provider profile.
- Architecture Tool: Typst
- Style Rules: We are building a strict, local, robust system. No JavaScript web wrappers.
- Diagram Requirements: Use the `facade` Typst package (`#import "@preview/facade:0.1.0": *`) for block diagrams and architecture overviews.