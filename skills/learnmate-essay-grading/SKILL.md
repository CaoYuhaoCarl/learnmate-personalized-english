---
name: learnmate-essay-grading
description: Batch-grade handwritten English essay images through LearnMate's headless CLI (20-point rubric, evidence, corrections, model essay, and student learning profiles). Use when grading single or class-batch essay photos/scans, injecting an external writing prompt for unprinted answer sheets, or resuming interrupted essay-grading batches.
---

Grade handwritten English essay images (`1 image = 1 essay`) from any local workspace by invoking LearnMate's headless module CLI.
The CLI loads `GOOGLE_API_KEY` from the LearnMate repository `.env` automatically, leaves source images untouched, writes clean JSON to `stdout`, and exports both Markdown and PDF reports when `--out-dir` is provided.

## Workflow

1. **Verify assignment prompt and choose input mode**
   - When neither the user nor `--manifest` provides an assignment prompt, inspect one sample image before launching the batch:
     - **Printed prompt visible on the sheet**: proceed directly without interrupting the user.
     - **Handwriting only (or truncated prompt)**: in interactive sessions, pause and ask the user for the assignment prompt so content scoring evaluates actual required points instead of falling back to `3.0/5` or inferring points from student text; offer a direct opt-out (for example, "grade directly") when the user only wants language and expression feedback.
     - **Prompt opted out or non-interactive run**: proceed with `--mode writing` (bypassing `auto` classification, which expects a printed prompt) and note in the final summary that required-point coverage was unverified.
   - Pass `--prompt "<assignment prompt>"` whenever an external prompt is supplied, or write a UTF-8 JSON `--manifest` when upstream knows `student_id`, `student_name`, `submission_date`, or per-item prompts.
   - Choose `--mode writing` for confirmed essay folders (skips image classification, halving model calls) or keep `--mode auto` (default) for mixed folders with printed prompts.
   - Always pass an isolated `--out-dir <dir>` (for example, `./grading-out`) unless the caller explicitly asks for pure in-memory `stdout` JSON with no files on disk.
     When `--out-dir` is set, `--render` defaults to `pdf`, exporting both Markdown (`reports/*.md`) and PDF (`reports/pdf_exports/*.pdf`) alongside per-item checkpoints and `batch_result.json`.
   - Completion criterion: prompt source is resolved (printed on sample sheet, supplied via `--prompt` or `--manifest`, or explicitly opted out under `--mode writing`), `--out-dir` is chosen, and CLI flags are finalized.

2. **Invoke the CLI**
   Resolve the LearnMate checkout and virtualenv directly from this skill's realpath so the command works from any external working directory:
   ```bash
   LEARNMATE_ROOT="$(python3 -c 'import os; from pathlib import Path; print(Path(os.path.realpath(os.path.expanduser("~/.agents/skills/learnmate-essay-grading/SKILL.md"))).parents[2])')"
   LEARNMATE_PY="$(python3 -c 'import sys; from pathlib import Path; p = Path(sys.argv[1]).resolve(); print(next(d / ".venv/bin/python" for d in (p, *p.parents) if (d / ".venv/bin/python").is_file()))' "$LEARNMATE_ROOT")"

   PYTHONPATH="$LEARNMATE_ROOT" "$LEARNMATE_PY" \
     -m english_coach.cli \
     --out-dir ./grading-out \
     [PATHS...] \
     [--manifest batch.json] \
     [--prompt "Write an email about your school club (club name, activities, why you enjoy it)."] \
     [--lang zh-Hans|en|ja|ko] \
     [--mode auto|writing] \
     [--concurrency 4] \
     [--render pdf|md|none] \
     [--force]
   ```
   - Completion criterion: process exits with `0` (all items `succeeded`) or `2` (valid JSON emitted on `stdout`, with at least one `skipped` or `failed` item); exit `1` indicates a startup, manifest, file-limit, or missing-credential error reported on `stderr`.

3. **Consume structured JSON, surface reports, and handle non-zero items**
   - Parse `stdout` (or `<out-dir>/batch_result.json`) as UTF-8 JSON.
   - Report the generated Markdown and PDF paths listed in `reports[]` (resolved under `<out-dir>`, including `session_*.md` and `pdf_exports/session_*.pdf`) so the user can open and verify them immediately.
   - On exit `2`, inspect `summary` and each entry in `items[]` where `status` is `"skipped"` or `"failed"`.
   - Re-run the exact command against the same `--out-dir` to retry `"failed"` items while reusing `"succeeded"` checkpoints (`cached: true`), or add `--force` to recompute every item.
   - Completion criterion: every target item is accounted for (`succeeded`, or `skipped`/`failed` surfaced to the caller), exported Markdown/PDF paths are reported when `--out-dir` is used, and any unprompted content-score caveat is noted.

## Manifest Schema (`--manifest`)

Relative `items[].path` values resolve against the manifest file's parent directory.
CLI flags (`--lang`, `--mode`, `--prompt`) override manifest top-level defaults, and non-empty `items[].prompt` overrides the batch default prompt.

```json
{
  "schema_version": 1,
  "feedback_language": "zh-Hans",
  "mode": "writing",
  "default_prompt": "Write a short passage with 3 required points...",
  "items": [
    {
      "item_id": "class1-stu01",
      "path": "scans/01.jpg",
      "student_id": "stu-01",
      "student_name": "Student A",
      "submission_date": "2026-12-18",
      "prompt": null
    }
  ]
}
```

Constraints:
- Supported extensions: `.jpg`, `.jpeg`, `.png`, `.webp`, `.heic`, `.heif` (`0 < size <= 10 MiB` per file).
- `item_id`: unique per batch, matching `^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`.
- `submission_date`: `YYYY-MM-DD` when provided.

## Output JSON Field Map

Top-level keys: `schema_version` (`1`), `generated_at`, `mode`, `feedback_language`, `summary` (`total`, `succeeded`, `cached`, `skipped`, `failed`), `items`, `profiles`, `reports`.

Read per-essay fields from `items[]`:
- `item_id`, `student_id`, `status` (`"succeeded" | "skipped" | "failed"`), `cached` (`bool`), `error` (`{code, message} | null`).
- `result.feedback`: `overall_score` (`0..20`), `dimensions` (`content`, `structure`, `language`, `handwriting`, `0..5` each), `prompt_summary`, `transcription`, `strengths`, `improvements`.
- `result.writing_evidence`: **read `model_essay` here** (`result.feedback` omits `model_essay` in Pydantic JSON dumps), alongside `required_points_covered`, `required_points_total`, `handwriting_legibility`, `grammar_error_fixes`, `spelling_error_fixes`, and `writing_training_focuses`.
- `result.learning_needs`: normalized `LearningNeed[]` entries ready for downstream personalized practice generation.
- `result.category` & `result.classification`: `"grammar_training"` or `"unsupported"` details when `status == "skipped"` under `--mode auto`.

Read per-student aggregates from `profiles[]`:
- Grouped by `student_id:<id>` first, then normalized known `student_name:<name>`, while `unknown` essays stay isolated as `unknown:<item_id>`.
- `profile`: native `StudentLearningProfile` (`student_name`, `feedback_language`, `feedback_items`, `learning_needs`).
