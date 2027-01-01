<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/brand/hero-dark.svg">
  <img src=".github/brand/hero-light.svg" alt="Hancom Visual QA Accelerator. 구조 검사는 한꺼번에, 한컴 화면은 통과본만. 옆으로 선 문서 여러 장이 체크 표시로 구조 검사를 통과하고, 한 장만 펼쳐져 점선으로 남은 숨은 줄에 호박색 표시가 붙은 그림." width="100%">
</picture>

# Hancom Visual QA Accelerator

한컴 HWPX 문서를 여러 개 만들다 보면 `캡처 → 확인 → 고치기 → 다시 캡처`를 문서마다 되풀이하게 됨. 그 반복을 줄이려고 만든 Windows용 Agent Skill(에이전트가 불러 쓰는 작업 묶음)임. 화면을 띄우지 않고 구조 검사를 먼저 한꺼번에 돌리고, 한 번 승인받은 뒤 통과한 문서만 한컴에서 차례로 열어 눈으로 확인함.

[설치하는 법](#설치하는-법) · [내려받기](https://github.com/wndi1130-dot/hancom-visual-qa-accelerator/releases/latest) · [작업 흐름 문서](skills/hancom-visual-qa-accelerator/references/workflow.md) · [English](README.en.md)

## 줄어든 것

같은 PC, 같은 H0 문서 4종, 제출(submission) 조건에서 v1.0과 v1.1을 차례로 돌려 본 값임. 두 판 모두 구조 통과 4/4, 한컴 시각 통과 4/4였음.

| 항목 | v1.0 | v1.1 |
|---|---|---|
| Computer Use 호출 | 9회 | 4회 |
| 손으로 쓴 review JSON | 1파일 | 0 |
| 관측한 전체 소요 시간 | 최소 339초 | 243초 |

그보다 앞서 v1.0 때 같은 테스트 PC에서 처음 전후를 비교했을 때는 GUI 소요시간이 1,683.1초에서 544.6초로 줄었음. 전부 PC 한 대와 문서 한 묶음에서 본 값이라 다른 환경에서도 똑같이 나온다는 보장은 없음. 조건과 나머지 숫자는 [측정 기록](docs/measurements.md)에 있음.

## 해 주는 일

- `validate_document_plan().ok`, `lint_layout().ok`, `validate_editor_open_safety().ok` 세 검사를 모두 통과한 문서만 화면 검수 대상으로 고름.
- 이미 떠 있는 `Hwp` 프로세스가 없을 때만, SHA로 고정한 문서를 직접 엶. 한컴 창이 이미 있거나 SHA·환경이 달라지면 입력 전에 멈춤.
- 중간 확인 스크린샷은 기본 0장이고, 꼭 필요한 마지막 화면만 남김.
- 제출이나 최종 납품 때는 이전 검수 영수증을 물려받지 않음. 그래서 이 경우엔 늘 실제 화면으로 다시 확인함.

<details>
<summary>영수증 재사용과 복구 규칙 더 보기</summary>

- 파일, plan, 세 스크립트, 환경, 검수 범위, TTL, 증거 이미지 SHA가 모두 같아야 영수증을 물려받음. 바뀌지 않은 비제출 문서만 해당됨.
- queue나 review JSON을 손으로 쓰지 않고 `enqueue → prepare → burst-start → burst-review`로 여러 문서를 처리함.
- 중단된 burst lease는 자동으로 가져가지 않음. stale 상태를 명시한 `recover`만 받아 줌.
- 영수증은 임시 저장소에서 먼저 확인하고 나서 실제 저장소에 넣음. 그 사이에 증거가 바꿔치기되거나 다른 작업이 저장소를 건드리면 넣지 않음.

v1.0과 v1.1을 항목별로 비교한 표와 안전 회귀 기록은 [v1.0과 v1.1의 차이](docs/v1.0-vs-v1.1.md)에 있음.

</details>

## 설치하는 법

먼저 있어야 하는 것:

- Windows
- 따로 설치해서 정상으로 실행되는 한컴오피스 `Hwp.exe`
- Python 3.10 이상
- `python-hwpx==2.24.0`
- 문서 생성·편집과 최종 GUI 판정을 맡는 HWPX/한컴 호스트 스킬

한컴오피스, Python, `python-hwpx`, 사용자 문서, 화면 캡처, 검수 영수증은 이 저장소에 들어 있지 않음.

Codex 사용자 범위에 설치:

```powershell
gh skill install wndi1130-dot/hancom-visual-qa-accelerator `
  hancom-visual-qa-accelerator@v1.1.0 --agent codex --scope user
```

Claude Code 사용자 범위에 설치:

```powershell
gh skill install wndi1130-dot/hancom-visual-qa-accelerator `
  hancom-visual-qa-accelerator@v1.1.0 --agent claude-code --scope user
```

`gh skill`은 아직 preview 기능임. 손으로 설치하려면 최신 GitHub Release의 ZIP을 받아 압축을 풀고, `skills/hancom-visual-qa-accelerator` 폴더를 쓰는 에이전트의 사용자 스킬 폴더에 복사하면 됨.

## 돌아가는 순서

```mermaid
flowchart LR
  A[manifest] --> B[enqueue, prepare]
  B --> C{세 구조 검사}
  C -- 거절 --> D[GATED_REJECT]
  C -- 통과 --> E[사용자 승인 1회]
  E -- burst-start --> F[한컴에서 문서 열기]
  F --> G[burst-review: 관측 기록]
  G -- 다음 문서 --> F
```

1. HWPX와 authoring plan을 manifest 하나에 넣음.
2. `enqueue`와 `prepare`로 SHA를 고정하고 세 구조 검사를 한 번에 돌림. 이 단계에서는 한컴을 열지 않음.
3. `status`로 거절된 문서가 없는지 보고, 화면 작업 승인을 한 번 받음.
4. `burst-start`가 실제 GUI 쪽에서 환경 지문을 잡고 첫 통과 문서를 직접 엶.
5. 창 제목이 맞는지, 필요한 페이지를 다 봤는지 확인하고 최종 증거만 남김.
6. `burst-review`로 본 것을 기록하면 이 도구가 연 Hwp만 닫고 다음 문서를 엶.
7. stale lease는 `recover --confirm-stale`로만 복구함.

명령 전체와 JSON 스키마는 [작업 흐름 문서](skills/hancom-visual-qa-accelerator/references/workflow.md)에 있음.

## 못 하는 것과 지키는 선

- 문서를 만들거나 고치지 않음. 그 일과 최종 시각 판정은 함께 쓰는 HWPX/한컴 스킬 몫임.
- Windows와 설치된 한컴오피스가 있어야 돌아감.
- 구조 검사가 시각 검수를 대신하지 못함. 실제 시험에서 흰색으로 숨긴 필수 문장이 세 구조 검사를 다 통과했는데, 최종 한컴 화면에서 걸렸음.
- `python-hwpx`는 `2.24.0`에 고정함.
- HWPX ZIP/XML을 손으로 다시 조립하지 않음.
- LibreOffice headless, Word COM, 백그라운드 한컴 COM은 쓰지 않고 보안 수준도 낮추지 않음.
- 리본에 보이는 `보안` 글자를 경고창으로 착각하지 않도록, 이 도구가 연 modal과 정확한 경고 문구를 함께 확인함.

문제를 알릴 때 개인 문서나 화면 캡처는 공개 이슈에 올리지 않았으면 함. 알리는 방법은 [SECURITY.md](SECURITY.md)에 적어 두었음.

## 더 보기

- [측정 기록](docs/measurements.md)
- [v1.0과 v1.1의 차이](docs/v1.0-vs-v1.1.md)
- [작업 흐름 문서](skills/hancom-visual-qa-accelerator/references/workflow.md)
- 스킬 원본: [`skills/hancom-visual-qa-accelerator`](skills/hancom-visual-qa-accelerator)
- 버전 ZIP: [`dist/hancom-visual-qa-accelerator-v1.1.0.zip`](dist/hancom-visual-qa-accelerator-v1.1.0.zip)
- ZIP SHA-256: [`dist/hancom-visual-qa-accelerator-v1.1.0.zip.sha256.txt`](dist/hancom-visual-qa-accelerator-v1.1.0.zip.sha256.txt)
- 의존성 출처: [`DEPENDENCIES.md`](DEPENDENCIES.md)

## 라이선스

MIT License. [`LICENSE`](LICENSE) 참고.

<sub>[귀제비](https://wndi1130-dot.github.io/)가 만들었음</sub>
