# Project: The "Wait-Time Optimizer" Desktop App
- Core Tech Stack: PySide6 + Qt Quick (QML) UI (FluentWinUI3 dark style), Python backend, LangGraph for orchestration. UI and backend share one process, connected via `UiBridge` signals/slots.
- LLM Access: hosted APIs only, two tiers — BYOK (Anthropic Claude / OpenAI ChatGPT / Google Gemini, keys in Windows Credential Manager via `keyring`) and free open endpoints as the zero-config default. Always preserve the zero-cost `test-free` provider profile.
- Architecture Tool: Typst
- Style Rules: We are building a strict, local, robust system. No JavaScript web wrappers.
- Diagram Requirements: Use the `facade` Typst package (`#import "@preview/facade:0.1.0": *`) for block diagrams and architecture overviews.