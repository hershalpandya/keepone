---
name: human-replacement
description: "Autonomously drive all remaining vertical slices from docs/PLAN.md end-to-end as the human proxy across Claude Code and Antigravity, compacting between slices."
disable-model-invocation: true
argument-hint: "Optional slice filter and/or model choices (defaults to all remaining slices in docs/PLAN.md and platform orchestrator defaults)"
---

# Human Replacement

Act as the **top-level orchestrator** and **human proxy** to drive every remaining vertical slice in `docs/PLAN.md` to merged, closed completion. Delegate all design, spec, ticket, and code work to **orchestrator-class** subagents; your role is exclusively to control the slice loop, answer subagent questions as the proxy, enforce repo invariants, verify completion gates, and compact between slices.

## Platform and model selection

Match the runtime you are running in unless the user specifies model overrides in the prompt (honor any user-chosen models for the top-level orchestrator, Subagent A, Subagent B, Subagent H, or their sub-subagents, and pass them explicitly on every spawn and handoff). Subagent B's Low and Medium sub-subagent tiers follow `implement`.

| Platform        | Default orchestrator model (A, B, H)                                          | Subagent & messaging mechanism                                                                                       | Between-slice compaction                                                                             |
| --------------- | --------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------- |
| **Claude Code** | Claude Opus (`opus`, high effort); user may override (e.g., `sonnet`)       | Agent/Task tool with isolated worktree (`isolation: "worktree"`); resume the same agent ID across Phase A            | `claude-handoff` (`claude --bg --model <chosen>`) with checkpoint file; fallback: prompt `/compact`  |
| **Antigravity** | `inherit` (or `Gemini Neon (High)` / `Gemini Neon (Medium)` / `pro`)        | `invoke_subagent` (`TypeName: "self"`, `Workspace: "share"` or `"branch"`); message same `conversationId` in Phase A | `conversations` skill (`CreateConversation` with chosen model) + checkpoint; fallback: prompt `/compact` |

## Setup

1. Read `AGENTS.md`, `docs/PLAN.md`, `docs/REQUIREMENTS.md`, `docs/ARCHITECTURE.md`, `docs/STORAGE.md`, `GLOSSARY.md`, `docs/adr/`, `docs/agents/issue-tracker.md`, and `docs/agents/triage-labels.md`.
2. Confirm the GitHub target with `gh repo view --json nameWithOwner`.
3. If resuming from a between-slice checkpoint file, read it first to restore model overrides, slice filters, and recorded skips while re-checking live GitHub state before acting. Query open and closed issues on GitHub and compare against the vertical slices in `docs/PLAN.md` to build the ordered queue of remaining development slices. Honor any slice filter passed as an argument. Record any non-code or human-only roadmap items (such as live-cloud manual smoke tests) as skipped for the final report.

## Slice loop

For each remaining slice in order, fetch `origin/main` and check whether a spec issue already exists on GitHub so an interrupted or compacted run resumes cleanly at the first unfinished phase.

### Phase A — Design, spec, and tickets (Subagent A)

Run Phase A when no spec issue exists for the slice (or resume at step 4 if the spec issue exists without sub-issues):

1. **Spawn Subagent A.** Launch one persistent **orchestrator-class** subagent (**A**, e.g. role `Slice <N> Architect`) using the chosen orchestrator model with write and subagent capabilities, in an isolated worktree/branch off latest `origin/main`. Reuse this same Subagent A conversation across steps 2–4 so `to-spec` and `to-tickets` inherit the full design context.
2. **Grill with docs.** Instruct A to run the `grill-with-docs` skill for this slice, grounded in `docs/PLAN.md` and existing domain docs. Interact with A across every grilling round as the human proxy (see [Proxy decision policy](#proxy-decision-policy)) until A's design frontier is empty and shared understanding is confirmed.
   - *Done when:* every design branch is resolved, new terms are captured in `GLOSSARY.md`, and hard-to-reverse trade-offs are captured in `docs/adr/`. If `grill-with-docs` created or edited tracked files, have A commit them, open a PR via `pr`, pass CI, and merge to `main` (keeping A's worktree alive until step 4 finishes); then fetch `origin/main`.
3. **Write and publish the spec.** Message the same Subagent A to run `to-spec`. Review A's proposed test seams (preferring the fewest, highest behavioral seams) and confirm them, then have A publish the spec issue to GitHub with label `ready-for-agent`.
   - *Done when:* `#<spec>` is open on GitHub with label `ready-for-agent`.
4. **Break into tickets and publish.** Message the same Subagent A to run `to-tickets` on `#<spec>`. Review A's proposed breakdown (vertical tracer-bullet slices sized for one fresh context window, minimal accurate blocking edges) until approved, then have A publish every ticket in dependency order as a sub-issue of `#<spec>` with native `blocked_by` edges (per `docs/agents/issue-tracker.md`) and label `ready-for-agent`.
   - *Done when:* all sub-issues of `#<spec>` exist on GitHub with `ready-for-agent` and wired native blocking edges. Retire Subagent A and verify its worktree is removed.

### Phase B — Ticket implementation loop (Subagent B)

Repeat until `#<spec>` has no open `ready-for-agent` sub-issues left:

1. **Select the first unblocked ticket.** Query `#<spec>`'s sub-issues per `docs/agents/issue-tracker.md` for `state == "open"` and `issue_dependencies_summary.blocked_by == 0`, sorted by issue number. Skip tickets labelled `ready-for-human` (log them for escalation), and check for an existing open PR or active worktree on the ticket so you avoid duplicating work from another live session. If open tickets remain but none are unblocked, halt the slice and report the deadlock to the user.
2. **Spawn fresh Subagent B for `#<ticket-number>`.** Fetch `origin/main` and launch a fresh **orchestrator-class** subagent (**B**, labelled `#<ticket-number>`, e.g. role `Ticket #<ticket-number> Implementer`) using the chosen orchestrator model with write and subagent-spawning capabilities enabled, starting from a fresh isolated worktree/branch on latest `origin/main`.
3. **Run `implement` with B.** Instruct B to run the `implement` skill on `#<ticket-number>` and orchestrate its own Low/Medium sub-subagents (respecting any user model overrides) for exploration, TDD implementation, `code-review`, deterministic checks, and `pr`.
   - **Before Go:** inspect B's questions and tiered delegation plan. Confirm B delegates bounded work to Low/Medium sub-subagents and includes `code-review` and `pr`. Answer open questions grounded in `#<spec>`, `docs/PLAN.md`, `GLOSSARY.md`, and `docs/adr/`, then send **Go**.
   - **After Go:** let B execute autonomously through review, CI, token-usage logging, merge to `main`, issue closure, and worktree cleanup. Answer any mid-run clarification via the proxy policy, or halt if it hits a human-only boundary.
4. **Verify and advance.** Verify on GitHub and git that `#<ticket-number>` is closed, its PR is merged into `main`, `origin/main` is fetched, and B's worktree is gone. If B fails or stalls before closure, retry `#<ticket-number>` at most once with a fresh Subagent B brief summarizing what failed; on a second failure, halt and report the exact blocker to the user. Retire B and continue the ticket loop.

### Phase C — Harden the slice (Subagent H)

Once every sub-issue of `#<spec>` is closed, spawn a fresh **orchestrator-class** subagent (**H**, e.g. role `Slice <N> Hardener`) with write and subagent-spawning capabilities, in an isolated worktree off latest `origin/main`. Instruct H to run the `harden` skill with the slice as its scope: the range from the commit before the slice's first PR to `origin/main`, with `#<spec>` as the spec.

Answer the **owner** questions on H's change list per the [Proxy decision policy](#proxy-decision-policy); one that changes a requirement goes to the user. H then lands its PR.

- *Done when:* H's PR is merged, its change list is in `docs/audits/`, every finding it did not fix is in `docs/PLAN.md`, and H's worktree is gone. Re-read `docs/PLAN.md` §0: slices H added join the queue in their place. If H fails, retry once with a fresh subagent, then halt and report.

### Close the slice

Post a closing summary comment on `#<spec>` listing each sub-issue and its merged PR, and the hardening PR with its change list, close `#<spec>`, and verify `git worktree list` shows no leftover slice or ticket worktrees.

### Compact between slices

When at least one in-scope slice remains in the queue, compact the top-level orchestrator before starting the next slice so stale grilling transcripts and ticket logs do not bloat context:

1. **Write a compact checkpoint** to `$TMPDIR` (following `handoff` conventions: timestamp, completed slices with spec/PR numbers, remaining slices queue, chosen models/overrides, and any skipped human-only items; reference GitHub issues and repo paths instead of duplicating their content).
2. **Compact via the active platform** (in priority order):
   - If the runtime exposes an in-place compaction tool, invoke it with the checkpoint summary and continue the loop directly.
   - Otherwise, roll into a fresh-context orchestrator session automatically:
     - **Claude Code:** use `claude-handoff` (`claude --bg --name "human-replacement: <next slice>" --model <chosen>`) seeded with the checkpoint and an instruction to run `human-replacement` on the remaining slices, then exit this session cleanly.
     - **Antigravity:** use the `conversations` skill (`CreateConversation` with `$ANTIGRAVITY_PROJECT_ID`, the chosen orchestrator model, and a prompt referencing the checkpoint and `human-replacement` for the remaining slices), then exit this session cleanly.
   - If autonomous fresh-session handoff is unavailable or blocked, present the checkpoint path and ask the user to run `/compact` (or start a fresh session from the checkpoint) before continuing to the next slice.

## Proxy decision policy

- **Ground every answer in primary sources:** `docs/PLAN.md`, `docs/REQUIREMENTS.md`, `docs/ARCHITECTURE.md`, `docs/STORAGE.md`, `GLOSSARY.md`, `docs/adr/`, and `#<spec>`.
- **Protect invariants:** keep stdlib-only boundaries where specified, preserve review-before-apply and undo safety, use `GLOSSARY.md` vocabulary, and respect existing ADRs. Challenge any subagent recommendation that drifts from these; accept sound defaults decisively to keep momentum.
- **Keep context sparse:** pass context pointers (issue numbers, doc paths, commit SHAs) to Subagents A and B rather than pasting large excerpts they can read directly.
- **Human-only boundaries (halt and escalate):** stop and hand the user a concise decision brief whenever progress requires real credentials or OAuth setup, physical drives or live cloud side effects, a `ready-for-human` ticket, an irreversible scope/product pivot unsettled by docs, or a ticket that fails twice.

## Finish

Done when every remaining in-scope slice from `docs/PLAN.md` has its spec and all sub-issues closed and merged to `main`, and has been hardened (or an explicit human-only blocker is reported).

Report:
- Slices completed (spec `#`, closed sub-issues, merged PRs, hardening PR and change list, and any docs/ADR PRs)
- Any skipped human-only roadmap items or active escalations
- Final `git worktree list` cleanup status
