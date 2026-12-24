from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import timedelta
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import MagicMock, patch


SCRIPT_DIR = Path(__file__).resolve().parents[1] / "skills" / "hancom-visual-qa-accelerator" / "scripts"
sys.path.insert(0, str(SCRIPT_DIR))

import hancom_qa_orchestrator as orchestrator  # noqa: E402
import prepare_visual_qa_queue as queue_v1  # noqa: E402
import start_hancom_visual_qa as opener_v1  # noqa: E402
import visual_qa_receipts as receipts_v1  # noqa: E402


class OrchestratorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.document = self.root / "document.hwpx"
        self.document.write_bytes(b"stable-hwpx")
        self.plan = self.root / "document.plan.json"
        self.plan.write_text(json.dumps({"title": "test"}), encoding="utf-8")
        self.manifest = self.root / "jobs.json"
        self.manifest.write_text(
            json.dumps(
                {
                    "schemaVersion": "hancom.visual_qa_jobs.v1",
                    "documents": [
                        {
                            "label": "safe-label",
                            "path": self.document.name,
                            "planPath": self.plan.name,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        self.state_path = self.root / "batch-state.json"
        self.receipts = self.root / "receipts.json"

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _enqueue(self, **kwargs):
        return orchestrator.enqueue(self.manifest, self.state_path, **kwargs)

    def _add_second_document(self) -> tuple[Path, Path]:
        second_document = self.root / "second.hwpx"
        second_document.write_bytes(b"stable-hwpx-second")
        second_plan = self.root / "second.plan.json"
        second_plan.write_text(json.dumps({"title": "second"}), encoding="utf-8")
        manifest = json.loads(self.manifest.read_text(encoding="utf-8"))
        manifest["documents"].append(
            {
                "label": "second-label",
                "path": second_document.name,
                "planPath": second_plan.name,
            }
        )
        self.manifest.write_text(json.dumps(manifest), encoding="utf-8")
        return second_document, second_plan

    def _write_lease(self, state: dict, *, owner: str = "owner", stale: bool = False) -> None:
        heartbeat = "2020-01-01T00:00:00+00:00" if stale else orchestrator.utc_now()
        orchestrator.atomic_write_json(
            orchestrator.burst_lock_path(self.state_path),
            {
                "ownerNonce": owner,
                "batchNonce": state["batchNonce"],
                "heartbeatAt": heartbeat,
                "createdAt": heartbeat,
                "lastCommand": "test",
                "pid": os.getpid(),
            },
        )

    def _queue_report(self, state: dict, *, environment: str | None = None, inherited: bool = False):
        document = state["documents"][0]
        gate = {
            "label": document["label"],
            "path": document["path"],
            "expectedWindowTitlePrefix": self.document.name,
            "file": {"sha256": document["documentSha256"]},
            "planValidation": {"sha256": document["planSha256"]},
            "eligibleForVisualQa": True,
            "failureCodes": [],
            "visualStatus": "inherited_pass" if inherited else "pending",
            "receiptKey": orchestrator.canonical_json_sha256(
                {
                    "fileSha256": document["documentSha256"],
                    "planSha256": document["planSha256"],
                    "pythonHwpxVersion": "2.24.0",
                    "gateScriptSha256": "A" * 64,
                    "environmentFingerprint": environment or "not-supplied",
                    "reviewScope": state["reviewScope"],
                }
            ),
            "receiptKeyFields": {
                "fileSha256": document["documentSha256"],
                "planSha256": document["planSha256"],
                "pythonHwpxVersion": "2.24.0",
                "gateScriptSha256": "A" * 64,
                "environmentFingerprint": environment or "not-supplied",
                "reviewScope": state["reviewScope"],
            },
            "receiptEvaluation": {"status": "miss", "reason": "NO_MATCHING_RECEIPT"},
        }
        if inherited:
            gate["receipt"] = {"receiptId": "receipt-1"}
        return {
            "schemaVersion": "hancom.visual_qa_queue.v1",
            "generatedAt": "2026-07-22T00:00:00+00:00",
            "pythonHwpxVersion": "2.24.0",
            "gateScriptSha256": "A" * 64,
            "environmentFingerprint": environment or "not-supplied",
            "summary": {"cached": 1 if inherited else 0},
            "documents": [gate],
        }

    def test_enqueue_idempotent_and_key_conflict(self) -> None:
        first = self._enqueue()
        second = self._enqueue()
        self.assertEqual(first["batchId"], second["batchId"])
        with self.assertRaises(orchestrator.OrchestratorError):
            self._enqueue(submission=True)

    def test_prepare_rejects_manifest_document_and_plan_tocou(self) -> None:
        self._enqueue()
        self.manifest.write_text(self.manifest.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        with self.assertRaisesRegex(orchestrator.OrchestratorError, "MANIFEST_TOCTOU"):
            orchestrator.prepare(self.state_path)

        self.manifest.write_text(
            json.dumps(
                {
                    "schemaVersion": "hancom.visual_qa_jobs.v1",
                    "documents": [{"path": self.document.name, "planPath": self.plan.name}],
                }
            ),
            encoding="utf-8",
        )
        self.state_path.unlink()
        self._enqueue()
        self.document.write_bytes(b"changed")
        with self.assertRaisesRegex(orchestrator.OrchestratorError, "DOCUMENT_TOCTOU"):
            orchestrator.prepare(self.state_path)

    def test_prepare_rejects_plan_tocou(self) -> None:
        self._enqueue()
        self.plan.write_text(json.dumps({"title": "changed"}), encoding="utf-8")
        with self.assertRaisesRegex(orchestrator.OrchestratorError, "PLAN_TOCTOU"):
            orchestrator.prepare(self.state_path)

    def test_prepare_rejects_parallel_state_lock(self) -> None:
        self._enqueue()
        with orchestrator.exclusive_state_lock(self.state_path, "holder"):
            with self.assertRaisesRegex(orchestrator.OrchestratorError, "STATE_LOCK_EXISTS"):
                orchestrator.prepare(self.state_path)

    def test_orphan_state_lock_sidecar_is_reusable(self) -> None:
        self._enqueue()
        lock = orchestrator.state_lock_path(self.state_path)
        lock.write_text('{"pid": 999999, "createdAt": "2020-01-01T00:00:00Z"}', encoding="utf-8")
        with patch.object(
            orchestrator,
            "_run_queue",
            return_value=self._queue_report(orchestrator.load_state(self.state_path)),
        ):
            result = orchestrator.prepare(self.state_path)
        self.assertTrue(result["ok"])

    def test_prepare_cannot_bypass_explicit_recover(self) -> None:
        self._enqueue()
        state = orchestrator.load_state(self.state_path)
        state["documents"][0]["state"] = "RECOVERY_REQUIRED"
        state["status"] = "RECOVERY_REQUIRED"
        state["burst"]["ownerNonce"] = "owner"
        state["burst"]["batchNonce"] = state["batchNonce"]
        orchestrator.atomic_write_json(self.state_path, state)
        self._write_lease(state)
        with self.assertRaisesRegex(orchestrator.OrchestratorError, "RECOVER_REQUIRED"):
            orchestrator.prepare(self.state_path)

    def test_phase_a_candidate_is_not_cache_hit(self) -> None:
        state = orchestrator.load_state(self.state_path) if self.state_path.exists() else None
        candidate_fields = {
            "fileSha256": orchestrator.file_sha256(self.document),
            "planSha256": orchestrator.canonical_json_sha256({"title": "test"}),
            "pythonHwpxVersion": "2.24.0",
            "gateScriptSha256": "A" * 64,
            "environmentFingerprint": "B" * 64,
            "reviewScope": orchestrator.DEFAULT_REVIEW_SCOPE,
        }
        self.receipts.write_text(
            json.dumps(
                {
                    "schemaVersion": orchestrator.RECEIPT_SCHEMA,
                    "receipts": [
                        {
                            "receiptId": "candidate-1",
                            "key": orchestrator.canonical_json_sha256(candidate_fields),
                            "keyFields": candidate_fields,
                            "visualStatus": "pass",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        self._enqueue(receipt_store=self.receipts, allow_receipt_inheritance=True)
        state = orchestrator.load_state(self.state_path)
        queue = self._queue_report(state)
        with patch.object(orchestrator, "_run_queue", return_value=queue):
            orchestrator.prepare(self.state_path)
        state = orchestrator.load_state(self.state_path)
        self.assertEqual(state["documents"][0]["state"], "CACHE_CANDIDATE")
        self.assertEqual(state["documents"][0]["cacheCandidate"]["status"], "candidate")

    def test_submission_forces_zero_cached(self) -> None:
        self._enqueue(submission=True, receipt_store=self.receipts)
        state = orchestrator.load_state(self.state_path)
        state["status"] = "VISUAL_QUEUED"
        state["documents"][0]["state"] = "VISUAL_QUEUED"
        orchestrator.atomic_write_json(self.state_path, state)
        queue = self._queue_report(state, environment="C" * 64, inherited=True)
        queue["summary"]["cached"] = 1
        with patch.object(orchestrator, "_run_queue", return_value=queue), patch.object(
            orchestrator, "_environment_fingerprint", return_value={"ok": True, "fingerprint": "C" * 64}
        ):
            with self.assertRaisesRegex(orchestrator.OrchestratorError, "SUBMISSION_CACHE_NONZERO"):
                orchestrator.burst_start(self.state_path)
        self.assertEqual(orchestrator.load_state(self.state_path)["status"], "RECOVERY_REQUIRED")

    def test_submission_rejects_per_document_inheritance_even_when_summary_is_zero(self) -> None:
        self._enqueue(submission=True, receipt_store=self.receipts)
        state = orchestrator.load_state(self.state_path)
        state["status"] = "VISUAL_QUEUED"
        state["documents"][0]["state"] = "VISUAL_QUEUED"
        orchestrator.atomic_write_json(self.state_path, state)
        queue = self._queue_report(state, environment="C" * 64, inherited=True)
        queue["summary"]["cached"] = 0
        with patch.object(orchestrator, "_run_queue", return_value=queue), patch.object(
            orchestrator, "_environment_fingerprint", return_value={"ok": True, "fingerprint": "C" * 64}
        ):
            with self.assertRaisesRegex(orchestrator.OrchestratorError, "SUBMISSION_CACHE_NONZERO"):
                orchestrator.burst_start(self.state_path)
        self.assertEqual(orchestrator.load_state(self.state_path)["status"], "RECOVERY_REQUIRED")

    def test_load_rejects_tampered_submission_inheritance_and_idempotency(self) -> None:
        self._enqueue(submission=True, receipt_store=self.receipts)
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        state["allowReceiptInheritance"] = True
        orchestrator.atomic_write_json(self.state_path, state)
        with self.assertRaisesRegex(
            orchestrator.OrchestratorError,
            "SUBMISSION_RECEIPT_INHERITANCE_FORBIDDEN",
        ):
            orchestrator.load_state(self.state_path)

        state["allowReceiptInheritance"] = False
        state["idempotencyKey"] = "0" * 64
        orchestrator.atomic_write_json(self.state_path, state)
        with self.assertRaisesRegex(
            orchestrator.OrchestratorError,
            "STATE_IDEMPOTENCY_KEY_MISMATCH",
        ):
            orchestrator.load_state(self.state_path)

    def test_burst_review_rechecks_pinned_inputs_before_observation(self) -> None:
        self._enqueue()
        state = orchestrator.load_state(self.state_path)
        state["documents"][0]["state"] = "REVIEW_PENDING"
        state["documents"][0]["reviewDraft"] = orchestrator.build_review_draft(
            state["documents"][0], "E" * 64, "document.hwpx"
        )
        state["burst"].update(
            {
                "ownerNonce": "owner",
                "batchNonce": state["batchNonce"],
                "currentDocument": state["documents"][0]["path"],
            }
        )
        orchestrator.atomic_write_json(self.state_path, state)
        self._write_lease(state)
        self.manifest.write_text(
            self.manifest.read_text(encoding="utf-8") + "\n",
            encoding="utf-8",
        )
        with self.assertRaisesRegex(orchestrator.OrchestratorError, "MANIFEST_TOCTOU"):
            orchestrator.burst_review(self.state_path, "owner", "fail")

    def test_review_draft_observations_start_null(self) -> None:
        state = self._enqueue()
        draft = orchestrator.build_review_draft(
            orchestrator.load_state(self.state_path)["documents"][0], "D" * 64, "document.hwpx"
        )
        self.assertIsNone(draft["visualStatus"])
        self.assertIsNone(draft["windowTitleMatched"])
        self.assertEqual(draft["pageViewsChecked"], [])
        self.assertEqual(draft["evidencePaths"], [])

    def test_pass_requires_title_page_and_evidence(self) -> None:
        self._enqueue()
        state = orchestrator.load_state(self.state_path)
        state["burst"]["ownerNonce"] = "owner"
        state["burst"]["batchNonce"] = state["batchNonce"]
        state["burst"]["currentDocument"] = state["documents"][0]["path"]
        state["documents"][0]["state"] = "REVIEW_PENDING"
        state["documents"][0]["reviewDraft"] = orchestrator.build_review_draft(
            state["documents"][0], "E" * 64, "document.hwpx"
        )
        orchestrator.atomic_write_json(self.state_path, state)
        lease = {
            "ownerNonce": "owner",
            "batchNonce": state["batchNonce"],
            "heartbeatAt": orchestrator.utc_now(),
            "createdAt": orchestrator.utc_now(),
            "lastCommand": "test",
            "pid": os.getpid(),
        }
        orchestrator.atomic_write_json(orchestrator.burst_lock_path(self.state_path), lease)
        with self.assertRaisesRegex(orchestrator.OrchestratorError, "PASS_REVIEW_REQUIRES_PAGE_VIEW"):
            orchestrator.burst_review(self.state_path, "owner", "pass", window_title_matched=True)

    def test_atomic_write_failure_keeps_previous_state(self) -> None:
        self.state_path.write_text('{"old": true}\n', encoding="utf-8")
        with patch.object(orchestrator.os, "replace", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                orchestrator.atomic_write_json(self.state_path, {"new": True})
        self.assertEqual(json.loads(self.state_path.read_text(encoding="utf-8"))["old"], True)

    def test_recover_resets_partial_review_without_cleaning_any_pid(self) -> None:
        self._enqueue()
        state = orchestrator.load_state(self.state_path)
        document = state["documents"][0]
        document["state"] = "REVIEW_PENDING"
        document["gateResult"] = {"ok": True}
        document["openerResult"] = {"launchProcessId": 321}
        document["reviewDraft"] = {
            **orchestrator.build_review_draft(document, "D" * 64, "document.hwpx"),
            "visualStatus": "pass",
            "evidencePaths": [str(self.root / "partial.png")],
        }
        document["receiptId"] = "partial"
        state["status"] = "RECOVERY_REQUIRED"
        state["burst"]["ownerNonce"] = "owner"
        state["burst"]["batchNonce"] = state["batchNonce"]
        state["burst"]["currentDocument"] = document["path"]
        state["burst"]["ownedRootProcessId"] = 321
        orchestrator.atomic_write_json(self.state_path, state)
        self._write_lease(state, stale=True)

        with patch.object(orchestrator, "_cleanup_owned") as cleanup:
            result = orchestrator.recover(
                self.state_path,
                confirm_stale=True,
                stale_after_seconds=1,
            )
        recovered = orchestrator.load_state(self.state_path)
        recovered_document = recovered["documents"][0]
        self.assertEqual(result["resetDocuments"], 1)
        self.assertEqual(recovered_document["state"], "GATE_PENDING")
        self.assertIsNone(recovered_document["gateResult"])
        self.assertIsNone(recovered_document["openerResult"])
        self.assertIsNone(recovered_document["reviewDraft"])
        self.assertIsNone(recovered_document["receiptId"])
        self.assertFalse(orchestrator.burst_lock_path(self.state_path).exists())
        cleanup.assert_not_called()

    def test_stale_lease_is_not_stolen_by_burst_start(self) -> None:
        self._enqueue()
        state = orchestrator.load_state(self.state_path)
        state["status"] = "VISUAL_QUEUED"
        state["documents"][0]["state"] = "VISUAL_QUEUED"
        orchestrator.atomic_write_json(self.state_path, state)
        lease = {
            "ownerNonce": "old",
            "batchNonce": state["batchNonce"],
            "heartbeatAt": "2020-01-01T00:00:00+00:00",
            "createdAt": "2020-01-01T00:00:00+00:00",
            "lastCommand": "old",
            "pid": 1,
        }
        orchestrator.atomic_write_json(orchestrator.burst_lock_path(self.state_path), lease)
        with self.assertRaisesRegex(orchestrator.OrchestratorError, "BURST_LEASE_EXISTS"):
            orchestrator.burst_start(self.state_path)
        self.assertTrue(orchestrator.burst_lock_path(self.state_path).exists())

    def test_release_intent_recovers_after_lease_deleted_before_final_state_write(self) -> None:
        self._enqueue()
        state = orchestrator.load_state(self.state_path)
        state["documents"][0]["state"] = "REVIEWED_FAIL"
        state["burst"].update(
            {
                "ownerNonce": "owner",
                "batchNonce": state["batchNonce"],
                "currentDocument": state["documents"][0]["path"],
            }
        )
        orchestrator.atomic_write_json(self.state_path, state)
        self._write_lease(state)
        original_write = orchestrator.atomic_write_json
        state_writes = 0

        def fail_second_state_write(path, value):
            nonlocal state_writes
            if Path(path) == self.state_path:
                state_writes += 1
                if state_writes == 2:
                    raise OSError("final state write interrupted")
            return original_write(path, value)

        with patch.object(orchestrator, "atomic_write_json", side_effect=fail_second_state_write):
            with self.assertRaises(OSError):
                orchestrator._commit_lease_release(
                    self.state_path,
                    state,
                    "owner",
                    "test-release-pending",
                )
        interrupted = orchestrator.load_state(self.state_path)
        self.assertTrue(interrupted["burst"]["releasePending"])
        self.assertFalse(orchestrator.burst_lock_path(self.state_path).exists())
        result = orchestrator.recover(
            self.state_path,
            confirm_stale=True,
            stale_after_seconds=1,
        )
        recovered = orchestrator.load_state(self.state_path)
        self.assertTrue(result["finalizedRelease"])
        self.assertFalse(recovered["burst"]["releasePending"])
        self.assertIsNone(recovered["burst"]["ownerNonce"])
        self.assertEqual(recovered["documents"][0]["state"], "REVIEWED_FAIL")

    def test_terminal_document_survives_resume_queue_refresh(self) -> None:
        second_document, second_plan = self._add_second_document()
        self._enqueue(receipt_store=self.receipts)
        state = orchestrator.load_state(self.state_path)
        first = state["documents"][0]
        second = state["documents"][1]
        first["state"] = "DONE_LIVE"
        first["receiptId"] = "receipt-finished"
        first["reviewDraft"] = {"visualStatus": "pass"}
        second["state"] = "VISUAL_QUEUED"
        queue = self._queue_report(state, environment="E" * 64)
        second_gate = dict(queue["documents"][0])
        second_gate.update(
            {
                "label": second["label"],
                "path": second["path"],
                "expectedWindowTitlePrefix": second_document.name,
                "file": {"sha256": second["documentSha256"]},
                "planValidation": {"sha256": second["planSha256"]},
                "receiptKeyFields": {
                    **second_gate["receiptKeyFields"],
                    "fileSha256": second["documentSha256"],
                    "planSha256": second["planSha256"],
                },
            }
        )
        second_gate["receiptKey"] = orchestrator.canonical_json_sha256(
            second_gate["receiptKeyFields"]
        )
        queue["documents"].append(second_gate)
        orchestrator._apply_queue_report(state, self.state_path, queue, "E" * 64)
        self.assertEqual(first["state"], "DONE_LIVE")
        self.assertEqual(first["receiptId"], "receipt-finished")
        self.assertEqual(first["reviewDraft"], {"visualStatus": "pass"})
        self.assertEqual(second["state"], "VISUAL_QUEUED")

    def test_receipt_store_lock_blocks_second_batch_writer(self) -> None:
        self._enqueue(receipt_store=self.receipts)
        state = orchestrator.load_state(self.state_path)
        document = state["documents"][0]
        review = {"evidenceSha256": {"unused.png": "0" * 64}}
        lock = orchestrator.receipt_store_lock_path(self.receipts)
        with orchestrator.exclusive_file_lock(
            lock,
            "holder",
            busy_code="RECEIPT_STORE_LOCK_EXISTS",
        ):
            with self.assertRaisesRegex(
                orchestrator.OrchestratorError,
                "RECEIPT_STORE_LOCK_EXISTS",
            ):
                orchestrator._recorder(state, self.state_path, document, review)

    def test_cleanup_refuses_pid_reuse_extra_process_and_extra_window(self) -> None:
        expected = {
            "processId": 321,
            "creationTime100ns": 10,
            "imagePath": r"C:\\Hwp.exe",
        }
        reused = {**expected, "creationTime100ns": 11}
        with patch.object(opener_v1, "hwp_processes", return_value=[reused]), patch.object(
            opener_v1, "visible_windows"
        ) as windows:
            result = opener_v1.cleanup_launched_hwp(
                321,
                expected_root_identity=expected,
            )
        self.assertEqual(result["failureCode"], "PROCESS_IDENTITY_MISMATCH")
        self.assertEqual(result["wmCloseWindowHandles"], [])
        self.assertEqual(result["terminatedProcessIds"], [])
        windows.assert_not_called()

        user = {
            "processId": 999,
            "parentProcessId": 1,
            "exeName": "Hwp.exe",
            "creationTime100ns": 12,
            "imagePath": r"C:\\Hwp.exe",
        }
        current = {**expected, "parentProcessId": 1, "exeName": "Hwp.exe"}
        with patch.object(opener_v1, "hwp_processes", return_value=[current, user]), patch.object(
            opener_v1, "visible_windows"
        ) as windows:
            result = opener_v1.cleanup_launched_hwp(
                321,
                expected_root_identity=expected,
            )
        self.assertEqual(result["failureCode"], "AMBIGUOUS_HWP_PROCESS_SET")
        windows.assert_not_called()

        with patch.object(opener_v1, "hwp_processes", return_value=[current]), patch.object(
            opener_v1,
            "visible_windows",
            return_value=[
                {"windowHandle": 10, "processId": 321, "title": "expected"},
                {"windowHandle": 11, "processId": 321, "title": "user window"},
            ],
        ):
            result = opener_v1.cleanup_launched_hwp(
                321,
                expected_root_identity=expected,
                expected_window_handle=10,
                expected_window_identity=expected,
            )
        self.assertEqual(result["failureCode"], "AMBIGUOUS_OWNED_HWP_WINDOWS")
        self.assertEqual(result["wmCloseWindowHandles"], [])
        self.assertEqual(result["terminatedProcessIds"], [])

    def test_cleanup_refuses_conflicting_expected_identities_for_same_pid(self) -> None:
        launch_identity = {
            "processId": 321,
            "creationTime100ns": 10,
            "imagePath": r"C:\\Hwp.exe",
        }
        reused_window_identity = {
            **launch_identity,
            "creationTime100ns": 11,
        }
        with patch.object(opener_v1, "hwp_processes") as processes, patch.object(
            opener_v1, "visible_windows"
        ) as windows, patch.object(opener_v1.ctypes, "WinDLL") as win_dll:
            result = opener_v1.cleanup_launched_hwp(
                321,
                expected_root_identity=launch_identity,
                expected_window_handle=10,
                expected_window_identity=reused_window_identity,
            )
        self.assertFalse(result["ok"])
        self.assertEqual(
            result["failureCode"],
            "CONFLICTING_EXPECTED_PROCESS_IDENTITIES",
        )
        self.assertEqual(result["terminatedProcessIds"], [])
        processes.assert_not_called()
        windows.assert_not_called()
        win_dll.assert_not_called()

    def test_cleanup_accepts_only_windows_captured_at_open(self) -> None:
        expected = {
            "processId": 321,
            "creationTime100ns": 10,
            "imagePath": r"C:\\Hwp.exe",
        }
        current = {**expected, "parentProcessId": 1, "exeName": "Hwp.exe"}
        windows = [
            {"windowHandle": 10, "processId": 321, "title": "document.hwpx - 한글"},
            {"windowHandle": 11, "processId": 321, "title": "빈 문서 1 - 한글"},
        ]
        kernel32 = MagicMock()
        kernel32.OpenProcess.return_value = 77
        kernel32.TerminateProcess.return_value = True
        with patch.object(
            opener_v1,
            "hwp_processes",
            side_effect=[[current], [current], [current], []],
        ), patch.object(opener_v1, "visible_windows", return_value=windows), patch.object(
            opener_v1.ctypes,
            "WinDLL",
            return_value=kernel32,
        ), patch.object(
            opener_v1,
            "process_identity_from_handle",
            return_value=expected,
        ), patch.object(
            opener_v1.time,
            "sleep",
        ):
            result = opener_v1.cleanup_launched_hwp(
                321,
                expected_root_identity=expected,
                expected_window_handle=10,
                expected_window_identity=expected,
                expected_windows=windows,
            )
        self.assertTrue(result["ok"])
        self.assertEqual(result["wmCloseWindowHandles"], [])
        self.assertTrue(result["gracefulWindowCloseSkipped"])
        self.assertEqual(result["terminatedProcessIds"], [321])
        kernel32.OpenProcess.assert_called_once_with(
            opener_v1.PROCESS_QUERY_LIMITED_INFORMATION | opener_v1.PROCESS_TERMINATE,
            False,
            321,
        )
        kernel32.TerminateProcess.assert_called_once_with(77, 1)

    def test_cleanup_never_terminates_reused_pid_at_action_handle(self) -> None:
        expected = {
            "processId": 321,
            "creationTime100ns": 10,
            "imagePath": r"C:\\Hwp.exe",
        }
        current = {**expected, "parentProcessId": 1, "exeName": "Hwp.exe"}
        reused = {**expected, "creationTime100ns": 11}
        windows = [{"windowHandle": 10, "processId": 321, "title": "document.hwpx - 한글"}]
        kernel32 = MagicMock()
        kernel32.OpenProcess.return_value = 77
        with patch.object(
            opener_v1,
            "hwp_processes",
            side_effect=[[current], [current], [current]],
        ), patch.object(opener_v1, "visible_windows", return_value=windows), patch.object(
            opener_v1.ctypes,
            "WinDLL",
            return_value=kernel32,
        ), patch.object(
            opener_v1,
            "process_identity_from_handle",
            return_value=reused,
        ):
            result = opener_v1.cleanup_launched_hwp(
                321,
                expected_root_identity=expected,
                expected_window_handle=10,
                expected_window_identity=expected,
                expected_windows=windows,
            )
        self.assertFalse(result["ok"])
        self.assertEqual(result["terminatedProcessIds"], [])
        kernel32.TerminateProcess.assert_not_called()

    def test_cleanup_rechecks_windows_immediately_before_terminate(self) -> None:
        expected = {
            "processId": 321,
            "creationTime100ns": 10,
            "imagePath": r"C:\\Hwp.exe",
        }
        current = {**expected, "parentProcessId": 1, "exeName": "Hwp.exe"}
        initial = [{"windowHandle": 10, "processId": 321, "title": "document.hwpx - 한글"}]
        changed = initial + [{"windowHandle": 11, "processId": 321, "title": "user window"}]
        kernel32 = MagicMock()
        kernel32.OpenProcess.return_value = 77
        with patch.object(
            opener_v1,
            "hwp_processes",
            side_effect=[[current], [current], [current]],
        ), patch.object(
            opener_v1,
            "visible_windows",
            side_effect=[initial, changed],
        ), patch.object(
            opener_v1.ctypes,
            "WinDLL",
            return_value=kernel32,
        ), patch.object(
            opener_v1,
            "process_identity_from_handle",
            return_value=expected,
        ):
            result = opener_v1.cleanup_launched_hwp(
                321,
                expected_root_identity=expected,
                expected_window_handle=10,
                expected_window_identity=expected,
                expected_windows=initial,
            )
        self.assertFalse(result["ok"])
        self.assertEqual(result["failureCode"], "OWNED_HWP_WINDOWS_CHANGED_BEFORE_TERMINATE")
        kernel32.TerminateProcess.assert_not_called()

    def test_hwp_process_snapshot_tolerates_only_verified_exit_race(self) -> None:
        basic = {
            "processId": 321,
            "parentProcessId": 1,
            "exeName": "Hwp.exe",
        }
        with patch.object(
            opener_v1,
            "basic_hwp_processes",
            side_effect=[[basic], []],
        ), patch.object(
            opener_v1,
            "process_identity",
            side_effect=OSError("process exited"),
        ):
            self.assertEqual(opener_v1.hwp_processes(), [])

        with patch.object(
            opener_v1,
            "basic_hwp_processes",
            side_effect=[[basic], [basic]],
        ), patch.object(
            opener_v1,
            "process_identity",
            side_effect=OSError("identity unavailable"),
        ):
            with self.assertRaises(OSError):
                opener_v1.hwp_processes()

    def test_label_is_data_and_never_in_command(self) -> None:
        malicious = "x; --submission $(touch pwned)"
        self.manifest.write_text(
            json.dumps(
                {
                    "schemaVersion": "hancom.visual_qa_jobs.v1",
                    "documents": [
                        {"label": malicious, "path": self.document.name, "planPath": self.plan.name}
                    ],
                }
            ),
            encoding="utf-8",
        )
        self._enqueue()
        state = orchestrator.load_state(self.state_path)
        with patch.object(orchestrator, "_run_command") as run_command:
            run_command.return_value = CompletedProcess([], 0, stdout="", stderr="")
            with self.assertRaises(orchestrator.OrchestratorError):
                orchestrator._run_queue(state, self.state_path, None)
            command = run_command.call_args.args[0]
            self.assertNotIn(malicious, command)
            self.assertTrue(all("$(" not in item for item in command))

    def test_evidence_tamper_never_commits_receipt_store(self) -> None:
        self._enqueue(receipt_store=self.receipts)
        state = orchestrator.load_state(self.state_path)
        queue = self._queue_report(state, environment="F" * 64)
        orchestrator.atomic_write_json(orchestrator._queue_path(state, self.state_path), queue)
        document = state["documents"][0]
        document["gateResult"] = queue["documents"][0]
        evidence = self.root / "evidence.png"
        evidence.write_bytes(b"observed-image")
        review = orchestrator.build_review_draft(document, "F" * 64, "document.hwpx")
        review.update(
            {
                "visualStatus": "pass",
                "windowTitleMatched": True,
                "pageViewsChecked": ["1"],
                "evidencePaths": [str(evidence.resolve())],
                "evidenceSha256": {
                    str(evidence.resolve()): orchestrator.file_sha256(evidence)
                },
            }
        )

        def fake_record(arguments):
            args = list(arguments)
            staged_store = Path(args[args.index("--store") + 1])
            completed = Path(args[args.index("--completed-output") + 1])
            gate = document["gateResult"]
            orchestrator.atomic_write_json(
                staged_store,
                {
                    "schemaVersion": orchestrator.RECEIPT_SCHEMA,
                    "receipts": [
                        {
                            "receiptId": "tampered",
                            "key": gate["receiptKey"],
                            "keyFields": gate["receiptKeyFields"],
                            "label": document["label"],
                            "path": document["path"],
                            "visualStatus": "pass",
                            "evidencePaths": [str(evidence.resolve())],
                            "evidenceSha256": {str(evidence.resolve()): "0" * 64},
                        }
                    ],
                },
            )
            orchestrator.atomic_write_json(completed, queue)
            return CompletedProcess(args, 0, stdout='{"ok": true}\n', stderr="")

        with patch.object(orchestrator, "_run_command", side_effect=fake_record):
            with self.assertRaisesRegex(orchestrator.OrchestratorError, "EVIDENCE_HASH_MISMATCH"):
                orchestrator._recorder(state, self.state_path, document, review)
        self.assertFalse(self.receipts.exists())

    def test_user_hwp_appearance_pauses_without_cleaning_non_owned_pid(self) -> None:
        self._add_second_document()
        self._enqueue(receipt_store=self.receipts)
        state = orchestrator.load_state(self.state_path)
        current = state["documents"][0]
        pending = state["documents"][1]
        current["state"] = "REVIEW_PENDING"
        pending["state"] = "VISUAL_QUEUED"
        current["reviewDraft"] = orchestrator.build_review_draft(
            current, "E" * 64, "document.hwpx"
        )
        current["openerResult"] = {
            "launchProcessId": 321,
            "launchProcessIdentity": {
                "processId": 321,
                "creationTime100ns": 10,
                "imagePath": r"C:\\Hwp.exe",
            },
            "windowHandle": 10,
            "windowProcessIdentity": {
                "processId": 321,
                "creationTime100ns": 10,
                "imagePath": r"C:\\Hwp.exe",
            },
        }
        state["burst"].update(
            {
                "ownerNonce": "owner",
                "batchNonce": state["batchNonce"],
                "environmentFingerprint": "E" * 64,
                "currentDocument": current["path"],
                "ownedRootProcessId": 321,
            }
        )
        orchestrator.atomic_write_json(self.state_path, state)
        self._write_lease(state)
        evidence = self.root / "final.png"
        evidence.write_bytes(b"final-image")

        with patch.object(
            orchestrator,
            "_recorder",
            return_value={"ok": True, "receiptId": "receipt-1"},
        ), patch.object(
            orchestrator, "_cleanup_owned", return_value={"ok": True}
        ) as cleanup, patch.object(
            orchestrator,
            "_hwp_process_snapshot",
            return_value=[{"processId": 999, "parentProcessId": 1, "exeName": "Hwp.exe"}],
        ), patch.object(orchestrator, "_open_next_live") as open_next:
            result = orchestrator.burst_review(
                self.state_path,
                "owner",
                "pass",
                window_title_matched=True,
                page_views=["1"],
                evidence_paths=[str(evidence.resolve())],
            )
        after = orchestrator.load_state(self.state_path)
        self.assertEqual(result["status"], "VISUAL_QUEUED")
        self.assertEqual(after["documents"][0]["state"], "DONE_LIVE")
        self.assertEqual(after["documents"][1]["state"], "VISUAL_QUEUED")
        self.assertIn("EXISTING_HWP_PROCESS", after["documents"][1]["errors"])
        self.assertFalse(orchestrator.burst_lock_path(self.state_path).exists())
        cleanup.assert_called_once_with(current["openerResult"])
        open_next.assert_not_called()

    def test_prepare_rejects_release_pending_until_explicit_recover(self) -> None:
        self._enqueue()
        state = orchestrator.load_state(self.state_path)
        state["documents"][0]["state"] = "REVIEWED_FAIL"
        state["burst"].update(
            {
                "ownerNonce": "owner",
                "batchNonce": state["batchNonce"],
                "releasePending": True,
                "currentDocument": state["documents"][0]["path"],
            }
        )
        orchestrator.atomic_write_json(self.state_path, state)
        with self.assertRaisesRegex(orchestrator.OrchestratorError, "RECOVER_REQUIRED"):
            orchestrator.prepare(self.state_path)

    def test_visual_fail_cleanup_failure_keeps_lease_for_recovery(self) -> None:
        self._enqueue()
        state = orchestrator.load_state(self.state_path)
        current = state["documents"][0]
        current["state"] = "REVIEW_PENDING"
        current["reviewDraft"] = orchestrator.build_review_draft(
            current, "E" * 64, "document.hwpx"
        )
        current["openerResult"] = {"launchProcessId": 321}
        state["burst"].update(
            {
                "ownerNonce": "owner",
                "batchNonce": state["batchNonce"],
                "environmentFingerprint": "E" * 64,
                "currentDocument": current["path"],
                "ownedRootProcessId": 321,
            }
        )
        orchestrator.atomic_write_json(self.state_path, state)
        self._write_lease(state)
        with patch.object(
            orchestrator,
            "_cleanup_owned",
            return_value={"ok": False, "failureCode": "PROCESS_IDENTITY_MISMATCH"},
        ):
            with self.assertRaisesRegex(
                orchestrator.OrchestratorError,
                "OWNED_HWP_CLEANUP_FAILED",
            ):
                orchestrator.burst_review(self.state_path, "owner", "fail")
        after = orchestrator.load_state(self.state_path)
        self.assertEqual(after["status"], "RECOVERY_REQUIRED")
        self.assertEqual(after["burst"]["ownerNonce"], "owner")
        self.assertTrue(orchestrator.burst_lock_path(self.state_path).exists())
        self.assertIn("OWNED_HWP_CLEANUP_FAILED", after["documents"][0]["errors"])

    def test_bom_prefixed_manifest_and_plan_are_accepted_by_every_reader(self) -> None:
        manifest_payload = {
            "schemaVersion": "hancom.visual_qa_jobs.v1",
            "documents": [
                {"label": "bom-label", "path": self.document.name, "planPath": self.plan.name}
            ],
        }
        plan_payload = {"title": "bom-plan"}
        self.manifest.write_bytes(
            b"\xef\xbb\xbf" + json.dumps(manifest_payload).encode("utf-8")
        )
        self.plan.write_bytes(b"\xef\xbb\xbf" + json.dumps(plan_payload).encode("utf-8"))
        self.assertTrue(self.manifest.read_bytes().startswith(b"\xef\xbb\xbf"))

        result = self._enqueue()
        self.assertTrue(result["ok"])
        state = orchestrator.load_state(self.state_path)
        expected_manifest_sha = hashlib.sha256(self.manifest.read_bytes()).hexdigest().upper()
        self.assertEqual(state["manifestSha256"], expected_manifest_sha)
        self.assertNotEqual(
            expected_manifest_sha,
            hashlib.sha256(
                json.dumps(manifest_payload).encode("utf-8")
            ).hexdigest().upper(),
        )
        self.assertEqual(state["documents"][0]["planFileSha256"], orchestrator.file_sha256(self.plan))

        self.assertEqual(orchestrator.read_json(self.manifest), manifest_payload)
        self.assertEqual(queue_v1.read_json(self.manifest), manifest_payload)
        self.assertEqual(receipts_v1.read_json(self.manifest), manifest_payload)
        self.assertEqual(orchestrator.read_json(self.plan), plan_payload)
        self.assertEqual(queue_v1.read_json(self.plan), plan_payload)
        self.assertEqual(receipts_v1.read_json(self.plan), plan_payload)

    def _gated_state(self, gate_result: object) -> dict:
        self._enqueue()
        state = orchestrator.load_state(self.state_path)
        state["documents"][0]["state"] = "GATED_REJECT"
        state["documents"][0]["gateResult"] = gate_result
        return state

    def test_status_reports_gate_reasons_only_for_gated_reject(self) -> None:
        plan_errors = [
            "schemaVersion must be 'hwpx.document_plan.v1' or 'hwpx.document_plan.v2'",
            "blocks must be a non-empty list",
        ]
        state = self._gated_state(
            {
                "planValidation": {
                    "status": "fail",
                    "ok": False,
                    "errors": plan_errors,
                    "warnings": ["cosmetic-only warning"],
                },
            }
        )
        payload = orchestrator.status_payload(state)
        document = payload["documents"][0]
        self.assertEqual(document["reasons"], plan_errors)
        self.assertNotIn("cosmetic-only warning", document["reasons"])
        self.assertEqual(document["errorCodes"], [])

        state["documents"][0]["state"] = "VISUAL_QUEUED"
        self.assertNotIn("reasons", orchestrator.status_payload(state)["documents"][0])
        state["documents"][0]["state"] = "GATE_PENDING"
        self.assertNotIn("reasons", orchestrator.status_payload(state)["documents"][0])

    def test_status_reasons_are_bounded_and_deduplicated(self) -> None:
        twelve = [f"block {index} is invalid" for index in range(12)]
        state = self._gated_state(
            {"planValidation": {"status": "fail", "ok": False, "errors": twelve + twelve[:2]}}
        )
        reasons = orchestrator.status_payload(state)["documents"][0]["reasons"]
        self.assertEqual(len(reasons), 10)
        self.assertEqual(reasons[:9], twelve[:9])
        self.assertIn("3", reasons[9])
        self.assertEqual(len(set(reasons)), len(reasons))

        long_reason = "x" * 600
        state = self._gated_state(
            {"planValidation": {"status": "fail", "ok": False, "errors": [long_reason]}}
        )
        clipped = orchestrator.status_payload(state)["documents"][0]["reasons"]
        self.assertEqual(len(clipped), 1)
        self.assertLessEqual(len(clipped[0]), 300)
        self.assertTrue(clipped[0].startswith("x" * 200))

        state = self._gated_state(
            {"layoutLint": {"status": "error", "ok": False, "error": "RuntimeError: boom"}}
        )
        self.assertEqual(
            orchestrator.status_payload(state)["documents"][0]["reasons"],
            ["RuntimeError: boom"],
        )

    def test_status_reasons_are_not_hidden_behind_layout_warnings(self) -> None:
        state = self._gated_state(
            {
                "layoutLint": {
                    "status": "pass",
                    "ok": True,
                    "findings": [
                        {"code": f"W{i}", "severity": "warning", "message": f"loose spacing {i}"}
                        for i in range(12)
                    ],
                },
                "editorOpenSafety": {"status": "fail", "ok": False, "errors": ["unsafe macro"]},
            }
        )
        reasons = orchestrator.status_payload(state)["documents"][0]["reasons"]
        self.assertEqual(reasons, ["unsafe macro"])

    def test_status_reasons_collect_safety_and_layout_failures(self) -> None:
        state = self._gated_state(
            {
                "planValidation": {"status": "error", "ok": False, "error": "plan load failed"},
                "file": {"status": "read_error", "error": "OSError: disk went away"},
                "layoutLint": {
                    "status": "fail",
                    "ok": False,
                    "findings": [
                        {"code": "EMPTY_SECTION", "message": "section has no paragraphs"},
                        {"code": "BAD_STYLE"},
                    ],
                },
                "editorOpenSafety": {
                    "status": "fail",
                    "ok": False,
                    "errors": ["outer safety error"],
                    "validatePackage": {
                        "blockingErrors": ["missing section0.xml"],
                        "errors": [{"message": "mimetype must come first"}],
                    },
                    "validateDocument": {"errors": ["document has no body"]},
                    "reopen": {"error": "reopen produced no window"},
                },
            }
        )
        reasons = orchestrator.status_payload(state)["documents"][0]["reasons"]
        self.assertIn("plan load failed", reasons)
        self.assertIn("read_error", reasons)
        self.assertIn("OSError: disk went away", reasons)
        self.assertIn("EMPTY_SECTION: section has no paragraphs", reasons)
        self.assertIn("BAD_STYLE", reasons)
        self.assertIn("outer safety error", reasons)
        self.assertIn("missing section0.xml", reasons)
        self.assertIn("mimetype must come first", reasons)
        self.assertIn("document has no body", reasons)
        self.assertIn("reopen produced no window", reasons)
        self.assertLessEqual(len(reasons), 10)

    def test_status_reasons_tolerate_missing_or_misshapen_gate_result(self) -> None:
        cases = (
            None,
            "not-a-mapping",
            [],
            7,
            {"planValidation": "junk"},
            {"planValidation": {"errors": None, "warnings": ["w"]}},
            {"editorOpenSafety": {"validatePackage": []}},
        )
        for gate_result in cases:
            state = self._gated_state(gate_result)
            payload = orchestrator.status_payload(state)
            self.assertEqual(payload["documents"][0]["reasons"], [])
            self.assertEqual(payload["documents"][0]["errorCodes"], [])

    def test_burst_start_environment_failure_reports_path_and_releases_lease(self) -> None:
        self._enqueue()
        state = orchestrator.load_state(self.state_path)
        state["status"] = "VISUAL_QUEUED"
        state["documents"][0]["state"] = "VISUAL_QUEUED"
        orchestrator.atomic_write_json(self.state_path, state)
        missing_exe = self.root / "Nowhere" / "Hwp.exe"
        failure = CompletedProcess(
            [],
            2,
            stdout=json.dumps(
                {
                    "ok": False,
                    "failureCode": "ENVIRONMENT_PREFLIGHT_FAILED",
                    "error": f"ValueError: Hwp.exe not found: {missing_exe}",
                }
            ),
            stderr="",
        )
        with patch.object(orchestrator, "_run_command", return_value=failure):
            with self.assertRaises(orchestrator.OrchestratorError) as caught:
                orchestrator.burst_start(self.state_path, missing_exe)
        message = str(caught.exception)
        self.assertIn(str(missing_exe), message)
        self.assertIn("ENVIRONMENT_PREFLIGHT_FAILED", message)
        self.assertEqual(message.count("ENVIRONMENT_PREFLIGHT_FAILED"), 1)

        self.assertFalse(orchestrator.burst_lock_path(self.state_path).exists())
        after = orchestrator.load_state(self.state_path)
        self.assertEqual(after["documents"][0]["state"], "VISUAL_QUEUED")
        self.assertIsNone(after["burst"]["ownerNonce"])
        self.assertFalse(after["burst"]["releasePending"])
        self.assertNotEqual(after["status"], "RECOVERY_REQUIRED")

        report = self._queue_report(after, environment="C" * 64)
        with patch.object(orchestrator, "_run_queue", return_value=report), patch.object(
            orchestrator, "_environment_fingerprint", return_value={"ok": True, "fingerprint": "C" * 64}
        ), patch.object(orchestrator, "_open_next_live") as open_next:
            result = orchestrator.burst_start(self.state_path)
        self.assertTrue(result["ok"])
        open_next.assert_called_once()

    def test_burst_start_open_failure_keeps_lease(self) -> None:
        self._enqueue()
        state = orchestrator.load_state(self.state_path)
        state["status"] = "VISUAL_QUEUED"
        state["documents"][0]["state"] = "VISUAL_QUEUED"
        orchestrator.atomic_write_json(self.state_path, state)
        report = self._queue_report(state, environment="C" * 64)
        open_failure = CompletedProcess(
            [],
            1,
            stdout=json.dumps(
                {
                    "ok": False,
                    "failureCode": "PRELAUNCH_SHA_MISMATCH",
                    "error": "ValueError: document changed before launch",
                }
            ),
            stderr="",
        )
        with patch.object(orchestrator, "_run_queue", return_value=report), patch.object(
            orchestrator, "_environment_fingerprint", return_value={"ok": True, "fingerprint": "C" * 64}
        ), patch.object(orchestrator, "_run_command", return_value=open_failure):
            with self.assertRaises(orchestrator.OrchestratorError) as caught:
                orchestrator.burst_start(self.state_path)
        self.assertIn("document changed before launch", str(caught.exception))
        self.assertTrue(orchestrator.burst_lock_path(self.state_path).exists())
        self.assertEqual(orchestrator.load_state(self.state_path)["status"], "RECOVERY_REQUIRED")

    def test_public_source_has_no_private_path_or_secret_markers(self) -> None:
        repository = Path(__file__).resolve().parents[1]
        candidates = [repository / "README.md", repository / "SECURITY.md"]
        candidates.extend(
            path
            for path in (repository / "skills").rglob("*")
            if path.is_file() and path.suffix.lower() in {".md", ".py", ".yaml", ".yml", ".json"}
        )
        banned = (
            "C:" + "\\Users\\",
            "ghp_",
            "github_pat_",
            "BEGIN " + "PRIVATE KEY",
        )
        violations = []
        for path in candidates:
            text = path.read_text(encoding="utf-8")
            for marker in banned:
                if marker in text:
                    violations.append(f"{path.relative_to(repository)}:{marker}")
        self.assertEqual(violations, [])

    def test_v1_fail_closed_matrix_remains_intact(self) -> None:
        missing = queue_v1.Job(label="missing", path=self.root / "missing.hwpx")
        queue_result = queue_v1.validate_job(missing, require_plan=True)
        self.assertFalse(queue_result["eligibleForVisualQa"])
        self.assertIn("PLAN_REQUIRED", queue_result["failureCodes"])
        self.assertIn("FILE_NOT_FOUND", queue_result["failureCodes"])

        args = argparse.Namespace(
            document=self.document,
            expected_sha256="0" * 64,
            expected_environment_fingerprint="A" * 64,
            hwp_exe=self.root / "Hwp.exe",
            timeout_seconds=0.1,
        )
        stdout = io.StringIO()
        with patch.object(opener_v1.os, "name", "nt"), patch.object(
            opener_v1, "resolve_hwp", return_value=args.hwp_exe
        ), patch.object(opener_v1.subprocess, "Popen") as popen, redirect_stdout(stdout):
            exit_code = opener_v1.command_open(args)
        opener_result = json.loads(stdout.getvalue().strip().splitlines()[-1])
        self.assertEqual(exit_code, 1)
        self.assertEqual(opener_result["failureCode"], "PRELAUNCH_SHA_MISMATCH")
        popen.assert_not_called()

        launch_identity = {
            "processId": 321,
            "creationTime100ns": 10,
            "imagePath": r"C:\\Hwp.exe",
        }
        reused_identity = {**launch_identity, "creationTime100ns": 11}
        process_snapshot = {
            **reused_identity,
            "parentProcessId": 1,
            "exeName": "Hwp.exe",
        }
        args.expected_sha256 = opener_v1.sha256_file(self.document)
        args.expected_environment_fingerprint = "E" * 64
        args.timeout_seconds = 1.0
        stdout = io.StringIO()
        started = MagicMock(pid=321)
        with patch.object(opener_v1.os, "name", "nt"), patch.object(
            opener_v1, "resolve_hwp", return_value=args.hwp_exe
        ), patch.object(
            opener_v1,
            "environment_evidence",
            return_value={"fingerprint": "E" * 64, "fields": {}},
        ), patch.object(
            opener_v1.subprocess,
            "Popen",
            return_value=started,
        ), patch.object(
            opener_v1,
            "process_identity",
            side_effect=[launch_identity, reused_identity],
        ), patch.object(
            opener_v1,
            "hwp_processes",
            side_effect=[[], [process_snapshot]],
        ), patch.object(
            opener_v1,
            "visible_windows",
            return_value=[
                {
                    "processId": 321,
                    "windowHandle": 10,
                    "title": f"{self.document.name} - 한글",
                }
            ],
        ), patch.object(
            opener_v1.time,
            "monotonic",
            side_effect=[0.0, 0.1],
        ), patch.object(
            opener_v1.time,
            "sleep",
        ), patch.object(
            opener_v1.ctypes,
            "WinDLL",
        ) as win_dll, redirect_stdout(stdout):
            exit_code = opener_v1.command_open(args)
        conflict_result = json.loads(stdout.getvalue().strip().splitlines()[-1])
        self.assertEqual(exit_code, 1)
        self.assertEqual(
            conflict_result["failureCode"],
            "CONFLICTING_EXPECTED_PROCESS_IDENTITIES",
        )
        self.assertEqual(
            conflict_result["cleanup"]["failureCode"],
            "CONFLICTING_EXPECTED_PROCESS_IDENTITIES",
        )
        win_dll.assert_not_called()

        evidence = self.root / "old-evidence.png"
        evidence.write_bytes(b"changed-evidence")
        reviewed_at = receipts_v1.utc_now()
        receipt_result = receipts_v1.select_inheritable_receipt(
            {
                "schemaVersion": receipts_v1.RECEIPT_SCHEMA,
                "receipts": [
                    {
                        "receiptId": "old",
                        "key": "K",
                        "visualStatus": "pass",
                        "reviewedAt": receipts_v1.isoformat(reviewed_at),
                        "expiresAt": receipts_v1.isoformat(reviewed_at + timedelta(days=1)),
                        "evidencePaths": [str(evidence)],
                        "evidenceSha256": {str(evidence): "0" * 64},
                    }
                ],
            },
            "K",
            now=reviewed_at,
        )
        self.assertEqual(receipt_result["status"], "miss")
        self.assertEqual(receipt_result["reason"], "EVIDENCE_HASH_MISMATCH")


if __name__ == "__main__":
    unittest.main()
