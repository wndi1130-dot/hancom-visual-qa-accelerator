# Hancom Visual QA Accelerator

[한국어](#한국어) · [English](#english)

## 한국어

한컴 HWPX 문서를 여러 개 만들 때 반복되는 `캡처 → 확인 → 작업 → 재캡처` 루프를 줄이는 Windows용 Agent Skill입니다.

v1.1은 문서를 화면에서 하나씩 확인하기 전에 plan, layout, editor-open safety를 비GUI 백그라운드 단계에서 일괄 검사하고, 사용자 1회 승인 뒤 통과본만 순차적으로 직접 엽니다. 배치 상태·lease·복구·review JSON을 결정론적으로 관리하며, 변경되지 않은 비제출 문서만 증거 기반 검수 영수증을 재사용할 수 있습니다.

### 핵심 기능

- `validate_document_plan().ok`, `lint_layout().ok`, `validate_editor_open_safety().ok`의 논리곱으로 검수 대상을 선별합니다.
- 기존 `Hwp` 프로세스가 없을 때만 SHA가 고정된 문서를 직접 엽니다.
- 파일, plan, 세 스크립트, 환경, 검수 범위, TTL, 증거 이미지 SHA가 모두 일치해야 영수증을 상속합니다.
- 제출·최종 납품 모드에서는 영수증 상속을 항상 비활성화하고 실제 시각 검수를 요구합니다.
- 화면 중간 확인을 기본 0장으로 두고 필요한 마지막 화면만 캡처합니다.
- 기존 한컴 창이 있거나 SHA·환경이 달라지면 입력 전에 실패 폐쇄합니다.
- 수기 queue/review JSON 없이 `enqueue → prepare → burst-start → burst-review`로 여러 문서를 처리합니다.
- 중단된 burst lease는 자동 탈취하지 않으며, 명시적 stale `recover`만 허용합니다.
- receipt를 임시 저장소에서 검증한 뒤 실제 저장소에 반영해 evidence 변조·동시 변경을 차단합니다.

### v1.0 실측 기준

테스트 PC의 1차 전후 비교에서 Computer Use 호출은 54회에서 35회, 스크린샷 요청은 13회에서 5회, GUI 소요시간은 1,683.1초에서 544.6초로 줄었습니다. v1.0.0 직접 열기 경로는 문서 제목이 나타나기 전 Computer Use 호출이 0회였고, 두 표본이 3.551초와 4.916초에 열렸습니다.

이 수치는 해당 PC와 문서 집합에서 관측한 값이며 모든 환경의 성능을 보장하지 않습니다.

### v1.1 H0 비교

동일 PC·동일 H0 4종·동일 문서 SHA·submission 조건으로 v1.0과 v1.1을 순서대로 실행했습니다. 구조 통과 4/4, 한컴 시각 통과 4/4, 최종 증거 4장은 유지됐습니다. v1.1은 수기 review JSON을 1파일·4항목에서 0으로, Computer Use 호출을 9회에서 4회(-55.6%), workflow CLI 호출을 9회에서 7회(-22.2%)로 줄였습니다. 관측 wall time은 v1.0 최소 339초에서 v1.1 243초로 최소 96초(-28.3%) 짧았습니다.

v1.0은 제한된 비GUI 경계와 실제 GUI 경계의 DPI 차이 때문에 첫 open이 안전하게 차단돼 queue 재생성과 재시도 1회가 필요했습니다. v1.1은 실제 GUI 경계 지문을 `burst-start` 내부에서 확정해 open 실패와 queue 재생성이 0회였습니다. 한 PC의 순차 실행이므로 warm-cache 효과가 있을 수 있고, 정확한 과금 토큰 대신 Computer Use·접근성 문자·CLI·스크린샷 수를 대리지표로 사용했습니다.

### 요구 사항

- Windows
- 별도로 설치되고 정상 실행되는 한컴오피스 `Hwp.exe`
- Python 3.10 이상
- `python-hwpx==2.24.0`
- 문서 생성·편집과 최종 GUI 판정을 담당하는 HWPX/Hancom 호스트 스킬

이 저장소는 한컴오피스, Python, `python-hwpx`, 사용자 문서, 화면 캡처 또는 검수 영수증을 포함하지 않습니다.

### GitHub CLI로 설치

Codex 사용자 범위:

```powershell
gh skill install wndi1130-dot/hancom-visual-qa-accelerator `
  hancom-visual-qa-accelerator@v1.1.0 --agent codex --scope user
```

Claude Code 사용자 범위:

```powershell
gh skill install wndi1130-dot/hancom-visual-qa-accelerator `
  hancom-visual-qa-accelerator@v1.1.0 --agent claude-code --scope user
```

`gh skill`은 preview 기능입니다. 수동 설치가 필요하면 최신 GitHub Release의 ZIP을 내려받아 압축을 풀고, `skills/hancom-visual-qa-accelerator` 폴더를 대상 에이전트의 사용자 스킬 디렉터리에 복사하세요.

### 기본 사용 흐름

1. HWPX와 authoring plan을 하나의 manifest에 넣습니다.
2. `enqueue`와 `prepare`로 SHA 고정과 세 구조 게이트를 한 번에 실행합니다.
3. `status`에서 거절 문서가 없음을 확인하고 전경 burst 승인을 한 번 받습니다.
4. `burst-start`로 실제 GUI 경계의 environment fingerprint를 얻고 첫 통과 문서를 직접 엽니다.
5. 정확한 창 제목과 필요한 모든 페이지를 확인해 최종 evidence만 남깁니다.
6. `burst-review`로 실제 관측값을 기록하면 소유 Hwp만 닫고 다음 문서를 이어서 엽니다.
7. stale lease는 `recover --confirm-stale`로만 복구합니다.

전체 명령과 JSON 스키마는 [workflow reference](skills/hancom-visual-qa-accelerator/references/workflow.md)를 확인하세요.

### 안전 경계

- `python-hwpx`는 `2.24.0`에 고정합니다.
- HWPX ZIP/XML을 수작업으로 재조립하지 않습니다.
- LibreOffice headless, Word COM, 백그라운드 한컴 COM, 보안 수준 낮추기를 사용하지 않습니다.
- 일반 리본의 `보안` 텍스트를 경고로 오인하지 않고, 소유된 modal과 정확한 경고 문구를 함께 확인합니다.
- 시각 검수는 구조 검증으로 대체하지 않습니다. 실제 테스트에서는 흰색으로 숨긴 필수 문장이 세 구조 검사를 통과했지만 최종 한컴 화면에서 검출됐습니다.

## English

Hancom Visual QA Accelerator is a Windows Agent Skill that reduces repetitive `capture → inspect → edit → recapture` loops when reviewing multiple HWPX documents.

v1.1 batch-checks the document plan, layout, and editor-open safety in a non-GUI background phase, then direct-opens passing documents sequentially after one explicit foreground approval. It manages batch state, leases, recovery, and review JSON deterministically. Evidence-bound receipts may be reused only for unchanged, non-submission work.

### Key capabilities

- Selects review candidates using the conjunction of `validate_document_plan().ok`, `lint_layout().ok`, and `validate_editor_open_safety().ok`.
- Direct-opens a SHA-pinned document only when no existing `Hwp` process is running.
- Reuses a receipt only when the file, plan, three-script bundle, environment, review scope, TTL, and evidence-image hashes all match.
- Always disables receipt inheritance for submission or final-delivery review.
- Uses zero intermediate screenshots by default and captures only the required final views.
- Fails closed before input when an existing Hancom process, SHA mismatch, or environment mismatch is detected.
- Processes multiple documents through `enqueue → prepare → burst-start → burst-review` without manually editing queue or review JSON.
- Never auto-steals an interrupted burst lease; only explicit stale recovery is allowed.
- Verifies receipts in a staging store before committing them, blocking evidence tamper and concurrent-store changes.

### v1.0 observed baseline

In the first before/after run on the test PC, Computer Use calls dropped from 54 to 35, screenshot requests from 13 to 5, and GUI time from 1,683.1 seconds to 544.6 seconds. In the v1.0.0 direct-open tests, zero Computer Use calls were needed before the document title appeared; two samples opened in 3.551 and 4.916 seconds.

These are observations from one PC and document set, not universal performance guarantees.

### v1.1 H0 comparison

We ran v1.0 and v1.1 sequentially on the same PC with the same four H0 files, document hashes, and submission/live-review condition. Both paths preserved 4/4 structural passes, 4/4 Hancom visual passes, and four final evidence images. v1.1 reduced manual review JSON from one file with four entries to zero, Computer Use calls from 9 to 4 (-55.6%), and workflow CLI calls from 9 to 7 (-22.2%). Observed wall time decreased from a v1.0 lower bound of 339 seconds to 243 seconds, at least 96 seconds (-28.3%).

In v1.0, the restricted non-GUI boundary and actual GUI boundary reported different DPI evidence, so the first open failed closed and required one queue regeneration and retry. v1.1 finalized the GUI-bound fingerprint inside `burst-start`, producing zero open failures and zero queue regenerations. This was one sequential run, so warm-cache effects are possible; exact billed tokens were unavailable, and Computer Use calls, bounded accessibility text, CLI calls, and screenshots are observable proxies.

### Requirements

- Windows
- A separately installed and working Hancom Office `Hwp.exe`
- Python 3.10 or later
- `python-hwpx==2.24.0`
- A companion HWPX/Hancom host skill for authoring, supported editing, and final GUI judgment

This repository does not bundle Hancom Office, Python, `python-hwpx`, user documents, screenshots, or receipt stores.

### Install with GitHub CLI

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

`gh skill` is currently a preview feature. For manual installation, download the ZIP from the latest GitHub Release, extract it, and copy `skills/hancom-visual-qa-accelerator` into the target agent's user skills directory.

### Basic workflow

1. Put the HWPX files and authoring plans in one manifest.
2. Run `enqueue` and `prepare` to pin hashes and execute the three structural gates.
3. Check `status`, then obtain one explicit foreground-burst approval.
4. Run `burst-start` to bind the real GUI environment and direct-open the first passing document.
5. Match the exact Hancom title, inspect every required page, and capture only final evidence.
6. Run `burst-review`; the orchestrator records observations, closes only its owned Hwp tree, and opens the next document.
7. Recover a stale lease only with `recover --confirm-stale`.

See the [workflow reference](skills/hancom-visual-qa-accelerator/references/workflow.md) for complete commands and JSON schemas.

### Safety boundaries

- Keep `python-hwpx` pinned to `2.24.0`.
- Do not manually rebuild HWPX ZIP/XML packages.
- Do not use LibreOffice headless, Word COM, background Hancom COM, or lowered Hancom security settings.
- Do not classify the normal ribbon text `보안` as a warning; require an owned modal and an exact warning phrase.
- Structural checks do not replace the final visual gate. In the release test, a required white-on-white sentence passed all three structural checks but was correctly detected as missing in the final Hancom view.

## Source and release artifacts

- Skill source: [`skills/hancom-visual-qa-accelerator`](skills/hancom-visual-qa-accelerator)
- Versioned ZIP: [`dist/hancom-visual-qa-accelerator-v1.0.0.zip`](dist/hancom-visual-qa-accelerator-v1.0.0.zip)
- ZIP SHA-256: [`dist/hancom-visual-qa-accelerator-v1.0.0.zip.sha256.txt`](dist/hancom-visual-qa-accelerator-v1.0.0.zip.sha256.txt)
- Dependency provenance: [`DEPENDENCIES.md`](DEPENDENCIES.md)

## License / 라이선스

MIT License. See [`LICENSE`](LICENSE).
