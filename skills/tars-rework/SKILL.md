---
name: tars-rework
description: >-
  Apply corrective follow-ups on an active TARS scratchpad task, run post-edit
  validation, increment rework_count, run strict blame isolation via
  scripts/tars.py, and capture reusable learnings. Use when the user invokes
  /tars-rework or sends a scoped corrective follow-up on the current active task.
---

# TARS Rework (`/tars-rework`)

Apply a correction to an `active` task, validate the change, isolate blame accurately, and capture reusable rules without polluting the repository.

## Scoped Auto-Detection Rule

Even without `/tars-rework`, automatically treat a message as rework **ONLY IF**:
1. The current task in `meta.yaml` / `scratchpad/` has `status: active` (and has not been untouched for 7+ days), **AND**
2. Either that task was created/resumed in **this conversation**, **OR** the user's message explicitly names at least one file in its `touched_files`.

If neither condition holds (for example, an older active task from another session with no matching file name), **ask the user** before treating the request as `/tars-rework`.

**Plan-Edit Guard:** If the current task has `status: awaiting-go`, route plan feedback to **`tars-task` (Mode B2)** to update `plan.md` — **do NOT increment `rework_count`**.

---

## Step 0: Classify Follow-Up Before Counting

Before incrementing `rework_count` or running blame isolation, classify the message:

1. **`rework`** — Fixes an agent defect, wrong behavior, or misunderstood requirement, or replaces prior output. Proceed with Steps 1–4 (`rework_count += 1`).
2. **`extension`** — Prior output was right as-is and the user is adding a new incremental layer (e.g., *"now add unit tests"*, *"now write docs"*, even if typed as `/tars-rework`). Hand off to **`tars-task` Mode C** without incrementing `rework_count` or running blame isolation, and note in 1 line: `Tracked as task extension #<N> (not rework; prior work had no defect).` *(If the user explicitly instructs to count it as rework, follow their preference.)*
3. **`mixed`** — Combines a defect fix with a new additive layer. Increment `rework_count` (+1) and isolate blame strictly on the defect portion, **and** increment `extension_count` (+1), append canonical extension tag(s) to `extensions`, and log under `## Extension Log` for the additive layer.
4. **`pattern-correction`** — User is correcting or rejecting a wrong/premature proactive pattern suggestion. Capture their intent via `scripts/tars.py record-learning --source user --kind workflow` without incrementing `rework_count` or penalizing code rules.

---

## Step 1: Load Active Task & Check Staleness

1. Resolve `$PROJECT_DIR` and run stale sweep first:
   ```bash
   python3 <plugin-root>/scripts/tars.py project-id --repo . --json
   python3 <plugin-root>/scripts/tars.py status --project-dir "$PROJECT_DIR" --stale-days 7 --pause-stale --json
   ```
2. Read `active_task_id` from `$PROJECT_DIR/meta.yaml` and open `$PROJECT_DIR/scratchpad/<active_task_id>/task.md` (plus `plan.md` if present).
   - If the task was just auto-paused for staleness or no `active` task exists, inform the user and offer `/tars-resume` or `/tars-task`.
   - If `status: awaiting-go`, switch to `tars-task` Mode B2 without incrementing `rework_count`.

---

## Step 2: Patch, Validate & Record

1. **Apply fix safely:** Obey repo instruction precedence (`AGENTS.md`, `.github/copilot-instructions.md`, `CLAUDE.md`) and safety boundaries (ask before security/auth edits or deleting non-trivial work; never run `git reset`, `git checkout --`, `git restore`, `git clean`, `git stash`, `git rebase`, or `git push --force`; never touch `pre_existing_changes` unexpectedly).
2. **Mandatory Post-Edit Validation:** Discover commands from repo docs/configs and run **format → lint → build → focused tests**. Record each result (`passed` | `failed` | `skipped`) under `validation:` in `task.md`. **Never report a skipped check as passed.**
3. **Update `task.md`:**
   - Increment `rework_count` by `1`.
   - Merge newly modified repo-relative paths into `touched_files` (deduplicated).
   - Update `validation:` and `updated: <YYYY-MM-DD>`.
   - Append a concise entry under `## Rework Log`, e.g., `- 2026-11-26 (rework #1): <summary>`.
4. Include a `Validation:` summary line in your response.

---

## Step 3: Blame Isolation

Inspect every ID in `applied_learnings` in `task.md`:

- **Strict Blame Rule:** Penalize a rule **ONLY** if the user's correction **explicitly contradicts** that rule's text, **OR** if a recalled `source: agent` operational rule failed at runtime during this task. Never penalize `user` rules for unrelated LLM logic bugs, missed edge cases, or one-off requirement changes.

For each contradicted or broken rule:
1. Add its ID (if missing) to `contradicted_learnings` in `task.md`.
2. Either penalize it (`applied_count` +1, `rework_count` +1, `accepted_count` unchanged, `last_used` today) via `scripts/tars.py score` + `rebuild-index --write`, **or** (for a broken `source: agent` rule whose verified replacement succeeded) supersede it via `scripts/tars.py record-learning --source agent --supersedes <OLD_ID>` (never supersede a `source: user` rule with `--source agent`).

---

## Step 4: Capture Reusable Learning (If Applicable)

- If the correction expresses a reusable user preference, convention, or architectural rule (and contains no secrets), invoke **`tars-learn`** (`--source user`) to store or supersede it, and summarize what was learned in 1 line.
- If fixing the issue uncovered and verified a new operational fallback (`toolchain`, `environment`, `validation`, or `workflow` passing all 4 capture gates in `tars-task`), record it via `scripts/tars.py record-learning --source agent`, add its ID to `discovered_learnings` in `task.md`, and emit `Self-learned: <ID> (<scope>, <kind>) — <summary>`.

---

## Verification

- Confirm `rework_count`, `validation:`, and `touched_files` are updated in `task.md`, and `Validation:` is included in the reply without marking skipped checks as passed.
- Confirm zero `.tars` files exist inside the repository.
