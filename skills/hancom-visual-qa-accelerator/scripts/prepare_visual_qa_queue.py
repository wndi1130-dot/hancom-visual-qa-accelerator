#!/usr/bin/env python3
"""Batch-gate HWPX files before the final Hancom visual-QA pass."""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import logging
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import hwpx
from hwpx import authoring, layout
from hwpx.tools.package_validator import validate_editor_open_safety

from visual_qa_receipts import (
    DEFAULT_TTL_DAYS,
    canonical_json_sha256,
    load_store,
    make_receipt_key,
    select_inheritable_receipt,
)


EXPECTED_HWPX_VERSION = "2.24.0"
MANIFEST_SCHEMA = "hancom.visual_qa_jobs.v1"
QUEUE_SCHEMA = "hancom.visual_qa_queue.v1"
GATE_SCRIPT_FILES = (
    "prepare_visual_qa_queue.py",
    "start_hancom_visual_qa.py",
    "visual_qa_receipts.py",
)


class ExpectedOpcFallbackFilter(logging.Filter):
    """Drop only the three documented, non-actionable OPC fallback warnings."""

    PREFIXES = (
        "manifest에서 masterPage를 찾지 못해 파일명 탐색 fallback을 사용합니다.",
        "manifest에서 history를 찾지 못해 파일명 탐색 fallback을 사용합니다.",
        "manifest에서 version 파트를 찾지 못해 기본 경로 fallback을 사용합니다:",
    )

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name != "hwpx.opc.package":
            return True
        message = record.getMessage()
        return not any(message.startswith(prefix) for prefix in self.PREFIXES)


def suppress_expected_opc_fallback_warnings() -> None:
    logger = logging.getLogger("hwpx.opc.package")
    if not any(isinstance(item, ExpectedOpcFallbackFilter) for item in logger.filters):
        logger.addFilter(ExpectedOpcFallbackFilter())


@dataclass(slots=True)
class Job:
    label: str
    path: Path
    plan: Mapping[str, Any] | None = None
    plan_source: str | None = None
    plan_error: str | None = None


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if hasattr(value, "to_dict"):
        return jsonable(value.to_dict())
    if dataclasses.is_dataclass(value):
        return jsonable(dataclasses.asdict(value))
    if isinstance(value, Mapping):
        return {str(key): jsonable(child) for key, child in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [jsonable(child) for child in value]
    if isinstance(value, Path):
        return str(value)
    return str(value)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().upper()


def script_bundle_sha256() -> str:
    scripts_dir = Path(__file__).resolve().parent
    digest = hashlib.sha256()
    for name in GATE_SCRIPT_FILES:
        path = scripts_dir / name
        if not path.is_file():
            raise ValueError(f"gate script is missing: {path}")
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest().upper()


def receipt_key_fields(
    item: Mapping[str, Any],
    *,
    installed_version: str,
    gate_script_sha256: str,
    environment_fingerprint: str,
    review_scope: str,
) -> dict[str, Any]:
    return {
        "fileSha256": item.get("file", {}).get("sha256"),
        "planSha256": item.get("planValidation", {}).get("sha256"),
        "pythonHwpxVersion": installed_version,
        "gateScriptSha256": gate_script_sha256,
        "environmentFingerprint": environment_fingerprint,
        "reviewScope": review_scope,
    }


def resolve_path(value: str, *, base: Path) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = base / path
    return path.resolve(strict=False)


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError as exc:
        raise ValueError(f"JSON file not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"Invalid JSON at {path}:{exc.lineno}:{exc.colno}: {exc.msg}"
        ) from exc


def jobs_from_manifest(path: Path) -> list[Job]:
    manifest = read_json(path)
    if not isinstance(manifest, Mapping):
        raise ValueError("Manifest must be a JSON object")
    if manifest.get("schemaVersion") != MANIFEST_SCHEMA:
        raise ValueError(f"manifest.schemaVersion must be {MANIFEST_SCHEMA!r}")
    documents = manifest.get("documents")
    if not isinstance(documents, list) or not documents:
        raise ValueError("manifest.documents must be a non-empty list")

    base = path.resolve().parent
    jobs: list[Job] = []
    for index, raw in enumerate(documents):
        if not isinstance(raw, Mapping):
            raise ValueError(f"manifest.documents[{index}] must be an object")
        raw_path = raw.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise ValueError(f"manifest.documents[{index}].path must be a string")
        document_path = resolve_path(raw_path, base=base)
        label = str(raw.get("label") or document_path.name)

        embedded_plan = raw.get("plan")
        raw_plan_path = raw.get("planPath")
        if embedded_plan is not None and raw_plan_path is not None:
            raise ValueError(
                f"manifest.documents[{index}] cannot contain both plan and planPath"
            )

        plan: Mapping[str, Any] | None = None
        plan_source: str | None = None
        plan_error: str | None = None
        if embedded_plan is not None:
            plan_source = "embedded"
            if isinstance(embedded_plan, Mapping):
                plan = embedded_plan
            else:
                plan_error = "embedded plan must be an object"
        elif raw_plan_path is not None:
            if not isinstance(raw_plan_path, str) or not raw_plan_path.strip():
                plan_error = "planPath must be a non-empty string"
            else:
                plan_path = resolve_path(raw_plan_path, base=base)
                plan_source = str(plan_path)
                try:
                    loaded_plan = read_json(plan_path)
                    if isinstance(loaded_plan, Mapping):
                        plan = loaded_plan
                    else:
                        plan_error = "plan JSON must be an object"
                except ValueError as exc:
                    plan_error = str(exc)

        jobs.append(
            Job(
                label=label,
                path=document_path,
                plan=plan,
                plan_source=plan_source,
                plan_error=plan_error,
            )
        )
    return jobs


def jobs_from_files(files: list[str]) -> list[Job]:
    base = Path.cwd()
    return [
        Job(label=Path(raw).name, path=resolve_path(raw, base=base))
        for raw in files
    ]


def append_once(items: list[str], value: str) -> None:
    if value not in items:
        items.append(value)


def compact_safety(report: Any) -> dict[str, Any]:
    data = jsonable(report)
    if not isinstance(data, Mapping):
        return {"ok": bool(getattr(report, "ok", False)), "detail": data}
    compact: dict[str, Any] = {
        "ok": bool(data.get("ok")),
        "summary": data.get("summary"),
    }
    for key in ("validatePackage", "validateDocument", "reopen"):
        if key in data:
            compact[key] = data[key]
    return compact


def validate_job(job: Job, *, require_plan: bool) -> dict[str, Any]:
    failure_codes: list[str] = []
    result: dict[str, Any] = {
        "label": job.label,
        "path": str(job.path),
        "expectedWindowTitlePrefix": job.path.name,
    }

    if job.plan_error:
        result["planValidation"] = {
            "status": "error",
            "ok": False,
            "source": job.plan_source,
            "sha256": None,
            "error": job.plan_error,
        }
        append_once(failure_codes, "PLAN_LOAD_ERROR")
    elif job.plan is not None:
        try:
            report = authoring.validate_document_plan(job.plan)
            report_data = jsonable(report)
            result["planValidation"] = {
                "status": "pass" if report.ok else "fail",
                "ok": bool(report.ok),
                "source": job.plan_source,
                "sha256": canonical_json_sha256(job.plan),
                "errors": report_data.get("errors", []) if isinstance(report_data, Mapping) else [],
                "warnings": report_data.get("warnings", []) if isinstance(report_data, Mapping) else [],
                "issues": report_data.get("issues", []) if isinstance(report_data, Mapping) else [],
            }
            if not report.ok:
                append_once(failure_codes, "PLAN_VALIDATION_FAILED")
        except Exception as exc:  # keep one bad job from hiding the remaining queue
            result["planValidation"] = {
                "status": "error",
                "ok": False,
                "source": job.plan_source,
                "sha256": canonical_json_sha256(job.plan),
                "error": f"{type(exc).__name__}: {exc}",
            }
            append_once(failure_codes, "PLAN_VALIDATION_EXCEPTION")
    else:
        result["planValidation"] = {
            "status": "required_missing" if require_plan else "not_supplied",
            "ok": False if require_plan else None,
            "source": None,
            "sha256": None,
        }
        if require_plan:
            append_once(failure_codes, "PLAN_REQUIRED")

    if not job.path.exists():
        result["file"] = {"status": "missing"}
        result["layoutLint"] = {"status": "not_run", "ok": None}
        result["editorOpenSafety"] = {"status": "not_run", "ok": None}
        append_once(failure_codes, "FILE_NOT_FOUND")
    elif not job.path.is_file():
        result["file"] = {"status": "not_file"}
        result["layoutLint"] = {"status": "not_run", "ok": None}
        result["editorOpenSafety"] = {"status": "not_run", "ok": None}
        append_once(failure_codes, "NOT_A_FILE")
    elif job.path.suffix.lower() != ".hwpx":
        result["file"] = {"status": "wrong_extension"}
        result["layoutLint"] = {"status": "not_run", "ok": None}
        result["editorOpenSafety"] = {"status": "not_run", "ok": None}
        append_once(failure_codes, "NOT_HWPX")
    else:
        try:
            data = job.path.read_bytes()
        except Exception as exc:
            result["file"] = {
                "status": "read_error",
                "error": f"{type(exc).__name__}: {exc}",
            }
            result["layoutLint"] = {"status": "not_run", "ok": None}
            result["editorOpenSafety"] = {"status": "not_run", "ok": None}
            append_once(failure_codes, "FILE_READ_ERROR")
            result["failureCodes"] = failure_codes
            result["eligibleForVisualQa"] = False
            result["visualStatus"] = "not_eligible"
            return result
        result["file"] = {
            "status": "read",
            "size": len(data),
            "sha256": sha256_bytes(data),
        }

        try:
            lint_report = layout.lint_layout(data)
            lint_data = jsonable(lint_report)
            findings = lint_data.get("findings", []) if isinstance(lint_data, Mapping) else []
            finding_codes = [
                str(item.get("code"))
                for item in findings
                if isinstance(item, Mapping) and item.get("code")
            ]
            result["layoutLint"] = {
                "status": "pass" if lint_report.ok else "fail",
                "ok": bool(lint_report.ok),
                "findingCount": len(findings),
                "findingCodes": finding_codes,
                "findings": findings,
            }
            if not lint_report.ok:
                append_once(failure_codes, "LAYOUT_LINT_FAILED")
        except Exception as exc:
            result["layoutLint"] = {
                "status": "error",
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
            }
            append_once(failure_codes, "LAYOUT_LINT_EXCEPTION")

        try:
            safety_report = validate_editor_open_safety(job.path)
            result["editorOpenSafety"] = {
                "status": "pass" if safety_report.ok else "fail",
                **compact_safety(safety_report),
            }
            if not safety_report.ok:
                append_once(failure_codes, "EDITOR_OPEN_SAFETY_FAILED")
        except Exception as exc:
            result["editorOpenSafety"] = {
                "status": "error",
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
            }
            append_once(failure_codes, "EDITOR_OPEN_SAFETY_EXCEPTION")

    result["failureCodes"] = failure_codes
    result["eligibleForVisualQa"] = not failure_codes
    result["visualStatus"] = "pending" if not failure_codes else "not_eligible"
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Run non-GUI HWPX gates in one batch and write only passing files "
            "to a final Hancom visual-QA queue."
        )
    )
    parser.add_argument("files", nargs="*", help="HWPX files to gate")
    parser.add_argument("--manifest", type=Path, help="JSON job manifest")
    parser.add_argument("--output", type=Path, required=True, help="Queue report JSON")
    parser.add_argument(
        "--require-plan",
        action="store_true",
        help="Reject any job without a plan or planPath in the manifest",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Print only one compact summary line",
    )
    parser.add_argument(
        "--receipt-store",
        type=Path,
        help="Optional hancom.visual_qa_receipts.v1 store",
    )
    parser.add_argument(
        "--allow-receipt-inheritance",
        action="store_true",
        help="In non-submission work, inherit a matching live visual receipt",
    )
    parser.add_argument(
        "--submission",
        action="store_true",
        help="Force a live Hancom review even when a receipt matches",
    )
    parser.add_argument(
        "--environment-fingerprint",
        help="Fingerprint from the direct-open environment preflight",
    )
    parser.add_argument(
        "--review-scope",
        default="all-required-pages",
        help="Stable visual-review scope included in the receipt key",
    )
    parser.add_argument(
        "--receipt-ttl-days",
        type=int,
        default=DEFAULT_TTL_DAYS,
        help=f"Maximum inherited receipt age (default: {DEFAULT_TTL_DAYS} days)",
    )
    return parser


def write_report(path: Path, report: Mapping[str, Any]) -> None:
    path = path.resolve(strict=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    if args.manifest and args.files:
        parser.error("Use either positional files or --manifest, not both")
    if not args.manifest and not args.files:
        parser.error("Provide at least one HWPX file or --manifest")
    if args.receipt_ttl_days < 1:
        parser.error("--receipt-ttl-days must be positive")
    if not isinstance(args.review_scope, str) or not args.review_scope.strip():
        parser.error("--review-scope must be a non-empty string")
    if args.allow_receipt_inheritance and args.submission:
        parser.error("--submission cannot be combined with --allow-receipt-inheritance")
    if args.allow_receipt_inheritance and args.receipt_store is None:
        parser.error("--allow-receipt-inheritance requires --receipt-store")
    if args.allow_receipt_inheritance and not str(
        args.environment_fingerprint or ""
    ).strip():
        parser.error("--allow-receipt-inheritance requires --environment-fingerprint")
    if args.environment_fingerprint is not None:
        candidate = str(args.environment_fingerprint).strip()
        if candidate.lower() == "not-supplied":
            parser.error("--environment-fingerprint cannot be the reserved value not-supplied")
        if len(candidate) != 64:
            parser.error("--environment-fingerprint must be 64 hex characters")
        try:
            int(candidate, 16)
        except ValueError:
            parser.error("--environment-fingerprint must be hexadecimal")

    installed_version = str(getattr(hwpx, "__version__", "unknown"))
    if installed_version != EXPECTED_HWPX_VERSION:
        print(
            f"FATAL python-hwpx version {installed_version}; "
            f"expected {EXPECTED_HWPX_VERSION}",
            file=sys.stderr,
        )
        return 2

    suppress_expected_opc_fallback_warnings()

    try:
        jobs = (
            jobs_from_manifest(args.manifest.resolve())
            if args.manifest
            else jobs_from_files(args.files)
        )
        receipt_store_path = (
            args.receipt_store.resolve(strict=False) if args.receipt_store else None
        )
        receipt_store = load_store(receipt_store_path)
    except ValueError as exc:
        print(f"FATAL {exc}", file=sys.stderr)
        return 2

    documents = [validate_job(job, require_plan=args.require_plan) for job in jobs]
    try:
        gate_script_sha256 = script_bundle_sha256()
    except ValueError as exc:
        print(f"FATAL {exc}", file=sys.stderr)
        return 2
    environment_fingerprint = str(
        args.environment_fingerprint or "not-supplied"
    ).strip()
    review_scope = args.review_scope.strip()
    visual_queue: list[dict[str, Any]] = []
    inherited_receipts: list[dict[str, Any]] = []
    for item in documents:
        if not item["eligibleForVisualQa"]:
            continue
        key_fields = receipt_key_fields(
            item,
            installed_version=installed_version,
            gate_script_sha256=gate_script_sha256,
            environment_fingerprint=environment_fingerprint,
            review_scope=review_scope,
        )
        key = make_receipt_key(key_fields)
        item["receiptKeyFields"] = key_fields
        item["receiptKey"] = key
        if args.allow_receipt_inheritance:
            evaluation = select_inheritable_receipt(
                receipt_store,
                key,
                ttl_days=args.receipt_ttl_days,
            )
        elif args.submission:
            evaluation = {
                "status": "disabled",
                "reason": "SUBMISSION_REQUIRES_LIVE_REVIEW",
            }
        else:
            evaluation = {
                "status": "disabled",
                "reason": "INHERITANCE_NOT_REQUESTED",
            }
        item["receiptEvaluation"] = evaluation
        queue_item = {
            "label": item["label"],
            "path": item["path"],
            "expectedWindowTitlePrefix": item["expectedWindowTitlePrefix"],
            "sha256": item.get("file", {}).get("sha256"),
            "receiptKey": key,
            "receiptKeyFields": key_fields,
        }
        if evaluation.get("status") == "hit":
            item["visualStatus"] = "inherited_pass"
            queue_item["visualStatus"] = "inherited_pass"
            queue_item["receipt"] = evaluation
            inherited_receipts.append(queue_item)
        else:
            item["visualStatus"] = "pending"
            queue_item["visualStatus"] = "pending"
            visual_queue.append(queue_item)

    eligible_count = sum(1 for item in documents if item["eligibleForVisualQa"])
    rejected = len(documents) - eligible_count
    cached_count = len(inherited_receipts)
    report = {
        "schemaVersion": QUEUE_SCHEMA,
        "generatedAt": utc_now(),
        "pythonHwpxVersion": installed_version,
        "gateScriptSha256": gate_script_sha256,
        "environmentFingerprint": environment_fingerprint,
        "reviewScope": review_scope,
        "submissionMode": bool(args.submission),
        "receiptInheritanceRequested": bool(args.allow_receipt_inheritance),
        "receiptStore": str(receipt_store_path) if receipt_store_path else None,
        "ok": rejected == 0,
        "capturePolicy": {
            "intermediateScreenshotsDefault": 0,
            "directOpenCalibrationScreenshotsMaximum": 0,
            "launcherFallbackCalibrationScreenshotsMaximum": 1,
            "finalRule": (
                "Capture only the opened final document views required for visual QA; "
                "expand to all changed or submission-critical pages when one view is insufficient."
            ),
        },
        "summary": {
            "total": len(documents),
            "eligible": eligible_count,
            "rejected": rejected,
            "cached": cached_count,
            "liveReview": len(visual_queue),
        },
        "documents": documents,
        "visualQueue": visual_queue,
        "inheritedVisualReceipts": inherited_receipts,
    }
    output_path = args.output.resolve(strict=False)
    write_report(output_path, report)

    print(
        f"QUEUE total={len(documents)} eligible={eligible_count} "
        f"rejected={rejected} cached={cached_count} "
        f"live={len(visual_queue)} output={output_path}"
    )
    if not args.quiet:
        for item in documents:
            if item["eligibleForVisualQa"]:
                status = "CACHED" if item["visualStatus"] == "inherited_pass" else "PASS"
                print(f"{status} {item['label']} | {item['path']}")
            else:
                codes = ",".join(item["failureCodes"])
                print(f"REJECT {item['label']} | {codes} | {item['path']}")
    return 0 if rejected == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
