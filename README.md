# Hancom Visual QA Accelerator

[한국어](#한국어) · [English](#english)

## 한국어

한컴 HWPX 문서를 여러 개 만들 때 반복되는 `캡처 → 확인 → 작업 → 재캡처` 루프를 줄이는 Windows용 Agent Skill입니다.

문서를 화면에서 하나씩 확인하기 전에 plan, layout, editor-open safety를 비GUI 방식으로 일괄 검사합니다. 세 검사를 모두 통과한 문서만 SHA-256과 실행 환경 fingerprint에 묶어 한컴에서 직접 열고, 최종 시각 증거를 남깁니다. 변경되지 않은 비제출 문서만 증거 기반 검수 영수증을 재사용할 수 있습니다.

### 핵심 기능

- `validate_document_plan().ok`, `lint_layout().ok`, `validate_editor_open_safety().ok`의 논리곱으로 검수 대상을 선별합니다.
- 기존 `Hwp` 프로세스가 없을 때만 SHA가 고정된 문서를 직접 엽니다.
- 파일, plan, 세 스크립트, 환경, 검수 범위, TTL, 증거 이미지 SHA가 모두 일치해야 영수증을 상속합니다.
- 제출·최종 납품 모드에서는 영수증 상속을 항상 비활성화하고 실제 시각 검수를 요구합니다.
- 화면 중간 확인을 기본 0장으로 두고 필요한 마지막 화면만 캡처합니다.
- 기존 한컴 창이 있거나 SHA·환경이 달라지면 입력 전에 실패 폐쇄합니다.

### 실측 결과

테스트 PC의 1차 전후 비교에서 Computer Use 호출은 54회에서 35회, 스크린샷 요청은 13회에서 5회, GUI 소요시간은 1,683.1초에서 544.6초로 줄었습니다. v1.0.0 직접 열기 경로는 문서 제목이 나타나기 전 Computer Use 호출이 0회였고, 두 표본이 3.551초와 4.916초에 열렸습니다.

이 수치는 해당 PC와 문서 집합에서 관측한 값이며 모든 환경의 성능을 보장하지 않습니다.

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
  hancom-visual-qa-accelerator@v1.0.0 --agent codex --scope user
```

Claude Code 사용자 범위:

```powershell
gh skill install wndi1130-dot/hancom-visual-qa-accelerator `
  hancom-visual-qa-accelerator@v1.0.0 --agent claude-code --scope user
```

`gh skill`은 preview 기능입니다. 수동 설치가 필요하면 최신 GitHub Release의 ZIP을 내려받아 압축을 풀고, `skills/hancom-visual-qa-accelerator` 폴더를 대상 에이전트의 사용자 스킬 디렉터리에 복사하세요.

### 기본 사용 흐름

1. `skills/hancom-visual-qa-accelerator/references/workflow.md`를 읽습니다.
2. 실제 `open`과 같은 호스트·샌드박스·권한 경계에서 `environment`를 실행합니다.
3. HWPX와 authoring plan을 manifest에 넣어 검수 queue를 만듭니다.
4. `rejected=0`인 `visualQueue` 문서만 한컴에서 엽니다.
5. 정확한 창 제목을 확인하고 필요한 모든 페이지를 한 번에 검수합니다.
6. 비제출 작업에서만 증거 이미지 SHA에 묶인 영수증을 선택적으로 기록합니다.

전체 명령과 JSON 스키마는 [workflow reference](skills/hancom-visual-qa-accelerator/references/workflow.md)를 확인하세요.

### 안전 경계

- `python-hwpx`는 `2.24.0`에 고정합니다.
- HWPX ZIP/XML을 수작업으로 재조립하지 않습니다.
- LibreOffice headless, Word COM, 백그라운드 한컴 COM, 보안 수준 낮추기를 사용하지 않습니다.
- 일반 리본의 `보안` 텍스트를 경고로 오인하지 않고, 소유된 modal과 정확한 경고 문구를 함께 확인합니다.
- 시각 검수는 구조 검증으로 대체하지 않습니다. 실제 테스트에서는 흰색으로 숨긴 필수 문장이 세 구조 검사를 통과했지만 최종 한컴 화면에서 검출됐습니다.

## English

Hancom Visual QA Accelerator is a Windows Agent Skill that reduces repetitive `capture → inspect → edit → recapture` loops when reviewing multiple HWPX documents.

It batch-checks the document plan, layout, and editor-open safety without using the GUI. Only documents that pass all three gates are opened in Hancom, bound to their SHA-256 and runtime environment fingerprint, and given final visual evidence. Evidence-bound receipts may be reused only for unchanged, non-submission work.

### Key capabilities

- Selects review candidates using the conjunction of `validate_document_plan().ok`, `lint_layout().ok`, and `validate_editor_open_safety().ok`.
- Direct-opens a SHA-pinned document only when no existing `Hwp` process is running.
- Reuses a receipt only when the file, plan, three-script bundle, environment, review scope, TTL, and evidence-image hashes all match.
- Always disables receipt inheritance for submission or final-delivery review.
- Uses zero intermediate screenshots by default and captures only the required final views.
- Fails closed before input when an existing Hancom process, SHA mismatch, or environment mismatch is detected.

### Observed results

In the first before/after run on the test PC, Computer Use calls dropped from 54 to 35, screenshot requests from 13 to 5, and GUI time from 1,683.1 seconds to 544.6 seconds. In the v1.0.0 direct-open tests, zero Computer Use calls were needed before the document title appeared; two samples opened in 3.551 and 4.916 seconds.

These are observations from one PC and document set, not universal performance guarantees.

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
  hancom-visual-qa-accelerator@v1.0.0 --agent codex --scope user
```

Claude Code, user scope:

```powershell
gh skill install wndi1130-dot/hancom-visual-qa-accelerator `
  hancom-visual-qa-accelerator@v1.0.0 --agent claude-code --scope user
```

`gh skill` is currently a preview feature. For manual installation, download the ZIP from the latest GitHub Release, extract it, and copy `skills/hancom-visual-qa-accelerator` into the target agent's user skills directory.

### Basic workflow

1. Read `skills/hancom-visual-qa-accelerator/references/workflow.md`.
2. Run `environment` through the same host, sandbox, elevation, and permission boundary that will run `open`.
3. Build a review queue from HWPX files and their authoring plans.
4. Open only `visualQueue` items after confirming `rejected=0`.
5. Match the exact Hancom window title and inspect all required pages in a bounded final pass.
6. Optionally record evidence-bound receipts for non-submission work only.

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
