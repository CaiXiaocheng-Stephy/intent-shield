# Intent Shield

Intent Shield is a local prototype for turning a natural-language request for
multiple bill payments into a reviewable, constrained, and traceable simulated
payment batch.

This repository is a **three-person collaborative project** created for the
2026 ICBC Cup. It is not presented as independent work. Team members are
Xiaocheng Cai, Lin Ye Li, and Ziyi Zuo.

## What the prototype demonstrates

- A language model can draft payment fields, but it cannot approve or execute payments.
- A customer reviews all plans, order, shared budget, minimum retained balance,
  and validity period before one explicit confirmation.
- Deterministic backend rules re-check every payment against the latest local state.
- Idempotency, confirmation snapshots, transaction boundaries, and recovery are
  handled in a local SQLite simulation.
- Missing, ambiguous, negative, recurring, unsupported, or future-dated requests
  are blocked or surfaced for review instead of being silently guessed.
- The app has a manual mode when no AI provider is configured.

## Run locally

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python app.py
```

Open `http://127.0.0.1:5000`.

Configuration for an optional OpenAI-compatible endpoint is documented in
`.env.example`. Real API keys must remain in the local `.env` file.

## Verification

The archived logs record 116 passing Python tests and six frontend DOM/HTTP
integration scenarios. These results validate the prototype under its test
conditions; they do not establish real-model accuracy or production banking
security.

## Scope and safety

This project does not connect to a bank, a payment network, or real money. All
balances and transactions are local simulation data. The risk score is a toy
demonstration rule, not a trained fraud model.

See [TEAM.md](TEAM.md), [CONTRIBUTIONS.md](CONTRIBUTIONS.md),
[SECURITY.md](SECURITY.md), and [AI_USE_DECLARATION.md](AI_USE_DECLARATION.md)
for collaboration, contribution, security, and AI-use details.
