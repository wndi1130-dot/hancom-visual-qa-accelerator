#!/usr/bin/env python3
"""Record and evaluate durable Hancom visual-QA receipts."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


RECEIPT_SCHEMA = "hancom.visual_qa_receipts.v1"
REVIEW_SCHEMA = "hancom.visual_qa_review.v1"
DEFAULT_TTL_DAYS = 14
EVIDENCE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def isoformat(value: datetime) -> str:
    return value.astimezone(timezone.utc).replace(microsecond=0).isoformat()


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


def canonical_json_sha256(value: object) -> str:
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest().upper()


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().upper()


def make_receipt_key(fields: Mapping[str, Any]) -> str:
    return canonical_json_sha256(dict(fields))


def empty_store() -> dict[str, Any]:
    return {"schemaVersion": RECEIPT_SCHEMA, "receipts": []}


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError as exc:
        raise ValueError(f"JSON file not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"Invalid JSON at {path}:{exc.lineno}:{exc.colno}: {exc.msg}"
        ) from exc


def load_store(path: Path | None) -> dict[str, Any]:
    if path is None or not path.exists():
        return empty_store()
    data = read_json(path)
    if not isinstance(data, Mapping):
        raise ValueError("receipt store must be a JSON object")
    if data.get("schemaVersion") != RECEIPT_SCHEMA:
        raise ValueError(f"receipt store schemaVersion must be {RECEIPT_SCHEMA!r}")
    receipts = data.get("receipts")
    if not isinstance(receipts, list):
        raise ValueError("receipt store receipts must be an array")
    return {"schemaVersion": RECEIPT_SCHEMA, "receipts": receipts}


def write_json_atomic(path: Path, value: Mapping[str, Any]) -> None:
    target = path.resolve(strict=False)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary.replace(target)


def evidence_state(receipt: Mapping[str, Any]) -> dict[str, Any]:
    raw_paths = receipt.get("evidencePaths")
    raw_hashes = receipt.get("evidenceSha256")
    if not isinstance(raw_paths, list) or not raw_paths:
        return {"ok": False, "missing": [], "hashMismatches": ["NO_EVIDENCE_PATHS"]}
    missing: list[str] = []
    hash_mismatches: list[dict[str, str | None]] = []
    for raw in raw_paths:
        if not isinstance(raw, str) or not raw.strip():
            missing.append(str(raw))
            continue
        path = Path(raw)
        if path.suffix.lower() not in EVIDENCE_SUFFIXES or not path.is_file():
            missing.append(str(path))
            continue
        expected = raw_hashes.get(str(path)) if isinstance(raw_hashes, Mapping) else None
        actual = file_sha256(path)
        if not isinstance(expected, str) or expected.upper() != actual:
            hash_mismatches.append(
                {"path": str(path), "expected": expected, "actual": actual}
            )
    return {
        "ok": not missing and not hash_mismatches,
        "missing": missing,
        "hashMismatches": hash_mismatches,
    }


def select_inheritable_receipt(
    store: Mapping[str, Any],
    key: str,
    *,
    ttl_days: int = DEFAULT_TTL_DAYS,
    now: datetime | None = None,
) -> dict[str, Any]:
    current = now or utc_now()
    candidates = [
        item
        for item in store.get("receipts", [])
        if isinstance(item, Mapping)
        and item.get("key") == key
        and item.get("visualStatus") == "pass"
    ]
    if not candidates:
        return {"status": "miss", "reason": "NO_MATCHING_RECEIPT"}

    def reviewed_at(item: Mapping[str, Any]) -> datetime:
        return parse_timestamp(item.get("reviewedAt")) or datetime.min.replace(
            tzinfo=timezone.utc
        )

    receipt = max(candidates, key=reviewed_at)
    reviewed = parse_timestamp(receipt.get("reviewedAt"))
    if reviewed is None:
        return {"status": "miss", "reason": "INVALID_REVIEW_TIMESTAMP"}
    recorded_expiry = parse_timestamp(receipt.get("expiresAt"))
    policy_expiry = reviewed + timedelta(days=ttl_days)
    effective_expiry = min(recorded_expiry, policy_expiry) if recorded_expiry else policy_expiry
    if current > effective_expiry:
        return {
            "status": "miss",
            "reason": "RECEIPT_EXPIRED",
            "receiptId": receipt.get("receiptId"),
            "expiresAt": isoformat(effective_expiry),
        }
    evidence = evidence_state(receipt)
    if evidence["missing"]:
        return {
            "status": "miss",
            "reason": "EVIDENCE_MISSING",
            "receiptId": receipt.get("receiptId"),
            "missingEvidence": evidence["missing"],
        }
    if evidence["hashMismatches"]:
        return {
            "status": "miss",
            "reason": "EVIDENCE_HASH_MISMATCH",
            "receiptId": receipt.get("receiptId"),
            "hashMismatches": evidence["hashMismatches"],
        }
    return {
        "status": "hit",
        "reason": "MATCHING_LIVE_RECEIPT",
        "receiptId": receipt.get("receiptId"),
        "reviewedAt": receipt.get("reviewedAt"),
        "expiresAt": isoformat(effective_expiry),
        "evidencePaths": list(receipt.get("evidencePaths", [])),
        "evidenceSha256": dict(receipt.get("evidenceSha256", {})),
    }


def resolve_evidence_paths(raw_paths: object, *, base: Path) -> list[str]:
    if not isinstance(raw_paths, list) or not raw_paths:
        raise ValueError("pass review requires at least one evidencePaths entry")
    resolved: list[str] = []
    for index, raw in enumerate(raw_paths):
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError(f"evidencePaths[{index}] must be a non-empty string")
        path = Path(raw).expanduser()
        if not path.is_absolute():
            path = base / path
        path = path.resolve(strict=False)
        if path.suffix.lower() not in EVIDENCE_SUFFIXES:
            raise ValueError(f"evidence is not a supported image: {path}")
        if not path.is_file():
            raise ValueError(f"evidence image not found: {path}")
        resolved.append(str(path))
    return resolved


def page_views(value: object) -> list[str]:
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    if isinstance(value, list) and value and all(isinstance(item, str) and item.strip() for item in value):
        return [item.strip() for item in value]
    raise ValueError("pageViewsChecked must be a non-empty string or string array")


def record_receipts(
    *,
    queue_path: Path,
    review_path: Path,
    store_path: Path,
    completed_output: Path | None,
    ttl_days: int,
) -> dict[str, Any]:
    queue = read_json(queue_path)
    review = read_json(review_path)
    if not isinstance(queue, Mapping) or not str(queue.get("schemaVersion", "")).startswith(
        "hancom.visual_qa_queue."
    ):
        raise ValueError("queue has an unsupported schemaVersion")
    if not isinstance(review, Mapping) or review.get("schemaVersion") != REVIEW_SCHEMA:
        raise ValueError(f"review.schemaVersion must be {REVIEW_SCHEMA!r}")
    documents = queue.get("documents")
    reviews = review.get("documents")
    if not isinstance(documents, list) or not isinstance(reviews, list) or not reviews:
        raise ValueError("queue and review documents must be non-empty arrays")
    queue_generated = parse_timestamp(queue.get("generatedAt"))
    if queue_generated is None:
        raise ValueError("queue.generatedAt must be a valid timestamp")

    queue_index: dict[tuple[str, str], dict[str, Any]] = {}
    for item in documents:
        if not isinstance(item, dict):
            continue
        key = (str(item.get("label")), str(Path(str(item.get("path"))).resolve(strict=False)))
        queue_index[key] = item

    staged: list[dict[str, Any]] = []
    completed_updates: list[tuple[dict[str, Any], dict[str, Any]]] = []
    evidence_base = review_path.resolve().parent
    reviewed_default = utc_now()
    seen_evidence_paths: set[str] = set()
    seen_evidence_hashes: dict[str, str] = {}
    for index, raw in enumerate(reviews):
        if not isinstance(raw, Mapping):
            raise ValueError(f"review.documents[{index}] must be an object")
        label = str(raw.get("label") or "")
        raw_path = raw.get("path")
        if not label or not isinstance(raw_path, str) or not raw_path.strip():
            raise ValueError(f"review.documents[{index}] needs label and path")
        path = Path(raw_path).expanduser().resolve(strict=False)
        queue_item = queue_index.get((label, str(path)))
        if queue_item is None:
            raise ValueError(f"review document not found in queue: {label} {path}")
        if queue_item.get("visualStatus") != "pending":
            raise ValueError(f"receipt can only record a pending live review: {label}")
        if raw.get("visualStatus") != "pass":
            raise ValueError(f"receipt can only record visualStatus=pass: {label}")
        if raw.get("windowTitleMatched") is not True:
            raise ValueError(f"windowTitleMatched must be true: {label}")
        expected_sha = str(queue_item.get("file", {}).get("sha256") or "")
        if not expected_sha or not path.is_file():
            raise ValueError(f"queue file evidence missing: {label}")
        current_sha = file_sha256(path)
        if current_sha != expected_sha:
            raise ValueError(
                f"TOCTOU sha mismatch for {label}: expected {expected_sha}, got {current_sha}"
            )
        key_value = queue_item.get("receiptKey")
        key_fields = queue_item.get("receiptKeyFields")
        if not isinstance(key_value, str) or not isinstance(key_fields, Mapping):
            raise ValueError(f"queue lacks receipt key fields: {label}")
        if make_receipt_key(key_fields) != key_value:
            raise ValueError(f"queue receipt key is inconsistent: {label}")
        expected_environment = str(key_fields.get("environmentFingerprint") or "").upper()
        if expected_environment == "NOT-SUPPLIED" or len(expected_environment) != 64:
            raise ValueError(f"queue lacks a bound environment fingerprint: {label}")
        try:
            int(expected_environment, 16)
        except ValueError as exc:
            raise ValueError(f"queue environment fingerprint is not hexadecimal: {label}") from exc
        observed_environment = str(raw.get("environmentFingerprint") or "").upper()
        if observed_environment != expected_environment:
            raise ValueError(
                f"environment fingerprint mismatch for {label}: "
                f"expected {expected_environment}, got {observed_environment or 'missing'}"
            )
        evidence_paths = resolve_evidence_paths(raw.get("evidencePaths"), base=evidence_base)
        duplicates = sorted(set(evidence_paths) & seen_evidence_paths)
        if duplicates:
            raise ValueError(
                f"evidence image reused across review documents: {', '.join(duplicates)}"
            )
        seen_evidence_paths.update(evidence_paths)
        evidence_sha256 = {
            evidence_path: file_sha256(Path(evidence_path))
            for evidence_path in evidence_paths
        }
        duplicate_hashes = {
            digest: seen_evidence_hashes[digest]
            for digest in evidence_sha256.values()
            if digest in seen_evidence_hashes
        }
        if duplicate_hashes:
            details = ", ".join(
                f"{digest} already used by {owner}"
                for digest, owner in sorted(duplicate_hashes.items())
            )
            raise ValueError(f"evidence image content reused across review documents: {details}")
        for digest in evidence_sha256.values():
            seen_evidence_hashes[digest] = label
        checked_pages = page_views(raw.get("pageViewsChecked"))
        raw_reviewed = raw.get("reviewedAt")
        reviewed = parse_timestamp(raw_reviewed) if raw_reviewed is not None else reviewed_default
        if reviewed is None:
            raise ValueError(f"reviewedAt is invalid: {label}")
        if reviewed < queue_generated:
            raise ValueError(f"reviewedAt predates queue generation: {label}")
        if reviewed > reviewed_default + timedelta(minutes=5):
            raise ValueError(f"reviewedAt is too far in the future: {label}")
        expires = reviewed + timedelta(days=ttl_days)
        receipt_id = hashlib.sha256(
            f"{key_value}|{isoformat(reviewed)}".encode("utf-8")
        ).hexdigest().upper()[:24]
        receipt = {
            "receiptId": receipt_id,
            "key": key_value,
            "keyFields": dict(key_fields),
            "label": label,
            "path": str(path),
            "visualStatus": "pass",
            "windowTitleMatched": True,
            "pageViewsChecked": checked_pages,
            "warnings": list(raw.get("warnings", [])) if isinstance(raw.get("warnings"), list) else [],
            "evidencePaths": evidence_paths,
            "evidenceSha256": evidence_sha256,
            "reviewedAt": isoformat(reviewed),
            "expiresAt": isoformat(expires),
        }
        staged.append(receipt)
        completed_updates.append((queue_item, receipt))

    store = load_store(store_path)
    replacements = {item["key"]: item for item in staged}
    retained = [
        item
        for item in store["receipts"]
        if not isinstance(item, Mapping) or item.get("key") not in replacements
    ]
    store["receipts"] = retained + staged
    store["updatedAt"] = isoformat(utc_now())
    write_json_atomic(store_path, store)

    if completed_output is not None:
        completed = dict(queue)
        completed_documents = [dict(item) if isinstance(item, Mapping) else item for item in documents]
        completed["documents"] = completed_documents
        by_key = {
            (str(item.get("label")), str(Path(str(item.get("path"))).resolve(strict=False))): item
            for item in completed_documents
            if isinstance(item, dict)
        }
        for original, receipt in completed_updates:
            target = by_key[(str(original.get("label")), str(Path(str(original.get("path"))).resolve(strict=False)))]
            target["visualStatus"] = "pass"
            target["receiptId"] = receipt["receiptId"]
        completed["completedAt"] = isoformat(utc_now())
        write_json_atomic(completed_output, completed)

    return {
        "ok": True,
        "recorded": len(staged),
        "store": str(store_path.resolve(strict=False)),
        "completedOutput": str(completed_output.resolve(strict=False)) if completed_output else None,
    }


def validate_store(path: Path, *, require_evidence: bool) -> dict[str, Any]:
    store = load_store(path)
    invalid: list[dict[str, Any]] = []
    for index, item in enumerate(store["receipts"]):
        if not isinstance(item, Mapping):
            invalid.append({"index": index, "reason": "NOT_OBJECT"})
            continue
        required = ("receiptId", "key", "keyFields", "visualStatus", "reviewedAt")
        missing = [name for name in required if not item.get(name)]
        if missing:
            invalid.append({"index": index, "reason": "MISSING_FIELDS", "fields": missing})
            continue
        if make_receipt_key(item["keyFields"]) != item["key"]:
            invalid.append({"index": index, "reason": "KEY_MISMATCH"})
            continue
        if require_evidence:
            evidence = evidence_state(item)
            if evidence["missing"]:
                invalid.append(
                    {"index": index, "reason": "EVIDENCE_MISSING", "paths": evidence["missing"]}
                )
            elif evidence["hashMismatches"]:
                invalid.append(
                    {
                        "index": index,
                        "reason": "EVIDENCE_HASH_MISMATCH",
                        "details": evidence["hashMismatches"],
                    }
                )
    return {"ok": not invalid, "count": len(store["receipts"]), "invalid": invalid}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    record = subparsers.add_parser("record", help="record passed visual reviews")
    record.add_argument("--queue", type=Path, required=True)
    record.add_argument("--review", type=Path, required=True)
    record.add_argument("--store", type=Path, required=True)
    record.add_argument("--completed-output", type=Path)
    record.add_argument("--ttl-days", type=int, default=DEFAULT_TTL_DAYS)
    validate = subparsers.add_parser("validate", help="validate a receipt store")
    validate.add_argument("--store", type=Path, required=True)
    validate.add_argument("--require-evidence", action="store_true")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        if args.command == "record":
            if args.ttl_days < 1:
                raise ValueError("ttl-days must be positive")
            result = record_receipts(
                queue_path=args.queue.resolve(),
                review_path=args.review.resolve(),
                store_path=args.store.resolve(strict=False),
                completed_output=(
                    args.completed_output.resolve(strict=False)
                    if args.completed_output
                    else None
                ),
                ttl_days=args.ttl_days,
            )
        else:
            result = validate_store(
                args.store.resolve(), require_evidence=args.require_evidence
            )
    except ValueError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
