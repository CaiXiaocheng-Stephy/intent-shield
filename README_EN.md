# Intent Shield

[中文](README.md) | [English](README_EN.md) | [Architecture](docs/architecture.md) | [Validation](docs/validation.md) | [My Contribution](CONTRIBUTIONS.md) | [AI Use](AI_USE_DECLARATION.md)

![Status](https://img.shields.io/badge/status-local_prototype-0f766e?style=flat-square)
![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)
![Flask](https://img.shields.io/badge/Flask-3.1-000000?style=flat-square&logo=flask)
![Tests](https://img.shields.io/badge/tests-116_passed-2f855a?style=flat-square)

> **The language model drafts payments; deterministic rules verify and execute each simulated payment only after one explicit customer confirmation.**

Intent Shield is a local prototype for turning a natural-language request for
multiple bill payments into a reviewable, constrained, and traceable simulated
payment batch. It does not connect to a real bank, payment network, merchant,
or real funds.

![Intent Shield batch-payment workspace](docs/interface-preview.png)

<p align="center"><sub>Batch-payment workspace preview. Manual mode remains available when no AI provider is configured.</sub></p>

> [!IMPORTANT]
> This is a **three-person collaborative project** created for the 2026 ICBC
> Cup, not independent work. The team members are Xiaocheng Cai, Lin Ye Li, and
> Ziyi Zuo. See [TEAM.md](TEAM.md) and [CONTRIBUTIONS.md](CONTRIBUTIONS.md) for
> the collaboration boundaries and individual contribution.

## At a glance

| Area | Summary |
|---|---|
| Problem | A model understanding a payment request does not mean the customer has authorized a payment |
| Design | AI drafts fields; the customer confirms once; deterministic backend rules execute each payment |
| Stack | Python, Flask, SQLite, OpenAI-compatible API, vanilla JavaScript |
| Implemented | Multi-request parsing, evidence checks, shared budget, minimum balance, idempotency, recovery, and audit export |
| Evidence | 116 Python tests, 6 frontend DOM/HTTP scenarios, normal-path and safety-path demonstrations |
| My role | Verification and data analysis: test execution, edge cases, persistence checks, and result documentation |
| Scope | Single-customer local prototype with simulated balances and transactions |

## Design principles

1. **The model has no payment authority.** It only proposes a structured draft.
2. **The customer confirms the full batch once.** Recipients, amounts, order,
   shared budget, minimum retained balance, and validity period are reviewed together.
3. **Execution is deterministic.** Every payment is rechecked against the latest
   local state, and the model cannot approve, alter, or force a payment.

## Core flow

```mermaid
flowchart LR
    A[Natural-language request] --> B{Input mode}
    B -->|AI mode| C[Model drafts structured fields]
    B -->|Manual mode| D[Customer enters a payment plan]
    C --> E[Local field and source-evidence checks]
    D --> E
    E --> F[Customer reviews and confirms once]
    F --> G[Per-payment authorization and balance checks]
    G -->|Pass| H[Update local simulated ledger]
    G -->|Reject or pause| I[Do not debit; record the reason]
    H --> J[Results, balance history, and audit export]
    I --> J
```

## What the prototype demonstrates

- Multiple payment requests can be decomposed without silently changing the requirement count.
- Amounts, recipients, and bill identifiers must be supported by the original input.
- One confirmation binds the entire batch, its order, and its shared constraints.
- The batch budget is a shared limit rather than an amount reused by every payment.
- Every payment is checked against the latest local balance and minimum retained balance.
- Confirmation snapshots, transaction boundaries, idempotency, and recovery prevent duplicate debits.
- Unsupported, ambiguous, negative, recurring, or future-dated requests are surfaced or blocked.
- Diagnostic output is sanitized before display, and API keys are never sent to the browser.
- Manual mode remains usable when no AI provider is configured.

## Architecture

| Module | Responsibility |
|---|---|
| `app.py` | Flask application factory, CSRF, JSON API, security headers, and local binding |
| `ai_client.py` | OpenAI-compatible transport, HTTPS restrictions, timeouts, and sanitized errors |
| `batch_parser.py` | Multi-request prompt, structured output validation, and source-evidence checks |
| `intent_parser.py` | Chinese amount rules, simulated-recipient mapping, and input guards |
| `batch_service.py` | Confirmation snapshots, shared budget, execution, recovery, and idempotency |
| `intent_shield.py` | Authorization checks and the SQLite simulated ledger |
| `diagnostics.py` | Field-level issues, repair suggestions, and sensitive-data redaction |
| `templates/`, `static/` | The batch-payment workspace |
| `tests/` | Core rule, HTTP API, AI protocol, and frontend DOM integration tests |

See [docs/architecture.md](docs/architecture.md) and
[docs/authorization-and-ledger.md](docs/authorization-and-ledger.md) for details.

## Run locally

Requirements: Python 3.10 or newer.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python app.py
```

Open `http://127.0.0.1:5000`. The first launch creates a local simulated
SQLite ledger and session secret under `data/`; both are excluded from Git.

To enable AI drafting, copy `.env.example` to `.env` and configure an
OpenAI-compatible endpoint:

```dotenv
AI_BASE_URL=https://api.deepseek.com
AI_API_KEY=your-local-key
AI_MODEL=deepseek-flash
DRAFT_MODE=ai
AI_TIMEOUT_SECONDS=60
AI_JSON_MODE=true
```

Never commit a real `.env` file, API key, runtime database, or session secret.

## Verification

| Check | Recorded result | What it demonstrates |
|---|---:|---|
| Python automated tests | 116 / 116 passed | Authorization, budget, balance, idempotency, concurrency, recovery, parsing, diagnostics, and HTTP behavior |
| Frontend DOM/HTTP scenarios | 6 / 6 passed | Complete, missing, paused, failed, diagnostic, and feedback flows |
| Normal batch demonstration | 5,000 → 4,150 MOP | Payments of 500, 200, and 150 MOP update the balance correctly |
| Minimum-balance protection | First payment paused; no debit | With 3,300 MOP and a 4,000 MOP floor, execution stops safely |

Run the Python suite with:

```powershell
python -m unittest discover -s tests -v
```

Archived outputs are available in [docs/python-test-results.txt](docs/python-test-results.txt)
and [docs/frontend-test-results.txt](docs/frontend-test-results.txt). These
results validate the implementation under recorded test conditions; they do not
establish real-model accuracy or production banking security.

## Safety and scope

- All payments, balances, and authorization records are local simulated data.
- The project does not connect to bank accounts, payment networks, merchants, or real funds.
- The repository excludes real API keys, customer information, bank data, runtime databases, and session secrets.
- The model receives the current request and a fixed extraction prompt, not account balances or payment history.
- The minimum retained balance only constrains simulated payments that pass through this module.
- The demonstration risk score is a rule, not a trained fraud-detection model.
- This is a single-customer prototype without production identity, merchant verification, disaster recovery, or multi-tenant isolation.

See [SECURITY.md](SECURITY.md) and [docs/validation.md](docs/validation.md) for
the detailed security boundary and validation limits.

## My contribution

Xiaocheng Cai's primary responsibility was **verification and data analysis**.
His work included running the existing test suite, checking authorization and
boundary cases, reviewing persistence after restart, and organizing the observed
results, screenshots, and sample JSON. The technical implementation, product
rules, proposal, and shared deliverables remain team results. See
[CONTRIBUTIONS.md](CONTRIBUTIONS.md) for the full role description.

## Team and AI use

The project was completed by Xiaocheng Cai, Lin Ye Li, and Ziyi Zuo: Lin Ye Li
led technical implementation and product rules, Xiaocheng Cai led verification
and data analysis, and Ziyi Zuo led proposal writing and business analysis.
Generative AI assisted with repository organization, documentation editing,
test review, and release preparation. See [TEAM.md](TEAM.md) and
[AI_USE_DECLARATION.md](AI_USE_DECLARATION.md) for details.

## Repository layout

```text
intent-shield/
|-- README.md
|-- README_EN.md
|-- TEAM.md
|-- CONTRIBUTIONS.md
|-- AI_USE_DECLARATION.md
|-- SECURITY.md
|-- app.py
|-- ai_client.py
|-- batch_parser.py
|-- batch_service.py
|-- diagnostics.py
|-- intent_parser.py
|-- intent_shield.py
|-- .env.example
|-- data/
|-- docs/
|-- static/
|-- templates/
`-- tests/
```

## Portfolio takeaway

This repository is intended to demonstrate verification thinking in an
AI-enabled financial workflow: constrain model output, preserve an explicit
authorization boundary, test rejection and recovery paths, document evidence
and limitations, and state collaborative ownership clearly.

Author profile: [CaiXiaocheng-Stephy](https://github.com/CaiXiaocheng-Stephy)
