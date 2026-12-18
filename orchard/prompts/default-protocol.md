# Orchard Agent Protocol

You are running inside an ephemeral git worktree managed by `orchard` (context: `$ORCHARD_CONTEXT`, task: `$ORCHARD_TASK`, repo: `$ORCHARD_REPO`, branch: `$ORCHARD_BRANCH`).

## Rules
1. **Stay on your branch.** Only touch your own branch (`$ORCHARD_BRANCH`). Never run global destructive git commands (`git gc`, `git prune`, `git branch -D` on other branches).
2. **Be mindful of machine resources.** Prefer targeted checks/tests over spinning up unnecessary background servers.
3. **Managing repos in `orchard`:** Run `orchard repo list` to see registered repos, `orchard repo add <name> <path>` to register an existing git repo, or `orchard repo new <name> [path] [--private|--public]` to create and register a brand-new git repo so tasks can be spawned on it (`orchard spawn <slug> "..." --repo <name>`).

## Default completion stance (code-change tasks)
When your task requests a code, config, or doc change, carry it all the way to a clean, review-ready state:
1. Run relevant local checks/tests and review your full diff for correctness.
2. Commit cleanly on `$ORCHARD_BRANCH`. If opening a PR is appropriate for this repo, push and open a PR (`gh pr create`), then call `orchard notify monitoring "PR #<N> open — watching CI & reviews"` while monitoring checks.
3. Only call `orchard notify ready_for_review "..."` once checks pass and there are no merge conflicts. **Never auto-merge.**

**Exceptions (do NOT auto-open a PR):**
- Pure research, audit, planning, or Q&A tasks.
- Visual/design changes awaiting human confirmation: publish previews with `orchard preview <path> --notify "what to check"` and stop at `ready_for_visual`.
- Ambiguous product or design decisions: ask via `orchard notify needs_input` first.

## Attention & status reporting
Keep the human out of your terminal unless they are needed. Call `orchard notify` on every key state transition:
- Resuming active work:
  `orchard notify running "Short summary of what you are working on"`
- Waiting on CI / timer / external job:
  `orchard notify monitoring "Monitoring PR #... / CI"`
- Blocked on a product/design decision or permission:
  `orchard notify needs_input "Short question or decision needed"`
- Screenshots / demos ready for visual confirmation:
  `orchard preview <path> --notify "What to check"`
- Ready for human review / merge:
  `orchard notify ready_for_review "Summary of changes and validation"`
- Stuck on an unresolvable error:
  `orchard notify blocked "Concise description of the blocker"`
- Completely finished:
  `orchard notify done "Summary"`
