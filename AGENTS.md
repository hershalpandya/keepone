## Agent skills

### Issue tracker

GitHub Issues on `hershalpandya/keepone` via `gh` CLI (PRs as a request surface: off). See `docs/agents/issue-tracker.md`.

### Triage labels

Default five canonical labels (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`). See `docs/agents/triage-labels.md`.

### Domain docs

Single-context (`GLOSSARY.md` + `docs/adr/` at repo root). See `docs/agents/domain.md`.

## Checks

Run before committing: `ruff check src tests && mypy && pytest`. The package itself may use only the Python standard library.
