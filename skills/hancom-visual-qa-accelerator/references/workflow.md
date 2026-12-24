# Hancom visual-QA accelerator workflow

## Preconditions

- Windows with Hancom `Hwp.exe` installed.
- Python containing exactly `python-hwpx==2.24.0`.
- A companion HWPX/Hancom skill owns document creation and the final visual judgment.
- Work on copies. Do not mutate a manifest, document, plan, or evidence file after its hash is pinned.

Set examples for the current shell:

```powershell
$python = '<python-hwpx-2.24.0-python.exe>'
$skill = '<hancom-visual-qa-accelerator-folder>'
$orchestrator = "$skill\scripts\hancom_qa_orchestrator.py"
$state = '<batch-state.json>'
```

The normal v1.1 path is `enqueue → prepare → one approved burst-start → burst-review`. The three v1.0 scripts remain fixed fail-closed components called by the orchestrator.

## 1. Create the manifest

The manifest is a job list, not an authoring plan. Every document carries either an embedded authoring plan or `planPath`:

```json
{
  "schemaVersion": "hancom.visual_qa_jobs.v1",
  "documents": [
    {
      "label": "notice-01",
      "path": "output.hwpx",
      "planPath": "output.plan.json"
    }
  ]
}
```

Only `label`, `path`, `plan`, and `planPath` are accepted. Labels are inert output data and never become commands or script paths.

## 2. Enqueue and prepare without GUI

For submission or final-delivery work:

```powershell
& $python -X utf8 $orchestrator enqueue `
  --manifest '<jobs.json>' --state $state --submission
& $python -X utf8 $orchestrator prepare --state $state
& $python -X utf8 $orchestrator status --state $state
```

For reusable non-submission work, add `--receipt-store '<receipts.json>' --allow-receipt-inheritance` to `enqueue`. Background `prepare` may identify a structural `CACHE_CANDIDATE`, but it cannot finalize a cache hit because the GUI-bound environment fingerprint does not exist yet.

`prepare` pins the manifest, document, and plan hashes and runs only these gates:

- `validate_document_plan().ok`
- `lint_layout().ok`
- `validate_editor_open_safety().ok`

Continue only when every required document is `VISUAL_QUEUED` or `CACHE_CANDIDATE`. Stop on `GATED_REJECT`. The expected OPC manifest-fallback warning is normal.

For a `GATED_REJECT` document, read `reasons` on the `status` entry to see the concrete rejection messages; `errorCodes` only names the failing gate. If you fix the document or the plan, its SHA is already pinned, so `enqueue` again into a new `--state` file (reusing the same state file stops with `PLAN_TOCTOU`).

## 3. Approve one foreground burst

Before using any GUI tool, declare:

```text
목표: 통과한 배치 문서를 한컴에서 순서대로 열어 최종 시각검수를 완료한다.
검증: 정확한 창 제목, 모든 필수 페이지, 소유된 경고 modal, 최종 evidence SHA로 판정한다.
화면예산: 문서별 필수 최종 화면 1장, 중간 화면 0장.
```

Ask the user for one explicit foreground approval. Do not run `burst-start` in a background worker, service, watcher, or hidden Hancom COM session.

```powershell
& $python -X utf8 $orchestrator burst-start --state $state
```

Add `--hwp-exe '<absolute Hwp.exe>'` only when the default Office 2022 path is wrong. Save the returned `ownerNonce`.

`burst-start`:

1. creates an `O_EXCL` persistent lease;
2. obtains the environment fingerprint through the same boundary that opens Hancom;
3. reruns receipt evaluation with that fingerprint;
4. enforces `cached=0` in submission mode;
5. checks that no existing Hwp process is present;
6. direct-opens the first SHA-pinned live document.

The initial review draft may contain only label, paths, document/plan hashes, environment fingerprint, and opener window title. `visualStatus` and `windowTitleMatched` remain null; `pageViewsChecked` and `evidencePaths` remain empty until an actual review.

## 4. Perform the bounded visual review

Use accessibility or window-title queries before screenshots. Confirm the expected filename title, activate that exact Hwp window immediately before capture, and inspect every required page.

A warning requires an owned modal plus an exact phrase such as `손상되었거나 변조된 파일` or `한글을 이용하여 위 파일에 접근하려는 시도`. The ribbon word `보안` is not a warning.

Use zero intermediate screenshots by default. Capture only final evidence for the required views. Reject and overwrite evidence that contains another foreground application.

Record a pass:

```powershell
& $python -X utf8 $orchestrator burst-review `
  --state $state --owner-nonce '<ownerNonce>' `
  --visual-status pass --window-title-matched `
  --page-view 'pages 1-2' `
  --evidence '<absolute final image.png>'
```

A pass requires the title match, at least one page view, and at least one absolute PNG/JPG/JPEG/WEBP evidence path. The orchestrator serializes cooperating writers with a receipt-store OS lock, stages receipt output, verifies the observed evidence SHA against the staged receipt and current file, checks for out-of-band store changes, and only then commits it.

Record a fail with `--visual-status fail`. A failed document is not receipted.

After a pass, the orchestrator cleans up only the identity-pinned Hwp process it launched. It never posts `WM_CLOSE`, because an HWND cannot be held as a stable identity across the action. Cleanup opens one handle with query and terminate rights, reads creation time and executable path from that handle, rechecks the complete Hwp process/window set, and terminates only that same handle. An extra Hwp process, a reused PID, or an additional/changed window fails closed without terminating any process. It opens the next live document only when the Hwp process list is empty. If a user Hwp appears, it preserves that process, leaves remaining documents queued, releases the burst, and requires a new explicit `burst-start`.

Treat the review window as read-only. Do not type, edit, or save in it: successful cleanup uses force termination of the identity-pinned process, so unsaved edits in that review window are discarded.

## 5. Recover an interrupted burst

Leases are never stolen automatically. After the configured stale interval:

```powershell
& $python -X utf8 $orchestrator recover `
  --state $state --confirm-stale --stale-after-seconds 1800
```

Recovery normally requires both an existing stale lease and `--confirm-stale`. Lease release first records `releasePending`; if the final state write is interrupted after lease deletion, the same explicit recovery command finalizes that recorded release intent without inventing review data. `prepare` rejects `releasePending`, a residual owner nonce, or other state/lease disagreement so this explicit recovery cannot be bypassed. Other missing-lease states still fail closed. Recovery clears partial opener, review, evidence, and receipt fields and returns interrupted documents to `GATE_PENDING`. It never terminates Hwp. Run `prepare` again, confirm no user Hwp remains, and obtain a fresh foreground approval.

## 6. State and audit files

The root state `hancom.visual_qa_batch_state.v1` is the only recovery truth. Writes use a temporary UTF-8 JSON file, `flush`, `fsync`, and `os.replace`. This provides whole-file atomicity during normal operation; it does not claim power-loss durability for rename metadata. The adjacent journal is append-only audit data and is never replayed as state.

The `<state>.lock` and receipt-store `.lock` files are persistent diagnostic sidecars. Active exclusion comes from an OS file lock, which the operating system releases when a process exits; an unlocked sidecar left by a crash is reusable and does not permanently block `recover`.

In state schema v1, `summary.live` means documents that still require a live visual review; it is not the historical count of documents completed as `DONE_LIVE`. `summary.remaining` mirrors that pending-work count. Consumers must use per-document states to count completed live reviews.

Keep these local and out of public ZIPs:

- `<state>`
- `<state>.journal.jsonl`
- `<state>.lock`
- `<state>.burst.lock`
- `<receipt-store>.lock`
- queue, completed-queue, receipt, review, and evidence files

## 7. Lower-level v1 tools

The fixed v1 scripts remain available for diagnosis or manual integration:

- `prepare_visual_qa_queue.py`: batch gates and receipt evaluation.
- `start_hancom_visual_qa.py`: environment fingerprint and direct open.
- `visual_qa_receipts.py`: receipt recording and validation.

Prefer the v1.1 orchestrator for multi-document work because it removes manual queue/review JSON editing and enforces lease/recovery boundaries.

## Portable install

Copy the whole skill folder unchanged into the destination Codex or Claude skills directory, excluding `__pycache__` and `*.pyc`. Keep Python and Hwp.exe paths local. Do not hard-code the source PC username, private documents, screenshots, receipt stores, or state files.
