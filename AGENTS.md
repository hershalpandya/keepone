## Agent skills

### Issue tracker

GitHub Issues on `hershalpandya/keepone` via `gh` CLI (PRs as a request surface: off). See `docs/agents/issue-tracker.md`.

### Triage labels

Default five canonical labels (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`). See `docs/agents/triage-labels.md`.

### Domain docs

Single-context (`GLOSSARY.md` + `docs/adr/` at repo root). See `docs/agents/domain.md`.

### Shared skills

The skills in `skills-lock.json` are copies from `hershalpandya/skills`. Change them there, never here, then run `npx skills update --source hershalpandya/skills -p -y`. To work on an issue, use `pickup-issue`. What is particular to this repo is in `docs/agents/delivery.md`.

## Checks

Run before committing: `ruff check src tests && mypy && pytest`. The package itself may use only the Python standard library.
