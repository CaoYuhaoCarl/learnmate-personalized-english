"""Headless batch essay grading CLI for external agents and automation.

Runs essay grading on explicit image files, directories, or a JSON manifest
without touching shared input/report directories, renaming source images, or
contending for the single-teacher Web store lock.
"""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Literal, TextIO
from uuid import uuid4

from google.adk import Runner, Workflow
from google.adk.cli.utils import envs
from google.adk.sessions import InMemorySessionService
from google.genai import types
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from . import config, utils, workflow
from .constants import PROJECT_DIR
from .schemas import FeedbackLanguage, InputProcessingResult, StudentLearningProfile

SCHEMA_VERSION = 1
MAX_FILE_BYTES = 10 * 1024 * 1024
MIN_CONCURRENCY = 1
MAX_CONCURRENCY = 16
DEFAULT_CONCURRENCY = 4
ITEM_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

BatchMode = Literal["auto", "writing"]
RenderMode = Literal["none", "md", "pdf"]
ItemStatus = Literal["succeeded", "skipped", "failed"]


class CliError(ValueError):
    """Fatal CLI argument, manifest, or environment error (exit code 1)."""


class _CliArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise CliError(message)


class ManifestItemSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    item_id: str | None = None
    path: str
    student_id: str | None = None
    student_name: str | None = None
    submission_date: str | None = None
    prompt: str | None = None


class ManifestSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = 1
    feedback_language: FeedbackLanguage | None = None
    mode: BatchMode | None = None
    default_prompt: str | None = None
    items: list[ManifestItemSpec] = Field(default_factory=list)


@dataclass(frozen=True)
class BatchItem:
    item_id: str
    path: Path
    mime: str
    student_id: str | None
    explicit_student_name: str | None
    explicit_submission_date: str | None
    prompt: str | None
    fingerprint: str


@dataclass(frozen=True)
class BatchPlan:
    mode: BatchMode
    feedback_language: FeedbackLanguage
    concurrency: int
    out_dir: Path | None
    render: RenderMode
    force: bool
    items: list[BatchItem]


def _build_parser() -> _CliArgumentParser:
    parser = _CliArgumentParser(
        prog="python -m english_coach.cli",
        description="Headless batch handwritten essay grading CLI.",
    )
    parser.add_argument(
        "paths",
        nargs="*",
        help="Image file(s) or top-level directory(ies) of essay images.",
    )
    parser.add_argument("--manifest", type=Path, help="Path to UTF-8 JSON batch manifest.")
    parser.add_argument("--prompt", type=str, default=None, help="Default assignment prompt text.")
    parser.add_argument(
        "--lang",
        choices=("zh-Hans", "en", "ja", "ko"),
        default=None,
        help="Feedback language (default: zh-Hans).",
    )
    parser.add_argument(
        "--mode",
        choices=("auto", "writing"),
        default=None,
        help="Routing mode: 'auto' runs classifier guard; 'writing' skips classifier.",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=DEFAULT_CONCURRENCY,
        help=f"Bounded concurrent tasks ({MIN_CONCURRENCY}..{MAX_CONCURRENCY}, default {DEFAULT_CONCURRENCY}).",
    )
    parser.add_argument("--out-dir", type=Path, default=None, help="Isolated directory for checkpoints and outputs.")
    parser.add_argument(
        "--render",
        choices=("none", "md", "pdf"),
        default=None,
        help="Report rendering into --out-dir (default: pdf when --out-dir is set, otherwise none).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Ignore existing succeeded checkpoints in --out-dir.",
    )
    return parser


def _atomic_write_json(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _validate_item_id(item_id: str) -> str:
    cleaned = item_id.strip()
    if not cleaned or cleaned in {".", ".."} or not ITEM_ID_RE.fullmatch(cleaned):
        raise CliError(f"Invalid item_id {item_id!r}: must match {ITEM_ID_RE.pattern}.")
    return cleaned


def _compute_fingerprint(
    image_bytes: bytes,
    *,
    mode: BatchMode,
    feedback_language: FeedbackLanguage,
    prompt: str | None,
    student_id: str | None,
    explicit_student_name: str | None,
    explicit_submission_date: str | None,
) -> str:
    meta = json.dumps(
        {
            "schema_version": SCHEMA_VERSION,
            "mode": mode,
            "feedback_language": feedback_language,
            "prompt": prompt or "",
            "student_id": student_id,
            "student_name": explicit_student_name or "",
            "submission_date": explicit_submission_date or "",
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    digest = hashlib.sha256()
    digest.update(image_bytes)
    digest.update(b"\0")
    digest.update(meta)
    return digest.hexdigest()


def _load_manifest(manifest_path: Path) -> tuple[Path, ManifestSpec]:
    if not manifest_path.is_file():
        raise CliError(f"Manifest file not found: {manifest_path}")
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CliError(f"Invalid manifest JSON: {exc}") from exc
    try:
        spec = ManifestSpec.model_validate(raw)
    except ValidationError as exc:
        raise CliError(f"Manifest schema validation failed: {exc.errors()[0]['msg']}") from exc
    return manifest_path.resolve().parent, spec


def _prepare_file(
    raw_path: Path,
    *,
    item_id: str,
    student_id: str | None,
    student_name: str | None,
    submission_date: str | None,
    prompt: str | None,
    mode: BatchMode,
    feedback_language: FeedbackLanguage,
) -> BatchItem:
    if not raw_path.exists() or not raw_path.is_file():
        raise CliError(f"Input image does not exist or is not a regular file: {raw_path}")
    resolved = raw_path.resolve()
    mime = config.MIME_BY_SUFFIX.get(resolved.suffix.lower())
    if mime is None:
        supported = ", ".join(sorted(config.MIME_BY_SUFFIX))
        raise CliError(f"Unsupported image extension for {resolved.name} (supported: {supported}).")
    size = resolved.stat().st_size
    if size <= 0:
        raise CliError(f"Input image is empty: {resolved.name}")
    if size > MAX_FILE_BYTES:
        raise CliError(f"Input image exceeds 10 MiB limit: {resolved.name}")

    cleaned_student_id = (student_id or "").strip() or None
    cleaned_student_name = (
        student_name.strip() if utils.known_name(student_name) and student_name is not None else None
    )
    cleaned_date: str | None = None
    if submission_date is not None and submission_date.strip():
        cleaned_date = utils.normalize_submission_date(submission_date)
        if not cleaned_date:
            raise CliError(f"Invalid submission_date for item {item_id!r}: expected YYYY-MM-DD.")
    cleaned_prompt = (prompt or "").strip() or None

    image_bytes = resolved.read_bytes()
    if len(image_bytes) > MAX_FILE_BYTES or not image_bytes:
        raise CliError(f"Input image size out of bounds: {resolved.name}")
    fingerprint = _compute_fingerprint(
        image_bytes,
        mode=mode,
        feedback_language=feedback_language,
        prompt=cleaned_prompt,
        student_id=cleaned_student_id,
        explicit_student_name=cleaned_student_name,
        explicit_submission_date=cleaned_date,
    )
    return BatchItem(
        item_id=item_id,
        path=resolved,
        mime=mime,
        student_id=cleaned_student_id,
        explicit_student_name=cleaned_student_name,
        explicit_submission_date=cleaned_date,
        prompt=cleaned_prompt,
        fingerprint=fingerprint,
    )


def _resolve_plan(args: argparse.Namespace, *, cwd: Path) -> BatchPlan:
    if not (MIN_CONCURRENCY <= args.concurrency <= MAX_CONCURRENCY):
        raise CliError(f"--concurrency must be between {MIN_CONCURRENCY} and {MAX_CONCURRENCY}.")
    if args.render in {"md", "pdf"} and args.out_dir is None:
        raise CliError("--render md|pdf requires --out-dir.")

    manifest_dir: Path | None = None
    manifest_spec: ManifestSpec | None = None
    if args.manifest is not None:
        manifest_path = args.manifest if args.manifest.is_absolute() else (cwd / args.manifest)
        manifest_dir, manifest_spec = _load_manifest(manifest_path)

    feedback_language: FeedbackLanguage = (
        args.lang
        or (manifest_spec.feedback_language if manifest_spec else None)
        or config.DEFAULT_FEEDBACK_LANGUAGE
    )
    mode: BatchMode = (
        args.mode
        or (manifest_spec.mode if manifest_spec else None)
        or "auto"
    )
    default_prompt = (
        args.prompt
        if args.prompt is not None
        else (manifest_spec.default_prompt if manifest_spec else None)
    )
    out_dir = (args.out_dir if args.out_dir.is_absolute() else (cwd / args.out_dir)).resolve() if args.out_dir else None
    render: RenderMode = (
        args.render if args.render is not None else ("pdf" if out_dir is not None else "none")
    )

    items: list[BatchItem] = []
    seen_ids: set[str] = set()
    auto_index = 1

    def next_auto_id(resolved_path: Path) -> str:
        nonlocal auto_index
        while True:
            short_hash = hashlib.sha256(str(resolved_path).encode("utf-8")).hexdigest()[:8]
            candidate = f"item-{auto_index:04d}-{short_hash}"
            auto_index += 1
            if candidate not in seen_ids:
                return candidate

    if manifest_spec is not None and manifest_dir is not None:
        for entry in manifest_spec.items:
            raw_path = Path(entry.path)
            target = raw_path if raw_path.is_absolute() else (manifest_dir / raw_path)
            item_id = (
                _validate_item_id(entry.item_id)
                if entry.item_id is not None
                else next_auto_id(target.resolve() if target.exists() else target)
            )
            if item_id in seen_ids:
                raise CliError(f"Duplicate item_id in batch: {item_id!r}")
            seen_ids.add(item_id)
            effective_prompt = entry.prompt if (entry.prompt and entry.prompt.strip()) else default_prompt
            items.append(
                _prepare_file(
                    target,
                    item_id=item_id,
                    student_id=entry.student_id,
                    student_name=entry.student_name,
                    submission_date=entry.submission_date,
                    prompt=effective_prompt,
                    mode=mode,
                    feedback_language=feedback_language,
                )
            )

    for raw_arg in args.paths:
        arg_path = Path(raw_arg)
        target = arg_path if arg_path.is_absolute() else (cwd / arg_path)
        if not target.exists():
            raise CliError(f"Input path does not exist: {raw_arg}")
        if target.is_dir():
            for child in sorted(target.iterdir(), key=lambda p: p.name):
                if child.name.startswith(".") or not child.is_file():
                    continue
                if child.suffix.lower() not in config.MIME_BY_SUFFIX:
                    continue
                item_id = next_auto_id(child.resolve())
                seen_ids.add(item_id)
                items.append(
                    _prepare_file(
                        child,
                        item_id=item_id,
                        student_id=None,
                        student_name=None,
                        submission_date=None,
                        prompt=default_prompt,
                        mode=mode,
                        feedback_language=feedback_language,
                    )
                )
        else:
            item_id = next_auto_id(target.resolve())
            seen_ids.add(item_id)
            items.append(
                _prepare_file(
                    target,
                    item_id=item_id,
                    student_id=None,
                    student_name=None,
                    submission_date=None,
                    prompt=default_prompt,
                    mode=mode,
                    feedback_language=feedback_language,
                )
            )

    if not items:
        raise CliError("No supported input images found.")

    return BatchPlan(
        mode=mode,
        feedback_language=feedback_language,
        concurrency=args.concurrency,
        out_dir=out_dir,
        render=render,
        force=bool(args.force),
        items=items,
    )


def _rehydrate_result(raw_result: dict[str, object]) -> InputProcessingResult:
    result = InputProcessingResult.model_validate(raw_result)
    if (
        result.feedback is not None
        and not result.feedback.model_essay
        and result.writing_evidence is not None
        and result.writing_evidence.model_essay
    ):
        result = result.model_copy(
            update={
                "feedback": result.feedback.model_copy(
                    update={"model_essay": result.writing_evidence.model_essay}
                )
            }
        )
    return result


def _load_cached_item(
    out_dir: Path,
    item: BatchItem,
) -> tuple[dict[str, object], InputProcessingResult] | None:
    # shortcut: per-item JSON checkpoints without cross-process locking, add flock/sqlite if concurrent processes share --out-dir
    checkpoint_path = out_dir / "items" / f"{item.item_id}.json"
    if not checkpoint_path.is_file():
        return None
    try:
        payload = json.loads(checkpoint_path.read_text(encoding="utf-8"))
        if (
            not isinstance(payload, dict)
            or payload.get("schema_version") != SCHEMA_VERSION
            or payload.get("fingerprint") != item.fingerprint
        ):
            return None
        saved_item = payload.get("item")
        if not isinstance(saved_item, dict) or saved_item.get("status") != "succeeded":
            return None
        raw_result = saved_item.get("result")
        if not isinstance(raw_result, dict):
            return None
        hydrated = _rehydrate_result(raw_result)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValidationError):
        return None
    if hydrated.feedback is None:
        return None
    cached_record = {
        "item_id": item.item_id,
        "student_id": item.student_id,
        "status": "succeeded",
        "cached": True,
        "error": None,
        "result": hydrated.model_dump(mode="json"),
    }
    return cached_record, hydrated


def _classify_item_outcome(
    item: BatchItem,
    result: InputProcessingResult,
) -> tuple[dict[str, object], InputProcessingResult]:
    if result.feedback is not None:
        status: ItemStatus = "succeeded"
        error: dict[str, str] | None = None
        clean_result = result
    elif (result.skipped_reason or "").startswith("Processing failed after "):
        status = "failed"
        error = {
            "code": "processing_failed",
            "message": "Image processing failed after retry attempts.",
        }
        clean_result = result.model_copy(
            update={"skipped_reason": "Processing failed after retry attempts."}
        )
    else:
        status = "skipped"
        if result.category == "grammar_training":
            error = {
                "code": "non_writing_image",
                "message": "Skipped non-writing worksheet image.",
            }
        else:
            error = {
                "code": "unsupported_image",
                "message": "Image was not recognized as a supported writing submission.",
            }
        clean_result = result

    record: dict[str, object] = {
        "item_id": item.item_id,
        "student_id": item.student_id,
        "status": status,
        "cached": False,
        "error": error,
        "result": clean_result.model_dump(mode="json"),
    }
    return record, clean_result


def _save_checkpoint(out_dir: Path, item: BatchItem, record: dict[str, object]) -> None:
    checkpoint_path = out_dir / "items" / f"{item.item_id}.json"
    _atomic_write_json(
        checkpoint_path,
        {
            "schema_version": SCHEMA_VERSION,
            "fingerprint": item.fingerprint,
            "item": record,
        },
    )


def _has_model_credentials() -> bool:
    return bool(
        os.environ.get("GOOGLE_API_KEY")
        or os.environ.get("GEMINI_API_KEY")
        or os.environ.get("GOOGLE_GENAI_USE_VERTEXAI")
    )


async def _run_uncached_items(
    plan: BatchPlan,
    uncached: list[BatchItem],
    *,
    completed_offset: int,
    total_count: int,
    stderr: TextIO,
) -> list[tuple[dict[str, object], InputProcessingResult]]:
    node_inputs = [
        {
            "item_id": item.item_id,
            "path": str(item.path),
            "filename": item.path.name,
            "mime": item.mime,
            "feedback_language": plan.feedback_language,
            "mode": plan.mode,
            "essay_only": True,
            "prompt": item.prompt or "",
            "student_name": item.explicit_student_name or "",
            "submission_date": item.explicit_submission_date or "",
            "max_concurrency": plan.concurrency,
        }
        for item in uncached
    ]

    path_counts: dict[str, int] = {}
    for item in uncached:
        key = str(item.path)
        path_counts[key] = path_counts.get(key, 0) + 1
    unique_by_path = {
        str(item.path): item for item in uncached if path_counts[str(item.path)] == 1
    }

    streamed_ids: set[str] = set()
    progress_count = completed_offset
    ordered_results: list[InputProcessingResult] = []

    def supply_inputs(node_input: object) -> list[dict[str, object]]:
        return node_inputs

    def collect_results(node_input: list[InputProcessingResult]) -> dict[str, int]:
        ordered_results.extend(InputProcessingResult.model_validate(entry) for entry in node_input)
        return {"completed": len(ordered_results)}

    batch_workflow = Workflow(
        name="batch_essay_cli",
        edges=[("START", supply_inputs, workflow.orchestrate, collect_results)],
    )
    session_service = InMemorySessionService()
    session_id = uuid4().hex
    await session_service.create_session(
        app_name="english_coach_cli",
        user_id="batch_cli",
        session_id=session_id,
    )
    runner = Runner(
        node=batch_workflow,
        app_name="english_coach_cli",
        session_service=session_service,
    )
    try:
        async for event in runner.run_async(
            user_id="batch_cli",
            session_id=session_id,
            new_message=types.Content(role="user", parts=[types.Part(text="Run batch essay grading.")]),
        ):
            if event.node_info.name == "process_one_input" and event.output is not None:
                partial = InputProcessingResult.model_validate(event.output)
                matched = unique_by_path.get(partial.source_path)
                if matched is not None and matched.item_id not in streamed_ids:
                    streamed_ids.add(matched.item_id)
                    progress_count += 1
                    record, _ = _classify_item_outcome(matched, partial)
                    if plan.out_dir is not None:
                        _save_checkpoint(plan.out_dir, matched, record)
                    print(
                        f"[{progress_count}/{total_count}] {matched.item_id} status={record['status']} cached=false",
                        file=stderr,
                    )
    finally:
        await runner.close()

    if len(ordered_results) != len(uncached):
        raise RuntimeError("Batch workflow exited without returning all item results.")

    outcomes: list[tuple[dict[str, object], InputProcessingResult]] = []
    for item, result in zip(uncached, ordered_results, strict=True):
        record, clean_result = _classify_item_outcome(item, result)
        if item.item_id not in streamed_ids:
            progress_count += 1
            if plan.out_dir is not None:
                _save_checkpoint(plan.out_dir, item, record)
            print(
                f"[{progress_count}/{total_count}] {item.item_id} status={record['status']} cached=false",
                file=stderr,
            )
        outcomes.append((record, clean_result))
    return outcomes


def _normalize_result_student(
    result: InputProcessingResult,
    student_name: str,
) -> InputProcessingResult:
    feedback = (
        result.feedback.model_copy(update={"student_name": student_name})
        if result.feedback is not None
        else None
    )
    needs = [need.model_copy(update={"student_name": student_name}) for need in result.learning_needs]
    return result.model_copy(
        update={
            "student_name": student_name,
            "feedback": feedback,
            "learning_needs": needs,
        }
    )


def _build_profiles(
    entries: list[tuple[BatchItem, dict[str, object], InputProcessingResult]],
) -> tuple[list[dict[str, object]], list[StudentLearningProfile]]:
    buckets: dict[str, list[tuple[BatchItem, InputProcessingResult]]] = {}
    for item, record, result in entries:
        if record["status"] != "succeeded":
            continue
        if item.student_id:
            key = f"student_id:{item.student_id}"
        elif utils.known_name(result.student_name):
            norm_name = " ".join(result.student_name.strip().split()).casefold()
            key = f"student_name:{norm_name}"
        else:
            key = f"unknown:{item.item_id}"
        buckets.setdefault(key, []).append((item, result))

    serialized_profiles: list[dict[str, object]] = []
    profile_models: list[StudentLearningProfile] = []
    for key, group in buckets.items():
        known_names = [res.student_name.strip() for _, res in group if utils.known_name(res.student_name)]
        display_name = known_names[0] if known_names else "unknown"
        normalized_results = [_normalize_result_student(res, display_name) for _, res in group]
        built = workflow.build_student_profiles(normalized_results, infer_unknown_student=False)
        if not built:
            continue
        profile_model = built[0]
        profile_models.append(profile_model)
        serialized_profiles.append(
            {
                "profile_key": key,
                "student_id": group[0][0].student_id,
                "item_ids": [itm.item_id for itm, _ in group],
                "profile": profile_model.model_dump(mode="json"),
            }
        )
    return serialized_profiles, profile_models


def _render_reports(
    out_dir: Path,
    render: RenderMode,
    profile_models: list[StudentLearningProfile],
) -> list[str]:
    if render == "none" or not profile_models:
        return []
    reports_dir = out_dir / "reports"
    training_dir = out_dir / "training_inputs"
    pdfs_dir = reports_dir / "pdf_exports"
    before = {path for path in reports_dir.rglob("*") if path.is_file()} if reports_dir.exists() else set()
    for _ in workflow.write_report(
        profile_models,
        reports_dir=reports_dir,
        training_inputs_dir=training_dir,
        pdf_exports_dir=pdfs_dir,
        open_in_wps=False,
        export_pdf=(render == "pdf"),
    ):
        pass
    after = {path for path in reports_dir.rglob("*") if path.is_file()} if reports_dir.exists() else set()
    created = sorted(
        str(path.relative_to(out_dir))
        for path in (after - before)
        if path.suffix.lower() in {".md", ".pdf"}
    )
    return created


async def run_batch(
    argv: list[str] | None = None,
    *,
    cwd: Path | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    out_stream = sys.stdout if stdout is None else stdout
    err_stream = sys.stderr if stderr is None else stderr
    working_dir = (Path.cwd() if cwd is None else cwd).resolve()

    envs.load_dotenv_for_agent("english_coach", str(PROJECT_DIR))

    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
        plan = _resolve_plan(args, cwd=working_dir)
    except SystemExit as exc:
        return int(exc.code or 0)
    except CliError as exc:
        print(f"error: {exc}", file=err_stream)
        return 1

    total = len(plan.items)
    cached_by_id: dict[str, tuple[dict[str, object], InputProcessingResult]] = {}
    uncached: list[BatchItem] = []

    for item in plan.items:
        cached = (
            _load_cached_item(plan.out_dir, item)
            if (plan.out_dir is not None and not plan.force)
            else None
        )
        if cached is not None:
            cached_by_id[item.item_id] = cached
        else:
            uncached.append(item)

    if uncached and not _has_model_credentials():
        print(
            "error: Missing GOOGLE_API_KEY (configure LearnMate .env or environment).",
            file=err_stream,
        )
        return 1

    for idx, item in enumerate(plan.items, start=1):
        if item.item_id in cached_by_id:
            print(
                f"[{idx}/{total}] {item.item_id} status=succeeded cached=true",
                file=err_stream,
            )

    fresh_by_id: dict[str, tuple[dict[str, object], InputProcessingResult]] = {}
    if uncached:
        try:
            fresh_outcomes = await _run_uncached_items(
                plan,
                uncached,
                completed_offset=len(cached_by_id),
                total_count=total,
                stderr=err_stream,
            )
        except Exception as exc:
            print(f"error: Batch execution failed ({type(exc).__name__}).", file=err_stream)
            return 1
        for item, outcome in zip(uncached, fresh_outcomes, strict=True):
            fresh_by_id[item.item_id] = outcome

    ordered_entries: list[tuple[BatchItem, dict[str, object], InputProcessingResult]] = []
    for item in plan.items:
        record, hydrated = cached_by_id.get(item.item_id) or fresh_by_id[item.item_id]
        ordered_entries.append((item, record, hydrated))

    serialized_profiles, profile_models = _build_profiles(ordered_entries)
    reports = (
        _render_reports(plan.out_dir, plan.render, profile_models)
        if plan.out_dir is not None
        else []
    )

    succeeded_count = sum(1 for _, rec, _ in ordered_entries if rec["status"] == "succeeded")
    cached_count = sum(1 for _, rec, _ in ordered_entries if rec["cached"] is True)
    skipped_count = sum(1 for _, rec, _ in ordered_entries if rec["status"] == "skipped")
    failed_count = sum(1 for _, rec, _ in ordered_entries if rec["status"] == "failed")

    payload: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "mode": plan.mode,
        "feedback_language": plan.feedback_language,
        "summary": {
            "total": total,
            "succeeded": succeeded_count,
            "cached": cached_count,
            "skipped": skipped_count,
            "failed": failed_count,
        },
        "items": [rec for _, rec, _ in ordered_entries],
        "profiles": serialized_profiles,
        "reports": reports,
    }

    if plan.out_dir is not None:
        _atomic_write_json(plan.out_dir / "batch_result.json", payload)

    out_stream.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    out_stream.flush()
    return 0 if succeeded_count == total else 2


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(run_batch(argv))


if __name__ == "__main__":
    raise SystemExit(main())
