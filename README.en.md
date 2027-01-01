<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/brand/hero-dark.svg">
  <img src=".github/brand/hero-light.svg" alt="Hancom Visual QA Accelerator. Structural checks for the whole batch, the Hancom screen only for the ones that pass. A row of documents standing on edge, each ticked off by the structural checks, with one page opened flat and an amber tab beside a hidden dashed line that only the eye can catch." width="100%">
</picture>

# Hancom Visual QA Accelerator

When I build several Hancom HWPX documents in a row, the slow part is the loop of capture, inspect, edit and recapture for every file. This Windows Agent Skill (a bundle of instructions and scripts an agent can call) cuts that loop down. It runs the structural checks for the whole batch first without opening any window, asks once for approval, and then opens only the documents that passed in Hancom, one after another, for a real visual check.

[Install](#install) · [Download](https://github.com/wndi1130-dot/hancom-visual-qa-accelerator/releases/latest) · [Workflow reference](skills/hancom-visual-qa-accelerator/references/workflow.md) · [한국어](README.md)

## What got smaller

I ran v1.0 and then v1.1 on the same PC, with the same four H0 documents, under the submission condition. Both versions kept 4/4 structural passes and 4/4 Hancom visual passes.

| Item | v1.0 | v1.1 |
|---|---|---|
| Computer Use calls | 9 | 4 |
| Hand-written review JSON | 1 file | 0 |
| Observed wall time | at least 339 s | 243 s |

On the first v1.0 before/after run on the same test PC, GUI time went from 1,683.1 seconds to 544.6 seconds. All of these come from one PC and one document set, so they aren't a promise for other setups. The full conditions and the rest of the numbers are in [docs/measurements.md](docs/measurements.md) (Korean).

## What it does

- Picks a document for visual review only when `validate_document_plan().ok`, `lint_layout().ok` and `validate_editor_open_safety().ok` all pass.
- Opens a SHA-pinned document directly, and only when no `Hwp` process is already running. If a Hancom window already exists, or the SHA or environment has changed, it stops before sending any input.
- Takes zero intermediate screenshots by default and keeps only the final views you need.
- Never inherits an earlier review receipt for submission or final-delivery work, so those always get a real visual check.

<details>
<summary>Receipt reuse and recovery rules</summary>

- A receipt is inherited only when the file, plan, three-script bundle, environment, review scope, TTL and evidence-image hashes all match, and only for unchanged non-submission documents.
- Several documents go through `enqueue → prepare → burst-start → burst-review` without anyone editing queue or review JSON by hand.
- An interrupted burst lease is never taken over automatically. Only an explicit stale `recover` is accepted.
- Receipts are checked in a staging store before they land in the real store, which blocks tampered evidence and concurrent store changes.

The item-by-item v1.0/v1.1 comparison and the safety regression notes are in [docs/v1.0-vs-v1.1.md](docs/v1.0-vs-v1.1.md) (Korean).

</details>

## Install

You need:

- Windows
- Hancom Office `Hwp.exe`, installed separately and working
- Python 3.10 or later
- `python-hwpx==2.24.0`
- A companion HWPX/Hancom host skill that handles authoring, supported editing and the final GUI judgment

Hancom Office, Python, `python-hwpx`, user documents, screenshots and receipt stores are not included in this repository.

Codex, user scope:

```powershell
gh skill install wndi1130-dot/hancom-visual-qa-accelerator `
  hancom-visual-qa-accelerator@v1.1.0 --agent codex --scope user
```

Claude Code, user scope:

```powershell
gh skill install wndi1130-dot/hancom-visual-qa-accelerator `
  hancom-visual-qa-accelerator@v1.1.0 --agent claude-code --scope user
```

`gh skill` is still a preview feature. To install by hand, download the ZIP from the latest GitHub Release, unpack it, and copy `skills/hancom-visual-qa-accelerator` into your agent's user skills folder.

## How a batch runs

```mermaid
flowchart LR
  A[manifest] --> B[enqueue, prepare]
  B --> C{three structural checks}
  C -- reject --> D[GATED_REJECT]
  C -- pass --> E[one user approval]
  E -- burst-start --> F[open document in Hancom]
  F --> G[burst-review: record what you saw]
  G -- next document --> F
```

1. Put the HWPX files and their authoring plans in one manifest.
2. Run `enqueue` and `prepare`. They pin the hashes and run the three structural checks in one go, without opening Hancom.
3. Check `status` for rejected documents, then get one explicit approval for the foreground work.
4. `burst-start` takes the environment fingerprint at the real GUI boundary and opens the first passing document.
5. Confirm the exact window title, look at every required page, and keep only the final evidence.
6. `burst-review` records what you observed, closes only the Hwp it launched, and opens the next document.
7. Recover a stale lease only with `recover --confirm-stale`.

Every command and JSON schema is in the [workflow reference](skills/hancom-visual-qa-accelerator/references/workflow.md).

## Limits and hard lines

- It doesn't create or edit documents. That, and the final visual call, belong to the companion HWPX/Hancom skill.
- It needs Windows and an installed copy of Hancom Office.
- Structural checks don't replace the visual check. In the release test, a required sentence set in white on white passed all three structural checks and was caught only in the final Hancom view.
- `python-hwpx` stays pinned to `2.24.0`.
- HWPX ZIP/XML packages are never rebuilt by hand.
- No LibreOffice headless, Word COM or background Hancom COM, and Hancom security settings are never lowered.
- The normal ribbon text `보안` ("security") isn't treated as a warning. It takes a modal the tool owns plus the exact warning phrase.

Please don't attach private documents or screenshots to public issues. See [SECURITY.md](SECURITY.md) for how to report problems.

## More

- [Measurements](docs/measurements.md) (Korean)
- [v1.0 vs v1.1](docs/v1.0-vs-v1.1.md) (Korean)
- [Workflow reference](skills/hancom-visual-qa-accelerator/references/workflow.md)
- Skill source: [`skills/hancom-visual-qa-accelerator`](skills/hancom-visual-qa-accelerator)
- Versioned ZIP: [`dist/hancom-visual-qa-accelerator-v1.1.0.zip`](dist/hancom-visual-qa-accelerator-v1.1.0.zip)
- ZIP SHA-256: [`dist/hancom-visual-qa-accelerator-v1.1.0.zip.sha256.txt`](dist/hancom-visual-qa-accelerator-v1.1.0.zip.sha256.txt)
- Dependency provenance: [`DEPENDENCIES.md`](DEPENDENCIES.md)

## License

MIT License. See [`LICENSE`](LICENSE).

<sub>Made by [Gwijebi](https://wndi1130-dot.github.io/).</sub>
