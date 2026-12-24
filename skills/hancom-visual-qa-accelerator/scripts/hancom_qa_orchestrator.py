#!/usr/bin/env python3
"""Deterministic background/foreground orchestrator for Hancom visual QA.

The v1.0 queue, opener, and receipt scripts remain the owners of their
fail-closed checks.  This module owns only batch state, leases, orchestration,
and the transition between those scripts.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator


STATE_SCHEMA = "hancom.visual_qa_batch_state.v1"
REVIEW_SCHEMA = "hancom.visual_qa_review.v1"
QUEUE_SCHEMA_PREFIX = "hancom.visual_qa_queue."
RECEIPT_SCHEMA = "hancom.visual_qa_receipts.v1"
DEFAULT_REVIEW_SCOPE = "all-required-pages"
DEFAULT_STALE_AFTER_SECONDS = 1800
SUPPORTED_EVIDENCE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp"})
REASON_MAX_ITEMS = 10
REASON_MAX_CHARS = 300

SCRIPT_DIR = Path(__file__).resolve().parent
QUEUE_SCRIPT = SCRIPT_DIR / "prepare_visual_qa_queue.py"
OPENER_SCRIPT = SCRIPT_DIR / "start_hancom_visual_qa.py"
RECEIPTS_SCRIPT = SCRIPT_DIR / "visual_qa_receipts.py"

ALLOWED_MANIFEST_DOCUMENT_KEYS = frozenset({"label", "path", "plan", "planPath"})
ACTIVE_STATES = frozenset(
    {
        "CACHE_CANDIDATE",
        "VISUAL_QUEUED",
        "FOREGROUND_LEASED",
        "OPENING",
        "OPENED",
        "REVIEW_PENDING",
        "REVIEWED_FAIL",
        "RECEIPTED",
        "RECOVERY_REQUIRED",
    }
)
RESET_ON_RECOVER = frozenset(
    {"OPENING", "OPENED", "REVIEW_PENDING", "RECOVERY_REQUIRED"}
)
TERMINAL_STATES = frozenset({"GATED_REJECT", "DONE_CACHED", "DONE_LIVE"})


class OrchestratorError(RuntimeError):
    """A fail-closed orchestration error suitable for a compact CLI result."""


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def parse_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def canonical_json(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def canonical_json_sha256(value: object) -> str:
    return hashlib.sha256(canonical_json(value)).hexdigest().upper()


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().upper()


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError as exc:
        raise OrchestratorError(f"JSON file not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise OrchestratorError(
            f"Invalid JSON at {path}:{exc.lineno}:{exc.colno}: {exc.msg}"
        ) from exc


def atomic_write_json(path: Path, value: object) -> None:
    """Write a complete UTF-8 JSON value and replace the target atomically."""

    target = path.expanduser().resolve(strict=False)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        with temporary.open("w", encoding="utf-8", newline="\n") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(str(temporary), str(target))
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def journal_path(state_path: Path) -> Path:
    return state_path.with_name(f"{state_path.name}.journal.jsonl")


def append_journal(state_path: Path, event: str, **fields: Any) -> None:
    record = {"at": utc_now(), "event": event, **fields}
    path = journal_path(state_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")))
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())


def state_lock_path(state_path: Path) -> Path:
    return state_path.with_name(f"{state_path.name}.lock")


def burst_lock_path(state_path: Path) -> Path:
    return state_path.with_name(f"{state_path.name}.burst.lock")


@contextmanager
def exclusive_file_lock(
    lock: Path,
    command: str,
    *,
    busy_code: str,
) -> Iterator[None]:
    """Hold a crash-released OS lock while retaining a diagnostic sidecar."""

    lock.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "pid": os.getpid(),
        "createdAt": utc_now(),
        "command": command,
    }
    descriptor = os.open(str(lock), os.O_CREAT | os.O_RDWR, 0o600)
    locked = False
    try:
        if os.fstat(descriptor).st_size == 0:
            os.write(descriptor, b"\0")
            os.fsync(descriptor)
        os.lseek(descriptor, 0, os.SEEK_SET)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, BlockingIOError) as exc:
            raise OrchestratorError(f"{busy_code}: {lock}") from exc
        locked = True
        encoded = canonical_json(payload) + b"\n"
        os.lseek(descriptor, 0, os.SEEK_SET)
        os.ftruncate(descriptor, 0)
        os.write(descriptor, encoded)
        os.fsync(descriptor)
        yield
    finally:
        if locked:
            os.lseek(descriptor, 0, os.SEEK_SET)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


@contextmanager
def exclusive_state_lock(state_path: Path, command: str) -> Iterator[None]:
    with exclusive_file_lock(
        state_lock_path(state_path),
        command,
        busy_code="STATE_LOCK_EXISTS",
    ):
        yield


def _resolve_path(value: str, base: Path) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise OrchestratorError("path must be a non-empty string")
    if "\x00" in value:
        raise OrchestratorError("path contains a NUL byte")
    candidate = Path(value).expanduser()
    if not candidate.is_absolute():
        candidate = base / candidate
    return candidate.resolve(strict=False)


def _manifest_documents(manifest_path: Path) -> list[dict[str, Any]]:
    manifest = read_json(manifest_path)
    if not isinstance(manifest, Mapping):
        raise OrchestratorError("manifest must be a JSON object")
    if manifest.get("schemaVersion") != "hancom.visual_qa_jobs.v1":
        raise OrchestratorError("manifest.schemaVersion is unsupported")
    raw_documents = manifest.get("documents")
    if not isinstance(raw_documents, list) or not raw_documents:
        raise OrchestratorError("manifest.documents must be a non-empty array")

    base = manifest_path.resolve().parent
    documents: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    for index, raw in enumerate(raw_documents):
        if not isinstance(raw, Mapping):
            raise OrchestratorError(f"manifest.documents[{index}] must be an object")
        unsupported = sorted(set(raw) - ALLOWED_MANIFEST_DOCUMENT_KEYS)
        if unsupported:
            raise OrchestratorError(
                f"manifest.documents[{index}] has unsupported fields: {unsupported}"
            )
        document_path = _resolve_path(raw.get("path"), base)
        if document_path.suffix.lower() != ".hwpx":
            raise OrchestratorError(f"document must be .hwpx: {document_path}")
        if not document_path.is_file():
            raise OrchestratorError(f"document not found: {document_path}")
        document_key = str(document_path)
        if document_key in seen_paths:
            raise OrchestratorError(f"duplicate document path: {document_path}")
        seen_paths.add(document_key)

        raw_label = raw.get("label")
        label = str(raw_label) if raw_label not in (None, "") else document_path.name
        embedded_plan = raw.get("plan")
        raw_plan_path = raw.get("planPath")
        if embedded_plan is not None and raw_plan_path is not None:
            raise OrchestratorError(
                f"manifest.documents[{index}] cannot contain both plan and planPath"
            )
        if embedded_plan is None and raw_plan_path is None:
            raise OrchestratorError(
                f"manifest.documents[{index}] requires plan or planPath"
            )

        plan_path: Path | None = None
        embedded_plan_sha: str | None = None
        plan_file_sha: str | None = None
        if embedded_plan is not None:
            if not isinstance(embedded_plan, Mapping):
                raise OrchestratorError(
                    f"manifest.documents[{index}].plan must be an object"
                )
            embedded_plan_sha = canonical_json_sha256(embedded_plan)
            plan_sha = embedded_plan_sha
        else:
            plan_path = _resolve_path(raw_plan_path, base)
            if not plan_path.is_file():
                raise OrchestratorError(f"plan not found: {plan_path}")
            loaded_plan = read_json(plan_path)
            if not isinstance(loaded_plan, Mapping):
                raise OrchestratorError(f"plan must be an object: {plan_path}")
            plan_sha = canonical_json_sha256(loaded_plan)
            plan_file_sha = file_sha256(plan_path)

        documents.append(
            {
                "label": label,
                "path": str(document_path),
                "planPath": str(plan_path) if plan_path else None,
                "embeddedPlanSha256": embedded_plan_sha,
                "documentSha256": file_sha256(document_path),
                "planSha256": plan_sha,
                "planFileSha256": plan_file_sha,
            }
        )
    return documents


def _idempotency_key(
    manifest_sha: str,
    *,
    submission: bool,
    review_scope: str,
    receipt_store: str | None,
    allow_inheritance: bool,
) -> str:
    return canonical_json_sha256(
        {
            "manifestSha256": manifest_sha,
            "submissionMode": submission,
            "reviewScope": review_scope,
            "receiptStore": receipt_store,
            "allowReceiptInheritance": allow_inheritance,
        }
    )


def _empty_burst() -> dict[str, Any]:
    return {
        "ownerNonce": None,
        "batchNonce": None,
        "createdAt": None,
        "heartbeatAt": None,
        "lastCommand": None,
        "environmentFingerprint": None,
        "hwpExe": None,
        "currentDocument": None,
        "ownedRootProcessId": None,
        "queueGeneratedAt": None,
        "approvedAt": None,
        "releasedAt": None,
        "releasePending": False,
    }


def _initial_document(spec: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "label": spec["label"],
        "path": spec["path"],
        "planPath": spec["planPath"],
        "embeddedPlanSha256": spec["embeddedPlanSha256"],
        "documentSha256": spec["documentSha256"],
        "planSha256": spec["planSha256"],
        "planFileSha256": spec["planFileSha256"],
        "state": "ENQUEUED",
        "gateResult": None,
        "cacheCandidate": None,
        "receiptEvaluation": None,
        "openerResult": None,
        "reviewDraft": None,
        "receiptId": None,
        "errors": [],
    }


def _new_state(
    state_path: Path,
    manifest_path: Path,
    *,
    submission: bool,
    receipt_store: Path | None,
    allow_inheritance: bool,
    review_scope: str,
) -> dict[str, Any]:
    manifest_sha = file_sha256(manifest_path)
    specs = _manifest_documents(manifest_path)
    receipt_store_value = str(receipt_store) if receipt_store else None
    return {
        "schemaVersion": STATE_SCHEMA,
        "batchId": str(uuid.uuid4()),
        "batchNonce": secrets.token_hex(16),
        "idempotencyKey": _idempotency_key(
            manifest_sha,
            submission=submission,
            review_scope=review_scope,
            receipt_store=receipt_store_value,
            allow_inheritance=allow_inheritance,
        ),
        "manifestPath": str(manifest_path),
        "manifestSha256": manifest_sha,
        "submissionMode": submission,
        "reviewScope": review_scope,
        "receiptStore": receipt_store_value,
        "allowReceiptInheritance": allow_inheritance,
        "status": "ENQUEUED",
        "createdAt": utc_now(),
        "updatedAt": utc_now(),
        "documents": [_initial_document(spec) for spec in specs],
        "burst": _empty_burst(),
        "summary": {},
        "gateScriptSha256": None,
        "pythonHwpxVersion": None,
        "queuePath": str(state_path.with_name(f"{state_path.name}.queue.json")),
    }


def _validate_state(state: Mapping[str, Any]) -> None:
    if state.get("schemaVersion") != STATE_SCHEMA:
        raise OrchestratorError(f"state.schemaVersion must be {STATE_SCHEMA!r}")
    required = (
        "batchId",
        "batchNonce",
        "idempotencyKey",
        "manifestPath",
        "manifestSha256",
        "submissionMode",
        "reviewScope",
        "receiptStore",
        "allowReceiptInheritance",
        "status",
        "createdAt",
        "updatedAt",
        "documents",
        "burst",
        "summary",
    )
    missing = [name for name in required if name not in state]
    if missing:
        raise OrchestratorError(f"state missing required fields: {missing}")
    if not isinstance(state["documents"], list) or not state["documents"]:
        raise OrchestratorError("state.documents must be a non-empty array")
    if not isinstance(state["burst"], Mapping):
        raise OrchestratorError("state.burst must be an object")
    submission_mode = bool(state.get("submissionMode"))
    allow_inheritance = bool(state.get("allowReceiptInheritance"))
    if submission_mode and allow_inheritance:
        raise OrchestratorError("SUBMISSION_RECEIPT_INHERITANCE_FORBIDDEN")
    expected_idempotency_key = _idempotency_key(
        str(state.get("manifestSha256")),
        submission=submission_mode,
        review_scope=str(state.get("reviewScope")),
        receipt_store=str(state.get("receiptStore"))
        if state.get("receiptStore") not in (None, "")
        else None,
        allow_inheritance=allow_inheritance,
    )
    if state.get("idempotencyKey") != expected_idempotency_key:
        raise OrchestratorError("STATE_IDEMPOTENCY_KEY_MISMATCH")
    for index, document in enumerate(state["documents"]):
        if not isinstance(document, Mapping):
            raise OrchestratorError(f"state.documents[{index}] must be an object")
        required_document = (
            "label",
            "path",
            "documentSha256",
            "planSha256",
            "state",
            "gateResult",
            "cacheCandidate",
            "receiptEvaluation",
            "openerResult",
            "reviewDraft",
            "receiptId",
            "errors",
        )
        missing_document = [
            name for name in required_document if name not in document
        ]
        if missing_document:
            raise OrchestratorError(
                f"state.documents[{index}] missing required fields: {missing_document}"
            )
        if document.get("state") not in {
            "ENQUEUED",
            "GATE_PENDING",
            "GATED_REJECT",
            "CACHE_CANDIDATE",
            "VISUAL_QUEUED",
            "FOREGROUND_LEASED",
            "DONE_CACHED",
            "OPENING",
            "OPENED",
            "REVIEW_PENDING",
            "REVIEWED_FAIL",
            "RECEIPTED",
            "DONE_LIVE",
            "RECOVERY_REQUIRED",
            "COMPLETE",
        }:
            raise OrchestratorError(f"unsupported document state at index {index}")
        if not isinstance(document.get("errors"), list):
            raise OrchestratorError(f"state.documents[{index}].errors must be an array")
        if submission_mode:
            cache_candidate = document.get("cacheCandidate")
            receipt_evaluation = document.get("receiptEvaluation")
            if document.get("state") == "DONE_CACHED" or (
                isinstance(cache_candidate, Mapping)
                and cache_candidate.get("status") == "hit"
            ) or (
                isinstance(receipt_evaluation, Mapping)
                and receipt_evaluation.get("status") in {"hit", "inherited_pass"}
            ):
                raise OrchestratorError("SUBMISSION_CACHE_NONZERO")


def load_state(state_path: Path) -> dict[str, Any]:
    state = read_json(state_path)
    if not isinstance(state, Mapping):
        raise OrchestratorError("state must be a JSON object")
    result = dict(state)
    _validate_state(result)
    return result


def _append_error(document: dict[str, Any], code: str) -> None:
    errors = document.setdefault("errors", [])
    if code not in errors:
        errors.append(code)


def _summary(documents: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    counts = {
        "total": len(documents),
        "cached": 0,
        "live": 0,
        "rejected": 0,
        "remaining": 0,
    }
    for document in documents:
        current = document.get("state")
        if current == "DONE_CACHED":
            counts["cached"] += 1
        elif current == "GATED_REJECT":
            counts["rejected"] += 1
        elif current not in TERMINAL_STATES:
            counts["live"] += 1
        if current not in TERMINAL_STATES:
            counts["remaining"] += 1
    return counts


def _derive_status(state: Mapping[str, Any]) -> str:
    documents = state.get("documents", [])
    states = {str(item.get("state")) for item in documents if isinstance(item, Mapping)}
    if "RECOVERY_REQUIRED" in states:
        return "RECOVERY_REQUIRED"
    if "REVIEW_PENDING" in states:
        return "REVIEW_PENDING"
    if "OPENED" in states:
        return "OPENED"
    if "OPENING" in states:
        return "OPENING"
    if "REVIEWED_FAIL" in states:
        return "REVIEWED_FAIL"
    if states and states.issubset(TERMINAL_STATES):
        return "COMPLETE"
    if "CACHE_CANDIDATE" in states or "VISUAL_QUEUED" in states:
        return "FOREGROUND_LEASED" if state.get("burst", {}).get("ownerNonce") else "VISUAL_QUEUED"
    if "GATE_PENDING" in states:
        return "GATE_PENDING"
    return "ENQUEUED"


def _touch_state(state: dict[str, Any], *, forced_status: str | None = None) -> None:
    state["updatedAt"] = utc_now()
    state["summary"] = _summary(state["documents"])
    state["status"] = forced_status or _derive_status(state)


def _assert_pinned_inputs(state: Mapping[str, Any]) -> None:
    manifest_path = Path(str(state["manifestPath"])).resolve(strict=False)
    if not manifest_path.is_file():
        raise OrchestratorError(f"MANIFEST_TOCTOU: {manifest_path}")
    if file_sha256(manifest_path) != str(state["manifestSha256"]).upper():
        raise OrchestratorError("MANIFEST_TOCTOU: manifest SHA changed")
    for document in state["documents"]:
        path = Path(str(document["path"])).resolve(strict=False)
        expected_document_sha = str(document["documentSha256"]).upper()
        if not path.is_file() or file_sha256(path) != expected_document_sha:
            raise OrchestratorError(f"DOCUMENT_TOCTOU: {path}")
        plan_path_value = document.get("planPath")
        if plan_path_value:
            plan_path = Path(str(plan_path_value)).resolve(strict=False)
            if not plan_path.is_file():
                raise OrchestratorError(f"PLAN_TOCTOU: {plan_path}")
            loaded_plan = read_json(plan_path)
            if not isinstance(loaded_plan, Mapping):
                raise OrchestratorError(f"PLAN_TOCTOU: plan is not an object: {plan_path}")
            if canonical_json_sha256(loaded_plan) != str(document["planSha256"]).upper():
                raise OrchestratorError(f"PLAN_TOCTOU: plan SHA changed: {plan_path}")
            raw_sha = document.get("planFileSha256")
            if raw_sha and file_sha256(plan_path) != str(raw_sha).upper():
                raise OrchestratorError(f"PLAN_TOCTOU: plan file changed: {plan_path}")


def _command(script: Path, *arguments: str) -> list[str]:
    if script not in {QUEUE_SCRIPT, OPENER_SCRIPT, RECEIPTS_SCRIPT}:
        raise OrchestratorError("unapproved sibling script")
    return [sys.executable, "-X", "utf8", str(script), *arguments]


def _run_command(arguments: Sequence[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            list(arguments),
            cwd=str(SCRIPT_DIR),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise OrchestratorError(f"SUBPROCESS_FAILED: {type(exc).__name__}: {exc}") from exc


def _json_from_output(output: str) -> dict[str, Any]:
    for line in reversed(output.splitlines()):
        candidate = line.strip()
        if not candidate:
            continue
        try:
            value = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(value, Mapping):
            return dict(value)
    raise OrchestratorError("subprocess did not return a JSON object")


def _receipt_store_path(state: Mapping[str, Any], state_path: Path) -> Path:
    value = state.get("receiptStore")
    if value:
        return Path(str(value)).resolve(strict=False)
    return state_path.with_name(f"{state_path.name}.receipts.json")


def _load_receipts(path: Path) -> list[Mapping[str, Any]]:
    if not path.exists():
        return []
    value = read_json(path)
    if not isinstance(value, Mapping) or value.get("schemaVersion") != RECEIPT_SCHEMA:
        raise OrchestratorError("receipt store schemaVersion is unsupported")
    receipts = value.get("receipts")
    if not isinstance(receipts, list):
        raise OrchestratorError("receipt store receipts must be an array")
    return [item for item in receipts if isinstance(item, Mapping)]


def _structural_receipt_candidates(
    receipt_store: Path | None,
    key_fields: Mapping[str, Any] | None,
) -> list[Mapping[str, Any]]:
    if receipt_store is None or key_fields is None:
        return []
    receipts = _load_receipts(receipt_store)
    expected = dict(key_fields)
    expected.pop("environmentFingerprint", None)
    candidates: list[Mapping[str, Any]] = []
    for receipt in receipts:
        if receipt.get("visualStatus") != "pass":
            continue
        fields = receipt.get("keyFields")
        if not isinstance(fields, Mapping):
            continue
        comparable = dict(fields)
        comparable.pop("environmentFingerprint", None)
        if comparable != expected:
            continue
        if canonical_json_sha256(fields) != str(receipt.get("key", "")):
            continue
        candidates.append(receipt)
    return candidates


def _queue_path(state: Mapping[str, Any], state_path: Path) -> Path:
    value = state.get("queuePath")
    if value:
        return Path(str(value)).resolve(strict=False)
    return state_path.with_name(f"{state_path.name}.queue.json")


def _run_queue(state: Mapping[str, Any], state_path: Path, environment: str | None) -> dict[str, Any]:
    output_path = state_path.with_name(
        f".{state_path.name}.{os.getpid()}.{secrets.token_hex(4)}.queue.json"
    )
    args = _command(
        QUEUE_SCRIPT,
        "--manifest",
        str(Path(str(state["manifestPath"]))),
        "--require-plan",
        "--output",
        str(output_path),
        "--review-scope",
        str(state["reviewScope"]),
    )
    receipt_store = state.get("receiptStore")
    if receipt_store:
        args.extend(["--receipt-store", str(receipt_store)])
    if state.get("submissionMode"):
        args.append("--submission")
    elif environment and state.get("allowReceiptInheritance"):
        args.append("--allow-receipt-inheritance")
    if environment:
        args.extend(["--environment-fingerprint", environment])

    try:
        result = _run_command(args)
        if result.returncode not in (0, 1):
            detail = (result.stderr or result.stdout or "").strip()
            raise OrchestratorError(
                f"QUEUE_FAILED:{result.returncode}" + (f": {detail}" if detail else "")
            )
        if not output_path.is_file():
            raise OrchestratorError("QUEUE_OUTPUT_MISSING")
        queue = read_json(output_path)
        if not isinstance(queue, Mapping) or not str(queue.get("schemaVersion", "")).startswith(
            QUEUE_SCHEMA_PREFIX
        ):
            raise OrchestratorError("QUEUE_OUTPUT_INVALID")
        return dict(queue)
    finally:
        try:
            output_path.unlink()
        except FileNotFoundError:
            pass


def _apply_queue_report(
    state: dict[str, Any],
    state_path: Path,
    queue: Mapping[str, Any],
    environment: str | None,
) -> None:
    raw_documents = queue.get("documents")
    if not isinstance(raw_documents, list) or len(raw_documents) != len(state["documents"]):
        raise OrchestratorError("QUEUE_DOCUMENT_COUNT_MISMATCH")
    queue_environment = str(queue.get("environmentFingerprint") or "")
    if environment and queue_environment.upper() != environment.upper():
        raise OrchestratorError("QUEUE_ENVIRONMENT_MISMATCH")
    if environment is None and queue_environment.upper() not in {"", "NOT-SUPPLIED"}:
        raise OrchestratorError("PHASE_A_ENVIRONMENT_BOUND")

    state["gateScriptSha256"] = queue.get("gateScriptSha256")
    state["pythonHwpxVersion"] = queue.get("pythonHwpxVersion")
    state["burst"]["queueGeneratedAt"] = queue.get("generatedAt")
    atomic_write_json(_queue_path(state, state_path), queue)

    for document, raw in zip(state["documents"], raw_documents):
        if not isinstance(raw, Mapping):
            raise OrchestratorError("QUEUE_DOCUMENT_INVALID")
        raw_path = Path(str(raw.get("path"))).resolve(strict=False)
        if str(raw_path) != str(Path(str(document["path"])).resolve(strict=False)):
            raise OrchestratorError("QUEUE_PATH_MISMATCH")
        raw_file = raw.get("file")
        raw_sha = raw_file.get("sha256") if isinstance(raw_file, Mapping) else raw.get("sha256")
        if str(raw_sha or "").upper() != str(document["documentSha256"]).upper():
            raise OrchestratorError(f"QUEUE_DOCUMENT_SHA_MISMATCH: {document['label']}")
        plan_validation = raw.get("planValidation")
        raw_plan_sha = (
            plan_validation.get("sha256")
            if isinstance(plan_validation, Mapping)
            else None
        )
        if raw_plan_sha and str(raw_plan_sha).upper() != str(document["planSha256"]).upper():
            raise OrchestratorError(f"QUEUE_PLAN_SHA_MISMATCH: {document['label']}")
        if not raw_plan_sha:
            raise OrchestratorError(f"QUEUE_PLAN_SHA_MISSING: {document['label']}")
        if document.get("state") in TERMINAL_STATES:
            continue

        document["gateResult"] = dict(raw)
        document["receiptEvaluation"] = raw.get("receiptEvaluation")
        eligible = bool(raw.get("eligibleForVisualQa"))
        if not eligible:
            document["state"] = "GATED_REJECT"
            document["cacheCandidate"] = {"status": "not_applicable"}
            document["openerResult"] = None
            document["reviewDraft"] = None
            document["receiptId"] = None
            for code in raw.get("failureCodes", []):
                _append_error(document, str(code))
            continue

        key_fields = raw.get("receiptKeyFields")
        if environment is None:
            candidates = _structural_receipt_candidates(
                _receipt_store_path(state, state_path)
                if state.get("allowReceiptInheritance") and not state.get("submissionMode")
                else None,
                key_fields if isinstance(key_fields, Mapping) else None,
            )
            if candidates:
                document["state"] = "CACHE_CANDIDATE"
                document["cacheCandidate"] = {
                    "status": "candidate",
                    "reason": "ENVIRONMENT_FINGERPRINT_REQUIRED",
                    "receiptIds": [item.get("receiptId") for item in candidates],
                }
            else:
                document["state"] = "VISUAL_QUEUED"
                document["cacheCandidate"] = {
                    "status": "none",
                    "reason": "NO_ENVIRONMENT_BOUND_CANDIDATE",
                }
        elif raw.get("visualStatus") == "inherited_pass":
            receipt = raw.get("receipt")
            document["state"] = "DONE_CACHED"
            document["cacheCandidate"] = {
                "status": "hit",
                "receiptId": receipt.get("receiptId") if isinstance(receipt, Mapping) else None,
            }
            document["receiptId"] = (
                receipt.get("receiptId") if isinstance(receipt, Mapping) else None
            )
        else:
            document["state"] = "VISUAL_QUEUED"
            evaluation = raw.get("receiptEvaluation")
            document["cacheCandidate"] = {
                "status": "miss",
                "reason": evaluation.get("reason")
                if isinstance(evaluation, Mapping)
                else "LIVE_REVIEW_REQUIRED",
            }
            document["receiptId"] = None

    state["burst"]["environmentFingerprint"] = environment
    _touch_state(state)


def _create_lease(state_path: Path, state: Mapping[str, Any], command: str) -> str:
    path = burst_lock_path(state_path)
    owner_nonce = secrets.token_hex(16)
    now = utc_now()
    payload = {
        "ownerNonce": owner_nonce,
        "batchNonce": state["batchNonce"],
        "heartbeatAt": now,
        "createdAt": now,
        "lastCommand": command,
        "pid": os.getpid(),
    }
    try:
        descriptor = os.open(
            str(path),
            os.O_CREAT | os.O_EXCL | os.O_WRONLY,
            0o600,
        )
    except FileExistsError as exc:
        raise OrchestratorError(f"BURST_LEASE_EXISTS: {path}") from exc
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(payload, stream, ensure_ascii=False, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
    except Exception:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        raise
    return owner_nonce


def _read_lease(state_path: Path) -> dict[str, Any]:
    path = burst_lock_path(state_path)
    if not path.is_file():
        raise OrchestratorError(f"BURST_LEASE_MISSING: {path}")
    value = read_json(path)
    if not isinstance(value, Mapping):
        raise OrchestratorError("BURST_LEASE_INVALID")
    return dict(value)


def _verify_lease(state_path: Path, state: Mapping[str, Any], owner_nonce: str) -> dict[str, Any]:
    lease = _read_lease(state_path)
    if lease.get("ownerNonce") != owner_nonce:
        raise OrchestratorError("BURST_OWNER_NONCE_MISMATCH")
    if lease.get("batchNonce") != state.get("batchNonce"):
        raise OrchestratorError("BURST_BATCH_NONCE_MISMATCH")
    return lease


def _heartbeat(state_path: Path, state: Mapping[str, Any], owner_nonce: str, command: str) -> dict[str, Any]:
    lease = _verify_lease(state_path, state, owner_nonce)
    lease["heartbeatAt"] = utc_now()
    lease["lastCommand"] = command
    atomic_write_json(burst_lock_path(state_path), lease)
    return lease


def _release_lease(state_path: Path, state: Mapping[str, Any], owner_nonce: str) -> None:
    _verify_lease(state_path, state, owner_nonce)
    try:
        burst_lock_path(state_path).unlink()
    except FileNotFoundError as exc:
        raise OrchestratorError("BURST_LEASE_MISSING_DURING_RELEASE") from exc


def _commit_lease_release(
    state_path: Path,
    state: dict[str, Any],
    owner_nonce: str,
    command: str,
) -> None:
    """Make lease deletion recoverable across either adjacent state write."""

    state["burst"]["lastCommand"] = command
    state["burst"]["releasePending"] = True
    state["burst"]["releasedAt"] = None
    _touch_state(state)
    atomic_write_json(state_path, state)
    _release_lease(state_path, state, owner_nonce)
    state["burst"]["ownerNonce"] = None
    state["burst"]["releasedAt"] = utc_now()
    state["burst"]["releasePending"] = False
    _touch_state(state)
    atomic_write_json(state_path, state)


def _script_failure(prefix: str, payload: Mapping[str, Any], returncode: int) -> str:
    """Keep both the script failure code and its error text, each at most once."""

    code = str(payload.get("failureCode") or "").strip()
    reason = str(payload.get("error") or "").strip()
    if not code and not reason:
        return f"{prefix}: {returncode}"
    parts = [prefix]
    for value in (code, reason):
        if value and value not in parts:
            parts.append(value)
    return ": ".join(parts)


def _environment_fingerprint(hwp_exe: Path | None) -> dict[str, Any]:
    args = _command(OPENER_SCRIPT, "environment")
    if hwp_exe is not None:
        args.extend(["--hwp-exe", str(hwp_exe)])
    result = _run_command(args)
    payload = _json_from_output(result.stdout or "")
    if result.returncode != 0 or payload.get("ok") is not True:
        raise OrchestratorError(
            _script_failure("ENVIRONMENT_PREFLIGHT_FAILED", payload, result.returncode)
        )
    fingerprint = str(payload.get("fingerprint") or "").upper()
    if len(fingerprint) != 64:
        raise OrchestratorError("ENVIRONMENT_FINGERPRINT_INVALID")
    try:
        int(fingerprint, 16)
    except ValueError as exc:
        raise OrchestratorError("ENVIRONMENT_FINGERPRINT_INVALID") from exc
    return payload


def _burst_environment_rollback(
    state_path: Path,
    state: dict[str, Any],
    owner_nonce: str,
    burst_before_start: Mapping[str, Any],
) -> bool:
    """Undo burst-start when no Hancom window can have been opened yet."""

    try:
        _commit_lease_release(
            state_path,
            state,
            owner_nonce,
            "burst-environment-failed-releasing",
        )
    except Exception:
        return False
    state["burst"] = dict(burst_before_start)
    _touch_state(state)
    atomic_write_json(state_path, state)
    return True


def _open_document(state: Mapping[str, Any], document: Mapping[str, Any], hwp_exe: Path | None) -> dict[str, Any]:
    args = _command(
        OPENER_SCRIPT,
        "open",
        "--document",
        str(document["path"]),
        "--expected-sha256",
        str(document["documentSha256"]),
        "--expected-environment-fingerprint",
        str(state["burst"]["environmentFingerprint"]),
    )
    if hwp_exe is not None:
        args.extend(["--hwp-exe", str(hwp_exe)])
    result = _run_command(args)
    payload = _json_from_output(result.stdout or "")
    if result.returncode != 0 or payload.get("ok") is not True:
        raise OrchestratorError(
            _script_failure("DIRECT_OPEN_FAILED", payload, result.returncode)
        )
    return payload


def _review_draft(document: Mapping[str, Any], environment: str) -> dict[str, Any]:
    return {
        "schemaVersion": REVIEW_SCHEMA,
        "label": document["label"],
        "path": document["path"],
        "documentSha256": document["documentSha256"],
        "planSha256": document["planSha256"],
        "environmentFingerprint": environment,
        "windowTitle": None,
        "visualStatus": None,
        "windowTitleMatched": None,
        "pageViewsChecked": [],
        "evidencePaths": [],
    }


def build_review_draft(document: Mapping[str, Any], environment: str, window_title: object) -> dict[str, Any]:
    draft = _review_draft(document, environment)
    draft["windowTitle"] = str(window_title) if isinstance(window_title, str) else None
    return draft


def _flatten_option_values(values: object) -> list[str]:
    if values is None:
        return []
    if isinstance(values, str):
        return [values]
    if not isinstance(values, Sequence):
        return []
    flattened: list[str] = []
    for value in values:
        if isinstance(value, str):
            flattened.append(value)
        elif isinstance(value, Sequence):
            flattened.extend(item for item in value if isinstance(item, str))
    return flattened


def _validate_evidence_paths(paths: Sequence[str]) -> dict[str, str]:
    if not paths:
        raise OrchestratorError("PASS_REVIEW_REQUIRES_EVIDENCE")
    hashes: dict[str, str] = {}
    for raw in paths:
        path = Path(raw).expanduser()
        if not path.is_absolute():
            raise OrchestratorError(f"EVIDENCE_PATH_NOT_ABSOLUTE: {raw}")
        path = path.resolve(strict=False)
        if path.suffix.lower() not in SUPPORTED_EVIDENCE_SUFFIXES:
            raise OrchestratorError(f"EVIDENCE_UNSUPPORTED: {path}")
        if not path.is_file():
            raise OrchestratorError(f"EVIDENCE_NOT_FOUND: {path}")
        hashes[str(path)] = file_sha256(path)
    return hashes


def receipt_store_lock_path(receipt_store: Path) -> Path:
    return receipt_store.with_name(f"{receipt_store.name}.lock")


def _recorder(
    state: Mapping[str, Any],
    state_path: Path,
    document: Mapping[str, Any],
    review: Mapping[str, Any],
) -> dict[str, Any]:
    receipt_store = _receipt_store_path(state, state_path)
    with exclusive_file_lock(
        receipt_store_lock_path(receipt_store),
        "receipt-store",
        busy_code="RECEIPT_STORE_LOCK_EXISTS",
    ):
        return _recorder_locked(state, state_path, document, review)


def _recorder_locked(
    state: Mapping[str, Any],
    state_path: Path,
    document: Mapping[str, Any],
    review: Mapping[str, Any],
) -> dict[str, Any]:
    queue_path = _queue_path(state, state_path)
    if not queue_path.is_file():
        raise OrchestratorError("QUEUE_FOR_RECEIPT_MISSING")
    receipt_store = _receipt_store_path(state, state_path)
    token = secrets.token_hex(4)
    review_path = state_path.with_name(f".{state_path.name}.{os.getpid()}.{token}.review.json")
    staged_store = state_path.with_name(
        f".{state_path.name}.{os.getpid()}.{token}.receipts.json"
    )
    staged_completed = state_path.with_name(
        f".{state_path.name}.{os.getpid()}.{token}.completed-queue.json"
    )
    completed_path = state_path.with_name(f"{state_path.name}.completed-queue.json")
    store_before = file_sha256(receipt_store) if receipt_store.is_file() else None
    completed_before = file_sha256(completed_path) if completed_path.is_file() else None
    atomic_write_json(review_path, {"schemaVersion": REVIEW_SCHEMA, "documents": [review]})
    if receipt_store.is_file():
        atomic_write_json(staged_store, read_json(receipt_store))
    args = _command(
        RECEIPTS_SCRIPT,
        "record",
        "--queue",
        str(queue_path),
        "--review",
        str(review_path),
        "--store",
        str(staged_store),
        "--completed-output",
        str(staged_completed),
    )
    try:
        result = _run_command(args)
        payload = _json_from_output(result.stdout or "")
        if result.returncode != 0 or payload.get("ok") is not True:
            raise OrchestratorError(
                f"RECEIPT_RECORD_FAILED: {payload.get('error') or result.returncode}"
            )
        if not staged_store.is_file() or not staged_completed.is_file():
            raise OrchestratorError("RECEIPT_STAGING_OUTPUT_MISSING")

        expected_hashes = review.get("evidenceSha256")
        if not isinstance(expected_hashes, Mapping) or not expected_hashes:
            raise OrchestratorError("RECEIPT_EXPECTED_EVIDENCE_HASH_MISSING")
        normalized_expected = {
            str(Path(str(path)).expanduser().resolve(strict=False)): str(digest).upper()
            for path, digest in expected_hashes.items()
        }
        gate = document.get("gateResult")
        receipt_key = gate.get("receiptKey") if isinstance(gate, Mapping) else None
        matching_receipt: Mapping[str, Any] | None = None
        for candidate in reversed(_load_receipts(staged_store)):
            if receipt_key and candidate.get("key") == receipt_key:
                matching_receipt = candidate
                break
        if matching_receipt is None:
            raise OrchestratorError("RECEIPT_STAGED_ENTRY_MISSING")
        staged_hashes = matching_receipt.get("evidenceSha256")
        if not isinstance(staged_hashes, Mapping):
            raise OrchestratorError("RECEIPT_STAGED_EVIDENCE_HASH_MISSING")
        normalized_staged = {
            str(Path(str(path)).expanduser().resolve(strict=False)): str(digest).upper()
            for path, digest in staged_hashes.items()
        }
        if normalized_staged != normalized_expected:
            raise OrchestratorError("EVIDENCE_HASH_MISMATCH")
        receipt_id = matching_receipt.get("receiptId")
        if receipt_id in (None, ""):
            raise OrchestratorError("RECEIPT_STAGED_ID_MISSING")
        for raw_path, expected in normalized_expected.items():
            evidence_path = Path(raw_path)
            if not evidence_path.is_file() or file_sha256(evidence_path) != expected:
                raise OrchestratorError("EVIDENCE_HASH_MISMATCH")

        _assert_pinned_inputs(state)
        store_now = file_sha256(receipt_store) if receipt_store.is_file() else None
        completed_now = file_sha256(completed_path) if completed_path.is_file() else None
        if store_now != store_before:
            raise OrchestratorError("RECEIPT_STORE_CONCURRENT_CHANGE")
        if completed_now != completed_before:
            raise OrchestratorError("COMPLETED_QUEUE_CONCURRENT_CHANGE")
        atomic_write_json(receipt_store, read_json(staged_store))
        atomic_write_json(completed_path, read_json(staged_completed))
        return {**payload, "receiptId": str(receipt_id)}
    finally:
        for temporary in (review_path, staged_store, staged_completed):
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass


def _cleanup_owned(opener_result: object) -> dict[str, Any]:
    if not isinstance(opener_result, Mapping):
        return {"ok": True, "skipped": True, "reason": "NO_OWNED_ROOT_PID"}
    root_process_id = opener_result.get("launchProcessId")
    if root_process_id in (None, ""):
        return {"ok": True, "skipped": True, "reason": "NO_OWNED_ROOT_PID"}
    try:
        from start_hancom_visual_qa import cleanup_launched_hwp

        result = cleanup_launched_hwp(
            int(root_process_id),
            expected_root_identity=opener_result.get("launchProcessIdentity"),
            expected_window_handle=opener_result.get("windowHandle"),
            expected_window_identity=opener_result.get("windowProcessIdentity"),
            expected_windows=opener_result.get("hwpWindowsAfter"),
        )
    except (AttributeError, OSError, ValueError, ImportError) as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    if not isinstance(result, Mapping):
        return {"ok": False, "error": "CLEANUP_RESULT_INVALID"}
    return dict(result)


def _hwp_process_snapshot() -> list[Mapping[str, Any]] | None:
    try:
        from start_hancom_visual_qa import hwp_processes

        result = hwp_processes()
    except (AttributeError, OSError, ImportError):
        return None
    return result if isinstance(result, list) else None


def _set_reviewed_observation(
    document: dict[str, Any],
    visual_status: str,
    window_title_matched: bool,
    page_views: list[str],
    evidence_paths: list[str],
    evidence_hashes: Mapping[str, str] | None,
) -> None:
    draft = document.get("reviewDraft")
    if not isinstance(draft, Mapping):
        raise OrchestratorError("REVIEW_DRAFT_MISSING")
    updated = dict(draft)
    updated["visualStatus"] = visual_status
    updated["windowTitleMatched"] = window_title_matched
    updated["pageViewsChecked"] = page_views
    updated["evidencePaths"] = evidence_paths
    if evidence_hashes is not None:
        updated["evidenceSha256"] = dict(evidence_hashes)
    document["reviewDraft"] = updated


def _find_current_document(state: Mapping[str, Any]) -> dict[str, Any]:
    current = state.get("burst", {}).get("currentDocument")
    for document in state["documents"]:
        if document.get("state") == "REVIEW_PENDING" and (
            current is None
            or document.get("path") == current
            or document.get("label") == current
        ):
            return document  # type: ignore[return-value]
    raise OrchestratorError("NO_REVIEW_PENDING_DOCUMENT")


def _next_live_document(state: Mapping[str, Any]) -> dict[str, Any] | None:
    for document in state["documents"]:
        if document.get("state") in {"VISUAL_QUEUED", "CACHE_CANDIDATE"}:
            return document  # type: ignore[return-value]
    return None


def _open_next_live(
    state: dict[str, Any],
    state_path: Path,
    owner_nonce: str,
    hwp_exe: Path | None,
    document: dict[str, Any],
) -> None:
    document["state"] = "OPENING"
    state["burst"]["currentDocument"] = document["path"]
    _heartbeat(state_path, state, owner_nonce, "burst-open")
    _touch_state(state)
    atomic_write_json(state_path, state)
    try:
        opener = _open_document(state, document, hwp_exe)
    except OrchestratorError as exc:
        document["state"] = "RECOVERY_REQUIRED"
        _append_error(document, str(exc).split(":", 1)[0])
        document["openerResult"] = {"ok": False, "error": str(exc)}
        _touch_state(state)
        atomic_write_json(state_path, state)
        raise
    document["openerResult"] = dict(opener)
    document["reviewDraft"] = build_review_draft(
        document,
        str(state["burst"]["environmentFingerprint"]),
        opener.get("windowTitle"),
    )
    document["state"] = "REVIEW_PENDING"
    state["burst"]["ownedRootProcessId"] = opener.get("launchProcessId")
    _heartbeat(state_path, state, owner_nonce, "burst-review-pending")
    _touch_state(state)
    atomic_write_json(state_path, state)


def enqueue(
    manifest_path: Path,
    state_path: Path,
    *,
    submission: bool = False,
    receipt_store: Path | None = None,
    allow_receipt_inheritance: bool = False,
    review_scope: str = DEFAULT_REVIEW_SCOPE,
) -> dict[str, Any]:
    manifest = manifest_path.expanduser().resolve(strict=False)
    state_target = state_path.expanduser().resolve(strict=False)
    if not manifest.is_file():
        raise OrchestratorError(f"manifest not found: {manifest}")
    if not review_scope.strip():
        raise OrchestratorError("review scope must be non-empty")
    if submission and allow_receipt_inheritance:
        raise OrchestratorError("submission cannot enable receipt inheritance")
    if allow_receipt_inheritance and receipt_store is None:
        raise OrchestratorError("receipt inheritance requires a receipt store")
    receipt = receipt_store.expanduser().resolve(strict=False) if receipt_store else None
    requested_key = _idempotency_key(
        file_sha256(manifest),
        submission=submission,
        review_scope=review_scope,
        receipt_store=str(receipt) if receipt else None,
        allow_inheritance=allow_receipt_inheritance,
    )
    if state_target.exists():
        existing = load_state(state_target)
        if existing.get("idempotencyKey") != requested_key:
            raise OrchestratorError("IDEMPOTENCY_KEY_MISMATCH")
        return status_payload(existing)

    with exclusive_state_lock(state_target, "enqueue"):
        if state_target.exists():
            existing = load_state(state_target)
            if existing.get("idempotencyKey") != requested_key:
                raise OrchestratorError("IDEMPOTENCY_KEY_MISMATCH")
            return status_payload(existing)
        state = _new_state(
            state_target,
            manifest,
            submission=submission,
            receipt_store=receipt,
            allow_inheritance=allow_receipt_inheritance,
            review_scope=review_scope,
        )
        _touch_state(state)
        atomic_write_json(state_target, state)
        append_journal(
            state_target,
            "enqueue",
            batchId=state["batchId"],
            idempotencyKey=state["idempotencyKey"],
        )
        return status_payload(state)


def prepare(state_path: Path) -> dict[str, Any]:
    target = state_path.expanduser().resolve(strict=False)
    with exclusive_state_lock(target, "prepare"):
        state = load_state(target)
        burst = state.get("burst", {})
        if (
            burst_lock_path(target).exists()
            or bool(burst.get("releasePending"))
            or burst.get("ownerNonce") not in (None, "")
            or any(
            document.get("state") in {"OPENING", "OPENED", "REVIEW_PENDING", "RECOVERY_REQUIRED"}
            for document in state["documents"]
            )
        ):
            raise OrchestratorError("RECOVER_REQUIRED")
        _assert_pinned_inputs(state)
        state["status"] = "GATE_PENDING"
        for document in state["documents"]:
            if document["state"] not in TERMINAL_STATES:
                document["state"] = "GATE_PENDING"
                document["gateResult"] = None
                document["openerResult"] = None
                document["reviewDraft"] = None
                document["receiptId"] = None
        _touch_state(state)
        atomic_write_json(target, state)
        queue = _run_queue(state, target, None)
        _apply_queue_report(state, target, queue, None)
        _touch_state(state)
        atomic_write_json(target, state)
        append_journal(
            target,
            "prepare",
            batchId=state["batchId"],
            status=state["status"],
            summary=state["summary"],
        )
        return status_payload(state)


def burst_start(state_path: Path, hwp_exe: Path | None = None) -> dict[str, Any]:
    target = state_path.expanduser().resolve(strict=False)
    executable = hwp_exe.expanduser().resolve(strict=False) if hwp_exe else None
    with exclusive_state_lock(target, "burst-start"):
        state = load_state(target)
        _assert_pinned_inputs(state)
        if state.get("status") == "ENQUEUED" or any(
            document.get("state") in {"ENQUEUED", "GATE_PENDING"}
            for document in state["documents"]
        ):
            raise OrchestratorError("PREPARE_REQUIRED")
        owner_nonce = _create_lease(target, state, "burst-start")
        burst_before_start = dict(state["burst"])
        now = utc_now()
        state["burst"].update(
            {
                "ownerNonce": owner_nonce,
                "batchNonce": state["batchNonce"],
                "createdAt": now,
                "heartbeatAt": now,
                "lastCommand": "burst-start",
                "hwpExe": str(executable) if executable else None,
                "approvedAt": now,
                "releasedAt": None,
                "releasePending": False,
                "currentDocument": None,
                "ownedRootProcessId": None,
            }
        )
        _touch_state(state)
        atomic_write_json(target, state)
        append_journal(target, "burst-lease-created", ownerNonce=owner_nonce)
        environment_failed = False
        try:
            try:
                environment_result = _environment_fingerprint(executable)
            except Exception:
                environment_failed = True
                raise
            fingerprint = str(environment_result["fingerprint"]).upper()
            state["burst"]["environmentFingerprint"] = fingerprint
            _heartbeat(target, state, owner_nonce, "burst-environment")
            _touch_state(state)
            atomic_write_json(target, state)

            _assert_pinned_inputs(state)
            queue = _run_queue(state, target, fingerprint)
            if state.get("submissionMode"):
                cached_count = int(queue.get("summary", {}).get("cached", 0))
                queue_documents = queue.get("documents")
                inherited = (
                    isinstance(queue_documents, list)
                    and any(
                        isinstance(item, Mapping)
                        and item.get("visualStatus") == "inherited_pass"
                        for item in queue_documents
                    )
                )
                if cached_count != 0 or inherited:
                    raise OrchestratorError("SUBMISSION_CACHE_NONZERO")
            _apply_queue_report(state, target, queue, fingerprint)
            state["burst"]["environmentFingerprint"] = fingerprint
            _heartbeat(target, state, owner_nonce, "burst-queue-ready")
            _touch_state(state)
            atomic_write_json(target, state)

            next_document = _next_live_document(state)
            if next_document is None:
                _commit_lease_release(
                    target,
                    state,
                    owner_nonce,
                    "burst-complete-releasing",
                )
                append_journal(target, "burst-complete", summary=state["summary"])
            else:
                _open_next_live(state, target, owner_nonce, executable, next_document)
            return {
                "ok": True,
                "command": "burst-start",
                "ownerNonce": owner_nonce,
                "status": state["status"],
                "summary": state["summary"],
                "currentLabel": next_document.get("label") if next_document else None,
            }
        except Exception as exc:
            # No Hancom window exists yet, so an environment failure must not
            # leave a lease the caller has to wait out.
            if environment_failed and _burst_environment_rollback(
                target,
                state,
                owner_nonce,
                burst_before_start,
            ):
                append_journal(
                    target,
                    "burst-environment-failed-rolled-back",
                    error=f"{type(exc).__name__}: {exc}",
                )
                if isinstance(exc, OrchestratorError):
                    raise
                raise OrchestratorError(
                    f"BURST_START_FAILED: {type(exc).__name__}: {exc}"
                ) from exc
            state["burst"]["lastCommand"] = "burst-start-failed"
            for document in state["documents"]:
                if document.get("state") == "OPENING":
                    _append_error(document, "BURST_START_INTERRUPTED")
            _touch_state(state, forced_status="RECOVERY_REQUIRED")
            atomic_write_json(target, state)
            append_journal(target, "burst-start-failed", error=f"{type(exc).__name__}: {exc}")
            if isinstance(exc, OrchestratorError):
                raise
            raise OrchestratorError(f"BURST_START_FAILED: {type(exc).__name__}: {exc}") from exc


def burst_review(
    state_path: Path,
    owner_nonce: str,
    visual_status: str,
    *,
    window_title_matched: bool = False,
    page_views: Sequence[str] | None = None,
    evidence_paths: Sequence[str] | None = None,
) -> dict[str, Any]:
    if visual_status not in {"pass", "fail"}:
        raise OrchestratorError("visual status must be pass or fail")
    target = state_path.expanduser().resolve(strict=False)
    pages = _flatten_option_values(page_views)
    evidence = _flatten_option_values(evidence_paths)
    with exclusive_state_lock(target, "burst-review"):
        state = load_state(target)
        _verify_lease(target, state, owner_nonce)
        _assert_pinned_inputs(state)
        document = _find_current_document(state)
        evidence_hashes: dict[str, str] | None = None
        if visual_status == "pass":
            if not window_title_matched:
                raise OrchestratorError("PASS_REVIEW_REQUIRES_WINDOW_TITLE")
            if not pages:
                raise OrchestratorError("PASS_REVIEW_REQUIRES_PAGE_VIEW")
            evidence_hashes = _validate_evidence_paths(evidence)
        _set_reviewed_observation(
            document,
            visual_status,
            bool(window_title_matched),
            pages,
            evidence,
            evidence_hashes,
        )
        _heartbeat(target, state, owner_nonce, "burst-review-observed")
        _touch_state(state)
        atomic_write_json(target, state)

        if visual_status == "fail":
            document["state"] = "REVIEWED_FAIL"
            _append_error(document, "VISUAL_REVIEW_FAILED")
            cleanup = _cleanup_owned(document.get("openerResult"))
            document["openerResult"] = {
                **(document.get("openerResult") or {}),
                "cleanup": cleanup,
            }
            if not cleanup.get("ok"):
                _append_error(document, "OWNED_HWP_CLEANUP_FAILED")
                _touch_state(state, forced_status="RECOVERY_REQUIRED")
                atomic_write_json(target, state)
                append_journal(target, "burst-review-failed-cleanup", label=document["label"])
                raise OrchestratorError("OWNED_HWP_CLEANUP_FAILED")
            state["burst"]["ownedRootProcessId"] = None
            _commit_lease_release(
                target,
                state,
                owner_nonce,
                "burst-review-failed-releasing",
            )
            append_journal(target, "burst-review-failed", label=document["label"])
            return {
                "ok": True,
                "command": "burst-review",
                "status": state["status"],
                "summary": state["summary"],
                "receiptId": None,
            }

        try:
            receipt_result = _recorder(
                state,
                target,
                document,
                document["reviewDraft"],
            )
            receipt_id = receipt_result.get("receiptId")
            if receipt_id in (None, ""):
                raise OrchestratorError("RECEIPT_ID_NOT_FOUND")
            document["receiptId"] = str(receipt_id)
            document["state"] = "RECEIPTED"
            _touch_state(state)
            atomic_write_json(target, state)
        except Exception as exc:
            _append_error(document, "RECEIPT_NOT_RECORDED")
            _touch_state(state, forced_status="RECOVERY_REQUIRED")
            atomic_write_json(target, state)
            append_journal(target, "receipt-record-failed", error=f"{type(exc).__name__}: {exc}")
            if isinstance(exc, OrchestratorError):
                raise
            raise OrchestratorError(f"RECEIPT_RECORD_FAILED: {type(exc).__name__}: {exc}") from exc

        cleanup = _cleanup_owned(document.get("openerResult"))
        document["openerResult"] = {
            **(document.get("openerResult") or {}),
            "cleanup": cleanup,
        }
        if not cleanup.get("ok"):
            _append_error(document, "OWNED_HWP_CLEANUP_FAILED")
            _touch_state(state, forced_status="RECOVERY_REQUIRED")
            atomic_write_json(target, state)
            raise OrchestratorError("OWNED_HWP_CLEANUP_FAILED")
        document["state"] = "DONE_LIVE"
        state["burst"]["ownedRootProcessId"] = None
        snapshot = _hwp_process_snapshot()
        if snapshot is None:
            _append_error(document, "HWP_PROCESS_CHECK_UNAVAILABLE")
            _touch_state(state, forced_status="RECOVERY_REQUIRED")
            atomic_write_json(target, state)
            raise OrchestratorError("HWP_PROCESS_CHECK_UNAVAILABLE")
        if snapshot:
            for pending in state["documents"]:
                if pending.get("state") in {"VISUAL_QUEUED", "CACHE_CANDIDATE"}:
                    pending["state"] = "VISUAL_QUEUED"
                    _append_error(pending, "EXISTING_HWP_PROCESS")
            _touch_state(state, forced_status="RECOVERY_REQUIRED")
            atomic_write_json(target, state)
            append_journal(target, "burst-paused-existing-hwp", processCount=len(snapshot))
            _commit_lease_release(
                target,
                state,
                owner_nonce,
                "burst-paused-existing-hwp-releasing",
            )
            return {
                "ok": True,
                "command": "burst-review",
                "status": state["status"],
                "summary": state["summary"],
                "receiptId": document["receiptId"],
            }

        next_document = _next_live_document(state)
        if next_document is None:
            _commit_lease_release(
                target,
                state,
                owner_nonce,
                "burst-complete-releasing",
            )
            append_journal(target, "burst-complete", summary=state["summary"])
        else:
            _open_next_live(state, target, owner_nonce, Path(state["burst"]["hwpExe"]) if state["burst"].get("hwpExe") else None, next_document)
        append_journal(target, "burst-review-recorded", label=document["label"], receiptId=document["receiptId"])
        return {
            "ok": True,
            "command": "burst-review",
            "status": state["status"],
            "summary": state["summary"],
            "receiptId": document["receiptId"],
            "currentLabel": next_document.get("label") if next_document else None,
        }


def recover(
    state_path: Path,
    *,
    confirm_stale: bool,
    stale_after_seconds: int = DEFAULT_STALE_AFTER_SECONDS,
) -> dict[str, Any]:
    if not confirm_stale:
        raise OrchestratorError("RECOVER_REQUIRES_CONFIRM_STALE")
    if stale_after_seconds <= 0:
        raise OrchestratorError("stale-after-seconds must be positive")
    target = state_path.expanduser().resolve(strict=False)
    with exclusive_state_lock(target, "recover"):
        state = load_state(target)
        if not burst_lock_path(target).exists():
            if not state.get("burst", {}).get("releasePending"):
                raise OrchestratorError("BURST_LEASE_MISSING")
            state["burst"] = _empty_burst()
            _touch_state(state)
            atomic_write_json(target, state)
            append_journal(target, "recover-release-finalized", resetDocuments=0)
            return {
                "ok": True,
                "command": "recover",
                "status": state["status"],
                "summary": state["summary"],
                "resetDocuments": 0,
                "finalizedRelease": True,
            }
        lease = _read_lease(target)
        if lease.get("batchNonce") != state.get("batchNonce"):
            raise OrchestratorError("BURST_BATCH_NONCE_MISMATCH")
        heartbeat = parse_timestamp(lease.get("heartbeatAt"))
        if heartbeat is None:
            raise OrchestratorError("BURST_HEARTBEAT_INVALID")
        if datetime.now(timezone.utc) - heartbeat <= timedelta(seconds=stale_after_seconds):
            raise OrchestratorError("BURST_LEASE_NOT_STALE")
        reset_count = 0
        for document in state["documents"]:
            if document.get("state") in RESET_ON_RECOVER:
                document["state"] = "GATE_PENDING"
                document["gateResult"] = None
                document["cacheCandidate"] = None
                document["receiptEvaluation"] = None
                document["openerResult"] = None
                document["reviewDraft"] = None
                document["receiptId"] = None
                _append_error(document, "RECOVERED_REQUIRES_PREPARE")
                reset_count += 1
        state["burst"] = _empty_burst()
        _touch_state(state)
        atomic_write_json(target, state)
        try:
            burst_lock_path(target).unlink()
        except FileNotFoundError as exc:
            raise OrchestratorError("BURST_LEASE_MISSING_DURING_RECOVER") from exc
        append_journal(target, "recover", resetDocuments=reset_count)
        return {
            "ok": True,
            "command": "recover",
            "status": state["status"],
            "summary": state["summary"],
            "resetDocuments": reset_count,
        }


def _reason_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, Mapping):
        message = value.get("message")
        if isinstance(message, str) and message.strip():
            return message.strip()
    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
    except (TypeError, ValueError):
        return str(value)


def _reason_items(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        entries: Sequence[object] = value
    else:
        entries = [value]
    items = [text for text in (_reason_text(entry) for entry in entries) if text]
    return items


def _finding_text(finding: object) -> str:
    if not isinstance(finding, Mapping):
        return _reason_text(finding)
    code = str(finding.get("code") or "").strip()
    message = finding.get("message")
    if isinstance(message, str) and message.strip():
        return f"{code}: {message.strip()}" if code else message.strip()
    if code:
        return code
    return _reason_text(finding)


def _clip_reason(text: str) -> str:
    if len(text) <= REASON_MAX_CHARS:
        return text
    return text[: REASON_MAX_CHARS - 3] + "..."


def _bounded_reasons(items: Sequence[str]) -> list[str]:
    unique: list[str] = []
    for item in items:
        if item and item not in unique:
            unique.append(item)
    if not unique:
        return []
    if len(unique) > REASON_MAX_ITEMS:
        remaining = len(unique) - (REASON_MAX_ITEMS - 1)
        unique = unique[: REASON_MAX_ITEMS - 1] + [f"... and {remaining} more"]
    return [_clip_reason(item) for item in unique]


def _gate_reasons(gate: object) -> list[str]:
    """Read the rejection reasons already stored in one gate result."""

    if not isinstance(gate, Mapping):
        return []
    reasons: list[str] = []

    plan_validation = gate.get("planValidation")
    if isinstance(plan_validation, Mapping):
        reasons.extend(_reason_items(plan_validation.get("errors")))
        reasons.extend(_reason_items(plan_validation.get("error")))

    file_report = gate.get("file")
    if isinstance(file_report, Mapping):
        status = file_report.get("status")
        if isinstance(status, str) and status.strip() and status.strip() != "read":
            reasons.append(status.strip())
        reasons.extend(_reason_items(file_report.get("error")))

    layout_lint = gate.get("layoutLint")
    if isinstance(layout_lint, Mapping):
        findings = layout_lint.get("findings")
        entries: Sequence[object] = (
            findings if isinstance(findings, (list, tuple)) else [findings]
        )
        for finding in entries:
            # Lint reports carry warnings even when they pass; warnings never reject a document.
            if (
                isinstance(finding, Mapping)
                and str(finding.get("severity") or "").strip().lower() == "warning"
            ):
                continue
            text = _finding_text(finding)
            if text:
                reasons.append(text)
        reasons.extend(_reason_items(layout_lint.get("error")))

    safety = gate.get("editorOpenSafety")
    if isinstance(safety, Mapping):
        reasons.extend(_reason_items(safety.get("errors")))
        reasons.extend(_reason_items(safety.get("error")))
        package = safety.get("validatePackage")
        if isinstance(package, Mapping):
            reasons.extend(_reason_items(package.get("blockingErrors")))
            reasons.extend(_reason_items(package.get("errors")))
        document_report = safety.get("validateDocument")
        if isinstance(document_report, Mapping):
            reasons.extend(_reason_items(document_report.get("errors")))
        reopen = safety.get("reopen")
        if isinstance(reopen, Mapping):
            reasons.extend(_reason_items(reopen.get("error")))

    return _bounded_reasons(reasons)


def status_payload(state: Mapping[str, Any]) -> dict[str, Any]:
    documents = []
    for document in state.get("documents", []):
        if not isinstance(document, Mapping):
            continue
        entry = {
            "label": document.get("label"),
            "state": document.get("state"),
            "errorCodes": list(document.get("errors", []))
            if isinstance(document.get("errors"), list)
            else [],
        }
        if document.get("state") == "GATED_REJECT":
            entry["reasons"] = _gate_reasons(document.get("gateResult"))
        documents.append(entry)
    burst = state.get("burst", {})
    return {
        "ok": True,
        "command": "status",
        "batchId": state.get("batchId"),
        "status": state.get("status"),
        "summary": state.get("summary") or _summary(state.get("documents", [])),
        "documents": documents,
        "burst": {
            "leaseHeld": bool(burst.get("ownerNonce")) or False,
            "reviewPending": next(
                (item.get("label") for item in state.get("documents", []) if item.get("state") == "REVIEW_PENDING"),
                None,
            ),
        },
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    enqueue_parser = subparsers.add_parser("enqueue")
    enqueue_parser.add_argument("--manifest", type=Path, required=True)
    enqueue_parser.add_argument("--state", type=Path, required=True)
    enqueue_parser.add_argument("--submission", action="store_true")
    enqueue_parser.add_argument("--receipt-store", type=Path)
    enqueue_parser.add_argument("--allow-receipt-inheritance", action="store_true")
    enqueue_parser.add_argument("--review-scope", default=DEFAULT_REVIEW_SCOPE)

    prepare_parser = subparsers.add_parser("prepare")
    prepare_parser.add_argument("--state", type=Path, required=True)

    burst_start_parser = subparsers.add_parser("burst-start")
    burst_start_parser.add_argument("--state", type=Path, required=True)
    burst_start_parser.add_argument("--hwp-exe", type=Path)

    burst_review_parser = subparsers.add_parser("burst-review")
    burst_review_parser.add_argument("--state", type=Path, required=True)
    burst_review_parser.add_argument("--owner-nonce", required=True)
    burst_review_parser.add_argument("--visual-status", choices=("pass", "fail"), required=True)
    burst_review_parser.add_argument("--window-title-matched", action="store_true")
    burst_review_parser.add_argument("--page-view", action="append", nargs="+", default=[])
    burst_review_parser.add_argument("--evidence", action="append", nargs="+", default=[])

    status_parser = subparsers.add_parser("status")
    status_parser.add_argument("--state", type=Path, required=True)

    recover_parser = subparsers.add_parser("recover")
    recover_parser.add_argument("--state", type=Path, required=True)
    recover_parser.add_argument("--confirm-stale", action="store_true")
    recover_parser.add_argument("--stale-after-seconds", type=int, default=DEFAULT_STALE_AFTER_SECONDS)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "enqueue":
            result = enqueue(
                args.manifest,
                args.state,
                submission=args.submission,
                receipt_store=args.receipt_store,
                allow_receipt_inheritance=args.allow_receipt_inheritance,
                review_scope=args.review_scope,
            )
        elif args.command == "prepare":
            result = prepare(args.state)
        elif args.command == "burst-start":
            result = burst_start(args.state, args.hwp_exe)
        elif args.command == "burst-review":
            result = burst_review(
                args.state,
                args.owner_nonce,
                args.visual_status,
                window_title_matched=args.window_title_matched,
                page_views=args.page_view,
                evidence_paths=args.evidence,
            )
        elif args.command == "status":
            result = status_payload(load_state(args.state))
        else:
            result = recover(
                args.state,
                confirm_stale=args.confirm_stale,
                stale_after_seconds=args.stale_after_seconds,
            )
    except (OrchestratorError, OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
