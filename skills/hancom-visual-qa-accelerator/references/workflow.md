# Hancom visual-QA accelerator workflow

## Preconditions

- Windows with Hancom `Hwp.exe` installed.
- Python environment containing `python-hwpx==2.24.0`.
- The companion HWPX/Hancom skill supplies document creation, supported editing, and GUI control.
- Work on copies. Do not mutate the source after queue generation.

Set examples for the current shell:

```powershell
$python = '<python-hwpx-2.24.0-python.exe>'
$skill = '<hancom-visual-qa-accelerator-folder>'
```

## 1. Environment fingerprint

```powershell
& $python -X utf8 "$skill\scripts\start_hancom_visual_qa.py" environment
```

Retain the emitted `environmentFingerprint`. It covers OS, Hwp executable/version/hash, DPI, default printer, and installed-font fingerprint.
If Hancom is installed elsewhere, add `--hwp-exe '<absolute Hwp.exe>'` to both `environment` and `open`.
Run `environment` and `open` through the same host, sandbox, elevation, and permission boundary. A restricted process may be unable to read DPI or printer state and therefore produce a different fingerprint. On mismatch, do not copy a value manually into the old queue; rerun `environment` at the actual GUI boundary and rebuild the queue.

## 2. Build the non-GUI queue

The manifest is not an authoring plan. It is a list of files plus an embedded authoring plan or `planPath` for each file:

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

```powershell
& $python -X utf8 "$skill\scripts\prepare_visual_qa_queue.py" `
  --manifest '<jobs.json>' --require-plan --output '<queue.json>' `
  --environment-fingerprint '<fingerprint>'
```

Continue only when `ok=true`, `rejected=0`, and the item is in `visualQueue`. The gate requires plan validation, layout lint, and editor-open safety all to pass.

## 3. Open only eligible documents

Direct-open is allowed only when no `Hwp` process exists:

```powershell
& $python -X utf8 "$skill\scripts\start_hancom_visual_qa.py" open `
  --document '<absolute.hwpx>' --expected-sha256 '<queue sha256>' `
  --expected-environment-fingerprint '<queue environmentFingerprint>'
```

Confirm the expected filename title. Use accessibility text first with 200/400/800 ms bounded backoff. A warning requires an owned modal plus an exact phrase such as `손상되었거나 변조된 파일` or `한글을 이용하여 위 파일에 접근하려는 시도`. The ribbon word `보안` is not a warning.

Activate the exact title-matched Hwp window immediately before each final capture. A window handle can remain valid while another app is in front; reject and overwrite any evidence image containing another app.

Inspect every changed or submission-critical page. Use zero intermediate screenshots by default and one final evidence capture per required view. If direct-open fails or Hwp is already running, preserve existing windows and use the companion Hancom skill's isolated Launcher fallback; allow at most one calibration screenshot for that session.

## 4. Record a live pass

Review file:

```json
{
  "schemaVersion": "hancom.visual_qa_review.v1",
  "documents": [
    {
      "label": "notice-01",
      "path": "C:\\absolute\\output.hwpx",
      "visualStatus": "pass",
      "windowTitleMatched": true,
      "environmentFingerprint": "<open environmentFingerprint>",
      "pageViewsChecked": ["pages 1-2"],
      "evidencePaths": ["C:\\absolute\\final-page-1.png"]
    }
  ]
}
```

```powershell
& $python -X utf8 "$skill\scripts\visual_qa_receipts.py" record `
  --queue '<queue.json>' --review '<review.json>' `
  --store '<receipts.json>' --completed-output '<completed-queue.json>'
& $python -X utf8 "$skill\scripts\visual_qa_receipts.py" validate `
  --store '<receipts.json>' --require-evidence
```

Recording recomputes the file SHA, binds every evidence image by SHA-256, rejects reused image paths across documents, and writes the store atomically.

## 5. Optional reuse for unchanged non-submission work

```powershell
& $python -X utf8 "$skill\scripts\prepare_visual_qa_queue.py" `
  --manifest '<jobs.json>' --output '<queue.json>' `
  --receipt-store '<receipts.json>' --allow-receipt-inheritance `
  --environment-fingerprint '<fingerprint>'
```

Default TTL is 14 days. Any mismatch, expiry, or missing evidence returns the item to `visualQueue`. For final delivery or submission, use `--submission`; this forces live review and disables inheritance.

## Portable install

Copy this whole folder unchanged into the destination Codex/Claude skills directory, excluding `__pycache__` and `*.pyc`. Update the destination Hancom skill to reference this accelerator, or invoke it directly. Keep the companion environment's Python and Hwp.exe paths local; use `--hwp-exe` when the default Office 2022 path differs. Do not hard-code the source PC's username or install directory.
