# promptRemedy — Codebase brief

_Auto-generated from wait-session answers. The source of truth is the project's knowledge store; edits here are overwritten. Only confirmed facts appear._

## Conventions

- Is providers.toml for third-party only? → **Yes, 3rd party only** _(confidence 0.55)_
- Is prompts/ directory for backend or qml code? → **Only backend code** _(confidence 0.55)_
- Is qml/ directory for frontend code only? → **Yes, purely frontend** _(confidence 0.55)_
- Does .github/workflows/ci.yml run all tests? → **No, just subset** _(confidence 0.55)_
- Is pyproject.toml for build config only? → **Yes, build only** _(confidence 0.55)_
- Does backend/privacy.py enforce rules in privacy_firewall_architecture.typ? → **No, enforcement is distributed** _(confidence 0.55)_

## Ownership & policy

- Does backend/memory.py own all data storage? → **No, other modules store data too** _(confidence 0.55)_
- Does backend/orchestrator.py own all business logic? → **Yes, the main entry** _(confidence 0.55)_

## Risk & review

- Does a change under backend/gateway.py need review beyond the usual? → **Always; treat it as sensitive** _(confidence 0.55)_

## Domain vocabulary

- Are 'gates' in test_gateway_gates.py user authentication steps? → **No, for api rate limiting** _(confidence 0.55)_

_Generated 2026-08-18T18:58:14Z._
