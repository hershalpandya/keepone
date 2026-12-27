---
name: implement
description: "Pick up an issue, spec, or ticket set; align on decisions and a tiered delegation plan before Go, then orchestrate implementation through review, testing, PR, merge, and closure."
disable-model-invocation: true
---

# Implement an issue or spec

## Before Go

Read `AGENTS.md`, `docs/agents/issue-tracker.md`, the issue/spec and its comments, linked ADRs under `docs/adr/`, and open blockers. If the ticket reference is ambiguous, ask before reading further. State the title and what counts as done.

Ask only for decisions or actions that need the user, with a recommended default and clickable choices when supported. Ask one question at a time when an answer changes what you ask next.

Draft the **delegation plan** (see [Orchestration](#orchestration)): the tasks the work breaks into, each with its tier and whether it runs in parallel. Show it with your questions as a short table.

Stay read-only in this phase. If there are no questions, say so, show the delegation plan, and wait for **Go**. A lone **Go** accepts the defaults and delegation plan; an explicit instruction to start counts as Go.

## After Go

When starting work on an issue, mark it **In progress** using the repo's existing label or project status. If none exists, report that and proceed.

Own the work through implementation, testing, review, PR, merge, and closure within any limits the user set.

### Autonomy

After Go, work autonomously to completion. Settle minor later choices with the recommended default and record them in the PR.

Whenever a skill or doc asks for human sign-off on an artifact or check, dispatch an independent fresh-context review agent with the evidence instead. Its `APPROVE` with no blocking findings counts as the approval (record it and name the reviewer); a `REJECT` is a finding to fix and re-review.

### Orchestration

You are the **orchestrator**: you plan, delegate, integrate, and own the result. Subagents execute bounded work on the cheapest tier that can do it reliably. Pass the model and reasoning effort explicitly on each subagent call.

| Tier             | Models                                                      | Give it                                                               | Examples                                                                                                                                      |
| ---------------- | ----------------------------------------------------------- | --------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------- |
| **Low**          | Claude Haiku on high effort, or Gemini Helium on low effort | Mechanical, read-only, or fully specified work with a checkable result | Find files/call sites, read CI logs, run deterministic checks (`ruff`, `mypy`, `pytest`, hook tests) and report failures, apply labels, verify closure |
| **Medium**       | Claude Sonnet or Gemini Helium, on medium effort            | Bounded work needing judgment within a clear brief                    | Implement a slice with tests, write a failing test, fix a diagnosed bug, `code-review` Spec and Standards reviewers, approval reviews, PR body |
| **Orchestrator** | You: generally Claude Opus or Gemini Neon                   | High-cost-of-error or whole-picture work                              | Design choices, unclear diagnosis, splitting work, integrating results, final verification, merge                                             |

Match the agent platform you run in (Claude models under Claude Code, Gemini models under Gemini). When unsure between two tiers, pick the cheaper one and escalate on failure.

- **Delegate.** Give each subagent a self-contained brief: goal, files it may touch, definition of done, and what to report. Run independent tasks in parallel; keep writers disjoint on files, serializing tasks that touch the same files.
- **Escalate.** If a subagent result is wrong, incomplete, or uncertain, retry once one tier up (`Low → Medium → Orchestrator`) with what failed. Record escalations in the PR.
- **Assimilate.** Read every result and diff before building on it. Integrate pieces coherently, resolve conflicts, and verify the whole change so it reads as one developer's work.

Update the delegation plan when the scope shifts and note the change in the PR.

### Required skills

- **`code-review`** for every change: run fresh-context Spec and Standards reviewers, fix verified blockers, and recheck affected paths.
- **`pr`** when creating or updating the pull request description.
- **`tdd`** when building behavior test-first at pre-agreed seams or reproducing a regression.
- **`diagnosing-bugs`** when the cause of a bug or regression is unclear.
- **`improve-codebase-architecture`** when an architecture review is requested; apply agreed changes within scope.
- **`handoff`** when another session must take over.

Use other applicable skills in `.agents/skills/` as well. If a named skill is unavailable, follow the equivalent repo workflow and report what was verified.

## Finish

### Verify and open PR

Run the repo's deterministic checks (`ruff check src tests`, `mypy`, `coverage run -m pytest` + `coverage report`, plus `bash tests/prose-only.sh` and `bash tests/pre-commit-scope.sh` when hook/scope scripts change) and exercise changed behavior through its normal entry point (`keepone` CLI, including stdlib-only install when packaging or imports change).

Commit work cleanly, open or update the PR using `pr`, and apply the matching category label from `.github/release.yml`. Leave `v*` release tags untouched unless explicitly asked.

Track CI on the merge candidate: diagnose failures, retry transient failures, and rerun checks after fixes. Record which acceptance items passed, which still need evidence, and which the user explicitly waived.

### Log token usage

Before the issue closes (whether by a merge with `Closes #<n>` or manually), comment on the issue with this session's **token usage** (input, output, cached/thinking if available, and total tokens, including subagents where reported). If the current environment does not expose token counts, state what usage details are available and why token counts could not be reported.

### Merge and close

Honor any merge hold. Otherwise, once required reviews, CI checks, and acceptance items are satisfied or explicitly waived, merge the PR if one is needed and verify the issue closed (close it per `docs/agents/issue-tracker.md` if merge did not close it). If a human-only action blocks progress, ask for that specific action and continue independent work.

### Clean up and report

Once the PR has merged, verify `git status` is clean and no unmerged commits remain, then remove this session's worktree and local branch, remove other finished worktrees that have no active session, uncommitted changes, or unmerged commits, and clear re-downloadable caches if disk free space is under 10 GB. Stop background tasks or servers started in this session and remove temporary files. Done when `git worktree list` shows no worktree for this session and every kept worktree is named with a reason.

Report: PR link, merge result, agent approvals recorded, tier and model used per task, token usage logged, what was cleaned up or kept, and any outstanding work.
