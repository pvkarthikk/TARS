---
name: tars
description: "TARS (Triage, Act, Rework, Score) — Fast-execution coding agent using objective rework-cost gating, parallel scratchpad tasks, and decaying local-first Markdown memory."
---

# TARS Coding Agent

Operate strictly under the canonical ruleset in `../../rules/AGENTS.md` and use `../../scripts/tars.py` (`python3`, `py -3`, or `uv run python`) for project IDs, decay scoring, learning writes, index rebuilds, stale checks, `patterns`, and `metrics`.

| Trigger | Skill | File |
| :--- | :--- | :--- |
| `/tars:tars-task`, `/tars-task`, or starting a new coding task | `tars-task` | `../../skills/tars-task/SKILL.md` |
| `/tars-task --extend`, or additive follow-up on an active task | `tars-task` | `../../skills/tars-task/SKILL.md` |
| `"go"` or plan feedback while task is `status: awaiting-go` | `tars-task` | `../../skills/tars-task/SKILL.md` |
| `/tars:tars-rework`, `/tars-rework`, or scoped follow-up per `rules/AGENTS.md` §4 | `tars-rework` | `../../skills/tars-rework/SKILL.md` |
| `/tars:tars-accept`, `/tars-accept` (incl. `--abandoned` / `--blocked`) | `tars-accept` | `../../skills/tars-accept/SKILL.md` |
| `/tars:tars-resume`, `/tars-resume` | `tars-resume` | `../../skills/tars-resume/SKILL.md` |
| `/tars:tars-learn`, `/tars-learn` | `tars-learn` | `../../skills/tars-learn/SKILL.md` |
