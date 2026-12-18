"""Tests for headless batch essay grading CLI (english_coach.cli)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from english_coach import cli, workflow
from english_coach.schemas import ImageCategory, WritingEvidence

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8"
    "/x8AAwMCAO+aXioAAAAASUVORK5CYII="
)


def _sample_evidence(
    *,
    student_name: str = "unknown",
    submission_date: str = "2026-12-18",
    points_covered: int = 3,
    points_total: int = 3,
    model_essay: str = "Dear Sam, Our robotics club meets every Friday and builds small rovers.",
) -> WritingEvidence:
    return WritingEvidence(
        student_name=student_name,
        submission_date=submission_date,
        prompt_summary="Write about a school club.",
        transcription="I like robotics club. It help me learn coding.",
        model_essay=model_essay,
        required_points_covered=points_covered,
        required_points_total=points_total,
        grammar_errors=["It help me"],
        grammar_error_fixes=[
            {
                "error": "It help me",
                "suggested_fix": "It helps me",
                "explanation": "Use singular verb with 'It'.",
            }
        ],
        spelling_errors=[],
        spelling_error_fixes=[],
        has_clear_structure=True,
        has_conclusion=True,
        handwriting_legibility="clear",
        strengths=["Clear topic sentence."],
        improvements=["Check third-person singular verbs."],
        writing_training_focuses=[],
    )


class BatchCliTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="learnmate-cli-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def _write_image(self, rel_path: str, payload: bytes = PNG) -> Path:
        target = self.root / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        return target

    async def _invoke(
        self,
        argv: list[str],
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
    ) -> tuple[int, str, str]:
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        effective_env = {"GOOGLE_API_KEY": "synthetic-test-key"} if env is None else env
        with mock.patch.dict(os.environ, effective_env, clear=True), \
                mock.patch.object(cli.envs, "load_dotenv_for_agent"):
            code = await cli.run_batch(
                argv,
                cwd=self.root if cwd is None else cwd,
                stdout=out_buf,
                stderr=err_buf,
            )
        return code, out_buf.getvalue(), err_buf.getvalue()

    async def test_manifest_metadata_override_and_external_prompt_injection(self) -> None:
        first = self._write_image("scans/IMG_0001.png")
        second = self._write_image("extra/dir_essay.jpg", PNG + b"extra")
        self._write_image("extra/.hidden.png")
        (self.root / "extra" / "notes.txt").write_text("ignore", encoding="utf-8")

        manifest = self.root / "manifests" / "batch.json"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "feedback_language": "en",
                    "mode": "writing",
                    "default_prompt": "Batch default prompt with 3 points.",
                    "items": [
                        {
                            "item_id": "stu-01-item",
                            "path": "../scans/IMG_0001.png",
                            "student_id": "stu-01",
                            "student_name": "Learner One",
                            "submission_date": "2026-12-01",
                            "prompt": "Item-specific prompt with 3 required points.",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )

        seen_tasks: list[tuple[str, str]] = []

        async def fake_extract(ctx, *, schema, filename, task_description, **kwargs):
            seen_tasks.append((filename, task_description))
            has_external_prompt = "External assignment prompt" in task_description
            return _sample_evidence(
                student_name="OCR Wrong Name",
                submission_date="2025-01-01",
                points_covered=3 if has_external_prompt else 0,
                points_total=3 if has_external_prompt else 0,
            )

        with mock.patch.object(workflow, "_run_extractor", side_effect=fake_extract):
            code, stdout, stderr = await self._invoke(
                ["extra", "--manifest", str(manifest)]
            )

        self.assertEqual(code, 0, stderr)
        payload = json.loads(stdout)
        self.assertEqual(payload["mode"], "writing")
        self.assertEqual(payload["feedback_language"], "en")
        self.assertEqual(payload["summary"], {"total": 2, "succeeded": 2, "cached": 0, "skipped": 0, "failed": 0})

        item0 = payload["items"][0]
        self.assertEqual(item0["item_id"], "stu-01-item")
        self.assertEqual(item0["student_id"], "stu-01")
        self.assertEqual(item0["result"]["student_name"], "Learner One")
        self.assertEqual(item0["result"]["submission_date"], "2026-12-01")
        self.assertEqual(item0["result"]["feedback"]["dimensions"]["content"], 5.0)
        self.assertIn("robotics club", item0["result"]["writing_evidence"]["model_essay"])

        task_by_file = dict(seen_tasks)
        self.assertIn("Item-specific prompt with 3 required points.", task_by_file[first.name])
        self.assertIn("Batch default prompt with 3 points.", task_by_file[second.name])
        self.assertNotIn("Learner One", stderr)

    async def test_auto_vs_writing_mode_and_bounded_concurrency(self) -> None:
        for idx in range(5):
            self._write_image(f"batch/essay_{idx}.png", PNG + bytes([idx]))
        self._write_image("batch/grammar_sheet.png", PNG + b"g")
        self._write_image("batch/blurry.png", PNG + b"u")

        active = 0
        peak_active = 0
        classifier_calls = 0
        grammar_extractor_calls = 0

        async def fake_extract(ctx, *, agent, schema, filename, **kwargs):
            nonlocal active, peak_active, classifier_calls, grammar_extractor_calls
            active += 1
            peak_active = max(peak_active, active)
            try:
                await asyncio.sleep(0.02)
                if schema is ImageCategory:
                    classifier_calls += 1
                    if filename == "grammar_sheet.png":
                        return ImageCategory(category="grammar_training", confidence=0.95, reason="Grammar worksheet")
                    if filename == "blurry.png":
                        return ImageCategory(category="unsupported", confidence=0.9, reason="Blurry photo")
                    return ImageCategory(category="writing", confidence=0.99, reason="Essay")
                if agent is workflow.grammar_training_extractor:
                    grammar_extractor_calls += 1
                return _sample_evidence()
            finally:
                active -= 1

        with mock.patch.object(workflow, "_run_extractor", side_effect=fake_extract):
            code, stdout, _ = await self._invoke(["batch", "--mode", "auto", "--concurrency", "2"])

        self.assertEqual(code, 2)
        self.assertEqual(classifier_calls, 7)
        self.assertEqual(grammar_extractor_calls, 0)
        self.assertLessEqual(peak_active, 2)
        self.assertEqual(peak_active, 2)

        auto_payload = json.loads(stdout)
        self.assertEqual(auto_payload["summary"]["succeeded"], 5)
        self.assertEqual(auto_payload["summary"]["skipped"], 2)
        by_name = {item["result"]["filename"]: item for item in auto_payload["items"]}
        self.assertEqual(by_name["grammar_sheet.png"]["status"], "skipped")
        self.assertEqual(by_name["grammar_sheet.png"]["result"]["category"], "grammar_training")
        self.assertEqual(by_name["grammar_sheet.png"]["error"]["code"], "non_writing_image")
        self.assertEqual(by_name["blurry.png"]["status"], "skipped")
        self.assertEqual(by_name["blurry.png"]["result"]["category"], "unsupported")
        self.assertEqual(by_name["blurry.png"]["error"]["code"], "unsupported_image")

        classifier_calls = 0
        self._write_image("pure/e1.png", PNG + b"1")
        self._write_image("pure/e2.png", PNG + b"2")
        with mock.patch.object(workflow, "_run_extractor", side_effect=fake_extract):
            code2, stdout2, _ = await self._invoke(["pure", "--mode", "writing", "--concurrency", "2"])
        self.assertEqual(code2, 0)
        self.assertEqual(classifier_calls, 0)
        self.assertEqual(json.loads(stdout2)["summary"]["succeeded"], 2)

    async def test_checkpoint_resume_sanitizes_provider_failures_and_supports_force_and_render(self) -> None:
        img1 = self._write_image("inputs/IMG_101.png", PNG + b"a")
        img2 = self._write_image("inputs/IMG_102.png", PNG + b"b")
        out_dir = self.root / "out"

        calls: list[str] = []
        fail_second = True

        async def fake_extract(ctx, *, filename, **kwargs):
            calls.append(filename)
            if fail_second and filename == img2.name:
                raise RuntimeError("private-provider-key-echo-xyz")
            return _sample_evidence(
                student_name="Learner Alpha" if filename == img1.name else "Learner Beta",
                model_essay=f"Model essay for {filename}.",
            )

        def fake_pdf(markdown_path: Path, output_dir: Path) -> Path:
            output_dir.mkdir(parents=True, exist_ok=True)
            pdf_path = output_dir / f"{markdown_path.stem}.pdf"
            pdf_path.write_bytes(b"%PDF-1.4\nsynthetic\n")
            return pdf_path

        with mock.patch.object(workflow, "_run_extractor", side_effect=fake_extract), \
                mock.patch.object(workflow, "export_report_pdf", side_effect=fake_pdf), \
                mock.patch.object(workflow, "open_pdf_in_wps") as open_wps, \
                mock.patch.object(workflow.config, "PROCESS_INPUT_MAX_ATTEMPTS", 1):
            code1, stdout1, stderr1 = await self._invoke(
                [str(img1), str(img2), "--mode", "writing", "--out-dir", str(out_dir)]
            )

        open_wps.assert_not_called()
        self.assertEqual(code1, 2)
        self.assertEqual(calls, [img1.name, img2.name])
        self.assertNotIn("private-provider-key-echo-xyz", stdout1)
        self.assertNotIn("private-provider-key-echo-xyz", stderr1)
        saved1 = (out_dir / "batch_result.json").read_text(encoding="utf-8")
        self.assertNotIn("private-provider-key-echo-xyz", saved1)
        parsed1 = json.loads(stdout1)
        self.assertEqual(parsed1["summary"], {"total": 2, "succeeded": 1, "cached": 0, "skipped": 0, "failed": 1})
        self.assertEqual(parsed1["items"][1]["error"]["code"], "processing_failed")
        self.assertTrue(any(p.endswith(".md") for p in parsed1["reports"]))
        self.assertTrue(any(p.endswith(".pdf") for p in parsed1["reports"]))

        # Second run: img1 is loaded from cache without API call; img2 succeeds; --render md exports only Markdown and preserves cached model_essay.
        calls.clear()
        fail_second = False
        with mock.patch.object(workflow, "_run_extractor", side_effect=fake_extract), \
                mock.patch.object(workflow, "open_pdf_in_wps") as open_wps:
            code2, stdout2, _ = await self._invoke(
                [str(img1), str(img2), "--mode", "writing", "--out-dir", str(out_dir), "--render", "md"]
            )
        open_wps.assert_not_called()
        self.assertEqual(code2, 0)
        self.assertEqual(calls, [img2.name])
        parsed2 = json.loads(stdout2)
        self.assertEqual(parsed2["summary"], {"total": 2, "succeeded": 2, "cached": 1, "skipped": 0, "failed": 0})
        self.assertTrue(parsed2["items"][0]["cached"])
        self.assertFalse(parsed2["items"][1]["cached"])
        self.assertTrue(all(p.endswith(".md") for p in parsed2["reports"]))
        md_reports = [p for p in parsed2["reports"] if p.endswith(".md")]
        self.assertEqual(len(md_reports), 3)
        combined_md = "\n".join((out_dir / rel).read_text(encoding="utf-8") for rel in md_reports)
        self.assertIn("### 1. Learner Alpha", combined_md)
        self.assertIn("### 1. Learner Beta", combined_md)
        self.assertNotIn(f"### 1. {img1.name}", combined_md)
        self.assertIn(f"Model essay for {img1.name}.", combined_md)
        self.assertIn(f"Model essay for {img2.name}.", combined_md)

        # Third run: all items cached -> works without GOOGLE_API_KEY and --render none suppresses report export.
        calls.clear()
        with mock.patch.object(workflow, "_run_extractor", side_effect=AssertionError("Should not call model")), \
                mock.patch.object(workflow, "open_pdf_in_wps") as open_wps:
            code3, stdout3, _ = await self._invoke(
                [str(img1), str(img2), "--mode", "writing", "--out-dir", str(out_dir), "--render", "none"],
                env={},
            )
        open_wps.assert_not_called()
        self.assertEqual(code3, 0)
        parsed3 = json.loads(stdout3)
        self.assertEqual(parsed3["summary"]["cached"], 2)
        self.assertEqual(parsed3["reports"], [])

        # Fourth run: --force bypasses cache, recomputes both items, and exports MD + PDF by default.
        calls.clear()
        with mock.patch.object(workflow, "_run_extractor", side_effect=fake_extract), \
                mock.patch.object(workflow, "export_report_pdf", side_effect=fake_pdf), \
                mock.patch.object(workflow, "open_pdf_in_wps") as open_wps:
            code4, stdout4, _ = await self._invoke(
                [str(img1), str(img2), "--mode", "writing", "--out-dir", str(out_dir), "--force"]
            )
        open_wps.assert_not_called()
        self.assertEqual(code4, 0)
        self.assertEqual(sorted(calls), sorted([img1.name, img2.name]))
        parsed4 = json.loads(stdout4)
        self.assertEqual(parsed4["summary"]["cached"], 0)
        self.assertEqual(len([p for p in parsed4["reports"] if p.endswith(".md")]), 3)
        self.assertEqual(len([p for p in parsed4["reports"] if p.endswith(".pdf")]), 3)

    async def test_profile_isolation_for_unknown_and_same_named_students_and_readonly_inputs(self) -> None:
        p1 = self._write_image("raw/IMG_0001.png", PNG + b"1")
        p2 = self._write_image("raw/IMG_0002.png", PNG + b"2")
        p3 = self._write_image("raw/IMG_0003.png", PNG + b"3")
        p4 = self._write_image("raw/IMG_0004.png", PNG + b"4")
        p5 = self._write_image("raw/IMG_0005.png", PNG + b"5")
        before_hashes = {
            path: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (p1, p2, p3, p4, p5)
        }

        manifest = self.root / "manifest.json"
        manifest.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "mode": "writing",
                    "items": [
                        {"item_id": "unk-1", "path": "raw/IMG_0001.png"},
                        {"item_id": "unk-2", "path": "raw/IMG_0002.png"},
                        {"item_id": "known-a1", "path": "raw/IMG_0003.png", "student_id": "id-1", "student_name": "Alex"},
                        {"item_id": "known-a2", "path": "raw/IMG_0004.png", "student_id": "id-1"},
                        {"item_id": "homonym-a", "path": "raw/IMG_0005.png", "student_id": "id-2", "student_name": "Alex"},
                    ],
                }
            ),
            encoding="utf-8",
        )

        shared_input = self.root / "shared_input"
        shared_reports = self.root / "shared_reports"
        shared_training = self.root / "shared_training"

        async def fake_extract(ctx, **kwargs):
            return _sample_evidence(student_name="unknown")

        with mock.patch.object(workflow, "_run_extractor", side_effect=fake_extract), \
                mock.patch.object(workflow, "WRITING_INPUTS_DIR", shared_input), \
                mock.patch.object(workflow, "REPORTS_DIR", shared_reports), \
                mock.patch.object(workflow, "TRAINING_INPUTS_DIR", shared_training):
            code, stdout, _ = await self._invoke(["--manifest", str(manifest)])

        self.assertEqual(code, 0)
        payload = json.loads(stdout)
        profiles = {entry["profile_key"]: entry for entry in payload["profiles"]}
        self.assertEqual(
            set(profiles),
            {"unknown:unk-1", "unknown:unk-2", "student_id:id-1", "student_id:id-2"},
        )
        self.assertEqual(profiles["student_id:id-1"]["item_ids"], ["known-a1", "known-a2"])
        self.assertEqual(profiles["student_id:id-1"]["profile"]["student_name"], "Alex")
        self.assertEqual(len(profiles["student_id:id-1"]["profile"]["feedback_items"]), 2)
        self.assertEqual(profiles["student_id:id-2"]["item_ids"], ["homonym-a"])
        self.assertEqual(profiles["unknown:unk-1"]["profile"]["student_name"], "unknown")
        self.assertEqual(profiles["unknown:unk-2"]["profile"]["student_name"], "unknown")

        for path, digest in before_hashes.items():
            self.assertTrue(path.is_file())
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), digest)
        self.assertFalse(shared_input.exists())
        self.assertFalse(shared_reports.exists())
        self.assertFalse(shared_training.exists())

    async def test_validation_and_missing_credential_errors_return_exit_code_1(self) -> None:
        img = self._write_image("sample.png")
        bad_manifest = self.root / "bad.json"
        bad_manifest.write_text(
            json.dumps({"schema_version": 1, "items": [{"item_id": "../escape", "path": "sample.png"}]}),
            encoding="utf-8",
        )

        cases = [
            (["--unknown-flag"], {"GOOGLE_API_KEY": "k"}),
            ([], {"GOOGLE_API_KEY": "k"}),
            ([str(img), "--render", "md"], {"GOOGLE_API_KEY": "k"}),
            ([str(img), "--concurrency", "0"], {"GOOGLE_API_KEY": "k"}),
            (["--manifest", str(bad_manifest)], {"GOOGLE_API_KEY": "k"}),
            ([str(img)], {}),
        ]
        for argv, env in cases:
            with self.subTest(argv=argv):
                code, stdout, stderr = await self._invoke(argv, env=env)
                self.assertEqual(code, 1)
                self.assertEqual(stdout, "")
                self.assertIn("error:", stderr)

    def test_module_cli_runs_from_arbitrary_outside_working_directory(self) -> None:
        outside = self.root / "outside_workspace"
        outside.mkdir()
        img = outside / "essay.png"
        img.write_bytes(PNG)

        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in {"GOOGLE_API_KEY", "GEMINI_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI"}
        }
        clean_env["PYTHONPATH"] = str(cli.PROJECT_DIR)
        clean_env["ADK_DISABLE_LOAD_DOTENV"] = "1"

        help_proc = subprocess.run(
            [sys.executable, "-m", "english_coach.cli", "--help"],
            cwd=str(outside),
            env=clean_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(help_proc.returncode, 0, help_proc.stderr)
        self.assertIn("--manifest", help_proc.stdout)

        no_key_proc = subprocess.run(
            [sys.executable, "-m", "english_coach.cli", "essay.png"],
            cwd=str(outside),
            env=clean_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(no_key_proc.returncode, 1)
        self.assertEqual(no_key_proc.stdout, "")
        self.assertIn("Missing GOOGLE_API_KEY", no_key_proc.stderr)

    async def test_loads_dotenv_from_project_dir_regardless_of_cwd(self) -> None:
        fake_project = self.root / "fake_repo"
        (fake_project / "english_coach").mkdir(parents=True)
        (fake_project / ".env").write_text("GOOGLE_API_KEY=dotenv-loaded-key\n", encoding="utf-8")

        outside_cwd = self.root / "other_agent_workspace"
        outside_cwd.mkdir()
        (outside_cwd / "essay.png").write_bytes(PNG)

        out_buf = io.StringIO()
        err_buf = io.StringIO()

        async def fake_extract(ctx, **kwargs):
            self.assertEqual(os.environ.get("GOOGLE_API_KEY"), "dotenv-loaded-key")
            return _sample_evidence()

        cli.envs._get_explicit_env_keys.cache_clear()
        try:
            with mock.patch.dict(os.environ, {}, clear=True), \
                    mock.patch.object(cli, "PROJECT_DIR", fake_project), \
                    mock.patch.object(workflow, "_run_extractor", side_effect=fake_extract):
                code = await cli.run_batch(
                    ["essay.png", "--mode", "writing"],
                    cwd=outside_cwd,
                    stdout=out_buf,
                    stderr=err_buf,
                )
        finally:
            cli.envs._get_explicit_env_keys.cache_clear()

        self.assertEqual(code, 0, err_buf.getvalue())
        parsed = json.loads(out_buf.getvalue())
        self.assertEqual(parsed["summary"]["succeeded"], 1)


if __name__ == "__main__":
    unittest.main()
