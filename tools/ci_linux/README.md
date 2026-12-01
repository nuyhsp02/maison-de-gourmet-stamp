# Linux 운영 런타임 검증

이 디렉터리는 [CI](../../.github/workflows/ci.yml)의 Linux 운영 대표 검사를 위한 공개 고정 입력과 실행 도구다. B안 승인에 따라 Linux·Windows Python 3.15.2·Frontend·PowerShell·공개 소스 감사를 `Required checks`에 연결한다. 기존 나머지 Python 5개 환경은 별도 호환성 검사로 전체 시험을 계속 실행하며 실패를 숨기지 않는다. 실제 실행 결과와 정책 적용 기록은 아래의 후속 기록에서 구분한다.

현재 목적은 PR #5의 전체 Python 회귀를 실제 Linux 운영 런타임에 대응하는 환경에서 검사하는 것이다. PR #4의 10개 의존성 검증은 당시 커밋과 아래 이력에 보존한다. 운영 DB, 고객 자료, QR, 계정, 운영 설정 및 비공개 배포 패키지는 입력으로 사용하지 않는다. PROD의 모든 호스트 조건이나 Windows의 간헐 부하 실패를 재현·해결한다고 주장하지 않는다.

기존 CI의 `ubuntu-latest`와 `setup-python`의 버전 선택만으로는 Ubuntu 배포판 Python 빌드나 실제 로드되는 SQLite까지 고정되지 않는다. 따라서 그 기존 검사를 운영 대표 검사라고 이름만 바꾸지 않고, 확인된 운영 지문과 공개 공급 입력을 함께 고정한다. 기존 Ubuntu·Windows 호환성 시험은 보존한다.

## 고정한 입력과 비교 범위

[inputs.lock.json](inputs.lock.json)이 공개 다운로드 위치, 버전 및 해시의 기준이다.

| 입력 | 고정·검증 기준 |
| --- | --- |
| CPU·기반 이미지 | `linux/amd64`, Ubuntu 이미지와 amd64 manifest digest |
| 빌더 | BuildKit 이미지 digest, 실행마다 새 `docker-container` 빌더 |
| Ubuntu 패키지 | `20261118T120000Z` snapshot, 기존 112개 버전 유지 + HTTPS 시험용 3개 고정 버전 |
| Python | `3.12.3-1ubuntu0.17`, 전체 빌드 문자열·설정·실행 파일 해시 |
| SQLite | 공식 3.51.3 소스의 SHA-256·SHA3-256, source ID·compile options·실제 로드한 공유 라이브러리와 해시 |
| Python 패키지 | 공개 wheel의 URL·버전·크기·SHA-256, 기존 저장소 lock 파일 해시 |
| 실행 대상 | `prepare --ref`로 지정한 Git 소스와 그 지문 |

Ubuntu snapshot은 [공식 서비스의 고정 시점 기능](https://snapshot.ubuntu.com/)을 사용한다. 배포 목록의 서명은 Ubuntu archive keyring으로 검증해야 하며, 다운로드 실패를 `trusted=yes`나 서명 검사 해제로 우회하지 않는다. 기반 이미지·패키지·소스 중 하나라도 요구한 지문과 다르면 비교를 실패로 남긴다.

가상환경의 역할은 구분한다.

- **브랜치 검사 환경 (`test`):** 현재 `requirements-windows.lock`의 Linux/Python 3.12 조건에 해당하는 런타임 13개와 `requirements-test.lock`의 테스트 패키지 5개를 `/opt/test/.venv`에 설치한다. PR #5 원래 lock을 그대로 사용하며, Windows Python 3.15용 cffi 2.1.1 조건을 Linux cffi 2.0.0으로 덮어쓰지 않는다.
- **PROD 비교 환경:** 런타임 13개를 별도 가상환경에 설치해 지문만 비교한다. 이 환경에서 운영 앱을 기동하거나 운영 자료를 열지 않는다. PROD 비교 가상환경 자체에서는 앱 회귀를 실행하지 않는다. 전체 회귀는 별도의 브랜치 검사 환경에서 수행한다.

현재 실행 도구는 검토한 PR #5 lock 해시만 허용한다. 향후 의존성 변경 시 source lock과 공개 wheel·지문 조건을 함께 검토해야 하며, 잠금 파일을 다른 브랜치의 값으로 덮어써 통과시키지 않는다. Ubuntu에 고정된 Node 18.19.1로 실행하는 로컬 JavaScript 검사도 기존 Frontend CI의 Node 24 검사를 대체하지 않는다.

Python·SQLite·패키지 지문이 일치해도 호스트 커널, 저장장치의 지연, 가상화, CPU 여유 및 실제 동시 요청량이 같다는 증거는 아니다. Linux에서도 공통 쓰기 잠금의 15초 대기가 초과되어 일시적 503이 발생할 가능성은 남는다.

생성된 로컬 이미지 ID는 해당 실행의 빌드·지문·시험을 연결하는 식별자일 뿐, 새 Runner가 받아야 할 공급 원본이나 재현 성공 기준이 아니다. 이미지 전체의 비트 단위 동일성을 주장하지 않으며, 공개 고정 입력에서 핵심 바이너리와 지정 런타임 조건이 다시 만들어지는지를 검사한다.

## 실행 절차

아래 인터페이스는 `run.py`의 준비·빌드·비교·시험 단계를 순서대로 실행하는 로컬 절차다. 저장소 루트에서 실행하고, 결과 경로는 저장소 밖의 **새 절대 경로**를 사용한다. 기존 산출물이나 빌드 캐시를 성공 근거로 재사용하지 않는다.

호스트에는 Python 3.9 이상, Git, curl, zstd와 실행 가능한 Docker/Buildx가 필요하다. 도구가 없으면 설치를 자동 수행하지 않는다. 빈 Ubuntu 이미지의 HTTPS 인증서 묶음은 해시가 고정된 공개 Ubuntu `ca-certificates` 패키지에서 추출하며, Mac 인증서나 운영 키를 복사하지 않는다.

```sh
python3 tools/ci_linux/run.py prepare --ref HEAD --output /absolute/new/linux-ci-evidence
python3 tools/ci_linux/run.py build --output /absolute/new/linux-ci-evidence
python3 tools/ci_linux/run.py verify --output /absolute/new/linux-ci-evidence
python3 tools/ci_linux/run.py test --output /absolute/new/linux-ci-evidence
```

1. `prepare`: 지정 ref와 기존 lock 파일을 확인하고 공개 입력을 해시 검증한다. 현재 작업 트리의 미커밋 앱 변경을 `HEAD` 검증으로 표시하지 않는다.
2. `build`: 새 빌더에서 `--no-cache --pull`로 한 번 빌드한다. 이전 사설 이미지, 서버 파일 또는 비공개 패키지를 가져오지 않는다.
3. `verify`: 실제 컨테이너 런타임과 잠긴 기대값을 비교한다. 빌드 문자열만 보고 SQLite를 판정하지 않으며, 실제 source ID·옵션·로드 파일 해시까지 확인한다.
4. `test`: 지정 소스의 `app/tests`와 `tests` 전체를 한 번 실행한다. **시험 제한은 600초**이며 기존 원본 400명·동시 30개 부하, 15초 admission 제한, 트랜잭션 경계와 SQLite 내구성을 유지한다.

어느 단계든 실패하면 다음 단계로 진행하지 않는다. 실패 로그를 보존하고 원인을 보고한다. 성공할 때까지 자동 재실행하거나 timeout을 늘리는 절차는 없다. 이미지 빌드에 필요한 시간과 기존 회귀의 600초 제한은 구분한다.

## 초기 비활성 GitHub 연결 예시 — 당시 준비 기록

2026-12-01 후속 로컬 검증에서 공개 고정 입력의 새 빌드·PROD 지문·PR #4 전체 회귀가 통과했다. **GitHub-hosted Runner 재현과 B안 필수 검사 변경은 아직 미실행·미적용**이다. 이 예시는 기존 CI에 추가할 job의 준비안이며, 파일 준비만으로 활성 워크플로나 보호 규칙이 바뀌지 않는다.

첫 Runner 검증과 정책 적용을 구분한다.

1. **Runner 검증만 승인된 경우:** 아래 `linux-operating` 후보만 기존 `ci.yml`에 추가하는 안이다. 기존 Python 6개 조합과 기존 `Required checks` 집계는 그대로 둔다. 후보가 성공해도 기존 필수 실패를 통과로 바꾸지 않는다. 별도의 워크플로나 레지스트리를 만들지 않는다.
2. **B안이 별도 승인된 경우:** 기존 비활성 B안의 Linux 차단 자리표시자를 아래 job으로 교체한다. `windows-supported`는 Windows 3.15.2, `compatibility`는 Ubuntu 3.12·3.13·3.15.2와 Windows 3.12·3.13의 원래 5개 조합을 유지한다. `Required checks`는 Linux·Windows 후보와 기존 Frontend·PowerShell·공개 소스 검사 5개 job의 결과가 정확히 `success`일 때만 성공한다.

두 비활성 변경안은 이번 준비 결과물에 보존했으며 `.github/workflows`에는 적용하지 않았다. 둘은 기존 `ci.yml`에 대한 대안이므로 동시에 두 워크플로로 추가하지 않는다. 성공할 때까지 반복하지 않고, 각 workflow run에서 공개 입력 준비 → 깨끗한 빌드 1회 → 지문 → 전체 회귀 1회를 순서대로 진행한다. 각 단계 실패 시 후속 단계는 실행하지 않으며 로그·JSON만 보존한다.

기존 트리거를 유지하므로 PR #4 브랜치에 한 번 push하면 push용과 main 대상 PR용 workflow가 각각 실행될 수 있다. 이는 한 run의 재시도가 아니지만 Linux 빌드는 총 2회 발생할 수 있으므로 다음 실행 승인에 포함해야 한다. 후보 실행을 총 1회로 한정한다면 승인 전에 대상 이벤트를 정하고 해당 준비안을 별도로 대조해야 하며, 이번에는 트리거를 임의로 줄이지 않았다. 별도 dispatch나 실패 재실행은 계획에 포함하지 않는다.

```yaml
linux-operating:
  name: Linux production runtime
  if: github.event_name == 'push' && github.ref == 'refs/heads/fix/transaction-write-scope'
  runs-on: ubuntu-24.04
  timeout-minutes: 30
  steps:
    - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
      with:
        persist-credentials: false
    - name: Check host tools without installing or replacing them
      shell: bash
      run: |
        set -euo pipefail
        printf 'EVIDENCE=%s/linux-runtime-%s-%s\n' "$RUNNER_TEMP" "$GITHUB_RUN_ID" "$GITHUB_RUN_ATTEMPT" >> "$GITHUB_ENV"
        test "$(uname -m)" = x86_64
        for tool in python3 git curl zstd docker; do command -v "$tool"; done
        docker buildx version
        docker info --format '{{.Architecture}}'
        test "$(git rev-parse HEAD)" = "$GITHUB_SHA"
    - name: Prepare pinned public inputs for the checked-out commit
      run: python3 tools/ci_linux/run.py prepare --ref HEAD --output "$EVIDENCE"
    - name: Build once without cache or download retries
      run: python3 tools/ci_linux/run.py build --output "$EVIDENCE"
    - name: Verify PROD and PR4 runtime fingerprints
      run: python3 tools/ci_linux/run.py verify --output "$EVIDENCE"
    - name: Run unchanged Python and JavaScript suites once
      timeout-minutes: 10
      run: python3 tools/ci_linux/run.py test --output "$EVIDENCE"
    - name: Retain runtime and regression evidence on success or failure
      if: always() && env.EVIDENCE != ''
      uses: actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02 # v4.6.2
      with:
        name: linux-runtime-${{ github.run_id }}-${{ github.run_attempt }}
        path: |
          ${{ env.EVIDENCE }}/*.log
          ${{ env.EVIDENCE }}/*.json
        if-no-files-found: warn
        retention-days: 30
```

위 30분은 공개 입력 준비·이미지 빌드·검증을 포함한 전체 job 상한이며 회귀의 600초 및 앱 admission 15초는 그대로다. 기존 Windows·호환성 Python job의 10분 제한도 유지한다. 새 Runner에 필요한 host 도구가 없거나 digest·서명·크기·해시 검증이 실패하면 설치·다른 버전 대체·재실행으로 우회하지 않고 중단한다. `ubuntu-24.04`는 host 선택이며 컨테이너 안의 실제 운영 런타임은 고정된 Ubuntu digest·snapshot·빌드 지문으로 검증한다.

`prepare --ref HEAD`는 Actions가 checkout한 커밋을 그대로 사용한다. push에는 push SHA, PR에는 GitHub의 시험 merge SHA가 기록된다. 과거 로컬 c629758 결과를 새 SHA의 성공으로 사용하지 않는다. 기존 helper의 source lock 검사와 `SOURCE.json`·`CONTEXT.json`으로 소스·입력을 연결한다. 호스트에는 운영 비밀값·AWS 인증·고객 DB·Docker 로그인 없이 공개 입력만 사용한다.

업로드는 최상위 `.log`·`.json`만 허용하며 DB·wheel·소스 tar·컨테이너 파일시스템은 제외한다. PR #4의 원본 시험은 Python 전체 `app/tests tests`, JavaScript 전체 `app/tests/*.test.cjs`, 400명·동시 30 원본 부하를 포함한다. PR4 10개 런타임+시험 5개와 PROD 비교 13개 런타임의 분리를 유지한다. Node 18.19.1 컨테이너 시험과 기존 Frontend Node 24 검사는 서로 대체하지 않는다.

2026-12-01 읽기 전용 확인에서 main은 `Required checks`(GitHub Actions app ID 15368), strict 최신 base, 관리자 적용, 대화 해결 조건을 요구하며 force push와 삭제를 금지한다. 별도 ruleset은 없었다. **이름을 유지하므로 보호 규칙을 완화할 필요가 없다.** 다만 집계가 요구하는 환경의 변경 자체는 정책 변경이므로 별도 승인이 필요하다. `Required checks`를 다른 워크플로에 중복 생성하지 않는다. [GitHub 보호 규칙 설명](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches)

B안 집계는 `always()`로 실행하고 필수 5개 job 결과의 정확한 키 집합을 검사한다. `failure`, `cancelled`, `skipped`, 누락·비정상 결과는 거부한다. `continue-on-error`와 테스트 삭제·새 skip은 사용하지 않는다. 추가 호환성 job은 기존 실패 종료 코드와 로그를 유지한다. **필수만 성공하고 호환성이 실패한 실행은 전체 CI 성공이 아니다.** 호환성 결과에서 공통 무결성·트랜잭션·중복 처리·인증/권한 결함이 나타나면 비필수라는 이유로 무시하지 않고 병합을 보류한다.

PR #5는 현재 PR #4 브랜치를 base로 사용하지만 런타임 lock에 PyNaCl·cffi·pycparser가 추가돼 있다. 이 PR4 전용 `prepare`를 그대로 적용하면 lock 불일치로 중단되는 것이 정상이다. PR5를 동기화하거나 main base로 변경하기 전, 해당 브랜치 의존성을 별도로 연결하고 같은 지문·전체 회귀 기준으로 검증해야 한다. PR4 검증 성공을 PR5의 운영 코드 검증으로 확대하지 않는다. 이번에는 PR5 소스·base·Draft 상태를 바꾸지 않는다.

## 무결성 검사 범위 정정

기존 [원본 부하 시험](../../app/tests/test_load.py)은 400명·4,000개 적립·400개 보상 감사의 최종 건수, 중복 적립 거부, 고객별 최초 지급 성공·지급 후 상태와 `PRAGMA integrity_check`를 확인한다. **이 함수가 `PRAGMA foreign_key_check`까지 실행한다는 표현은 정확하지 않으며 정정한다.** 외래키 검사는 [별도 admission 진단 도구](../../tests/b_admission_probe.py)의 사후 검사에 있다. 이번 원본 전체 회귀의 성공을 그 별도 진단 도구를 실행한 결과로 확대하지 않는다.

부하 시험이 앞선 요청 실패에서 중단되면 함수 마지막의 건수·무결성 assertion에 도달하지 못할 수 있다. 따라서 과거 실패 실행을 무결성 검증 완료로 표시하지 않는다. [DEV-008](../../docs/devlog/DEV-008-python315-runtime.md)과 [DEV-009](../../docs/devlog/DEV-009-b-admission-bounded-investigation.md)의 Windows 실패·원인 미확정 기록은 보존한다.

## 현재 검증 상태

| 항목 | 상태 |
| --- | --- |
| 잠금 입력을 사용한 새 이미지 빌드 | 2026-12-01 09:35–09:38 KST 후속 1회 성공. 앞선 공급 실패 기록은 아래 보존 |
| PROD 대응 런타임 지문 비교 | 후속 새 이미지에서 PROD·PR4 각각 19/19, 핵심 바이너리 3/3 일치 |
| 해당 이미지의 PR #4 전체 회귀 1회 | Python 120/120·JavaScript 41/41, 원본 부하 21.972초 통과 |
| 준비 파일·로그·JSON 공개 검수 | 새 파일 5개와 공개 실행 기록의 제한된 패턴 검사 통과; 완전한 비밀 탐지 보장은 아님 |
| GitHub job 활성화·CI 실행 | 미적용 |
| 필수 검사 및 브랜치 보호 정책 적용 | 미적용 |

대상 소스는 `c629758818f874154773e68f186cb0edeecde806`이다. 2026-12-01 03:28:30–04:06:06 KST에 새 전용 빌더로 `--no-cache --pull` 빌드를 한 번 실행했다. Ubuntu 서명 목록 조회는 통과했으나 아래 패키지 수신이 최종 HTTP 503으로 실패하여 설치 명령이 종료됐다.

- `libgdbm6t64=1.23-5.1build1`
- `openssl=3.0.13-0ubuntu3.16`
- `binutils=2.42-4ubuntu2.10`
- `libisl23=0.26-3build1.1`

APT 자체의 전송 재요청은 원본 로그에 보존했다. 새 빌드를 반복하거나 공급 시점·패키지 버전·서명 검증을 바꾸지 않았다. 해당 임시 빌더·컨테이너·저장 볼륨은 제거됐으며 새 후보 이미지가 없으므로 Python·JavaScript 회귀 실행 수는 각각 0회다. 이전 후보의 120/120·41/41 성공을 이번 실행 결과로 사용하지 않는다. 공급 서버가 503을 반환한 것은 확인했지만 그 내부 원인은 확인하지 못했다. 새 런타임의 일치·불일치 판정도 아직 없다.

빌드 전에는 Mac Python 3.9의 `data.tar.zst` 해석 실패 1건이 있었다. 이미 설치된 zstd를 사용하도록 보완한 뒤 새 준비 폴더에서 공개 입력 27개를 검증했다. 이는 이미지 재빌드나 회귀 재실행이 아니며 실패 기록도 보존했다.

다음 최소 조건은 같은 버전·무결성 기준을 유지한 공개 공급 경로 확인, 별도 승인된 깨끗한 빌드 1회, 지문 통과 후 원본 회귀 1회다. 이를 통과하기 전에는 B안 적용 준비 완료로 판정하지 않는다. 이후에도 GitHub 실행·정책 적용·commit·push는 별도 승인 대상이다.

## 후속 기록 위치와 학습 사항

결정과 검증 결과는 기존 [DEV-009](../../docs/devlog/DEV-009-b-admission-bounded-investigation.md)의 B안 후속 섹션에 연결하는 것을 우선한다. 별도 ADR이 필요하면 [ADR 인덱스](../../docs/decisions/README.md)와 PR #5의 최신 번호를 함께 확인한 뒤 다음 빈 번호를 사용한다. 현재 PR #4에 보이지 않는 후속 ADR 번호를 임의로 재사용하지 않는다. 기존 실패 기록을 덮어쓰거나 중복 운영 문서를 만들지 않는다.

1. **이름보다 실제 엔진을 확인한다.** 같은 Python 버전이라도 SQLite source ID·컴파일 옵션·로드 파일은 다를 수 있다.
2. **공개 입력과 검증 결과를 연결한다.** digest·snapshot·wheel 해시와 새 빌드 기록이 있어야 다른 환경에서도 재현 가능성을 평가할 수 있다.
3. **운영 대표성과 호환성을 구분한다.** 필수 검사 범위를 정해도 호환성 실패 자체와 새로운 공통 결함의 검토 의무는 사라지지 않는다.
4. **시험이 실제 확인한 범위만 주장한다.** 전체 회귀, 원본 부하의 마지막 assertion, 별도 외래키 진단은 서로 다른 증거다.
5. **가용성 위험과 정합성 결함을 구분한다.** 알려진 503은 상태 확인과 안전한 수동 재시도 대상으로 남으며, 실패 원인 해결이나 데이터 무결성 보장을 뜻하지 않는다.

## 2026-12-01 공급 재확인 후속 기록

04:11 KST에 이전 실패 URL 4개를 각각 한 번 GET했다. binutils는 HTTP 200과 공식 목록 SHA-256 일치를 확인했고 libgdbm6t64도 HTTP 200이었다. OpenSSL·libisl23은 계속 HTTP 503이며, libgdbm6t64의 공식 목록 요청도 503이어서 그 파일의 공식 해시 대조는 미완료다. 따라서 조건부 승인된 추가 빌드와 회귀는 실행하지 않았다. 고정 입력과 빌드 도구는 바꾸지 않았다. 근거와 남은 한계는 [DEV-009 후속 기록](../../docs/devlog/DEV-009-b-admission-bounded-investigation.md)에 연결했다.

## 2026-12-01 고정 빌드 성공 및 Runner 준비

09:33 KST 같은 snapshot에서 이전 실패 4개 파일을 각각 한 번 조회해 HTTP 200·공식 크기·SHA-256 일치와 목록 서명을 확인했다. `libgdbm6t64`의 공식 해시 대조도 완료했다. 09:35:47–09:38:48 KST 새 전용 빌더의 `--no-cache --pull` 빌드 1회가 성공했고 임시 빌더를 정리했다. 첫 실패를 재분류하지 않으며 공급자의 내부 원인·앞으로의 가용성을 확정하지 않는다.

후속 성공 때 임시 recipe에 적용한 변경은 두 APT 호출의 `Acquire::Retries=0`뿐이었다. 이번 Runner 준비에서 그 두 옵션을 로컬 Dockerfile에 반영했다. 이 파일은 성공한 recipe와 바이트가 같으며 snapshot·112개 버전·공개 소스·lock·지문·시험 조건은 바꾸지 않았다. 이번 준비 작업에서 추가 빌드나 앱 회귀를 실행하지 않았다.

새 이미지의 Python 전체 빌드·ABI, Python·`_sqlite3`·SQLite 공유 라이브러리 해시, SQLite source ID·39옵션·로드경로 및 의존성이 기존 PROD 측정과 일치했다. PR4 전체 회귀는 Python 120/120(69.68초), JavaScript 41/41, 원본 400명·동시 30 부하 21.972초로 각각 1회 통과했다. 실패·skip·timeout 없음. 15초 admission 및 600초 회귀 제한은 유지했다. 과거 후보 성공이나 Windows 실패와 구분한다.

새 GitHub Runner에서는 아직 실행하지 않았다. B안 정책·보호 규칙·활성 CI도 미변경이며, 실제 Runner 실행 및 정책 적용·commit·push는 별도 승인 대상이다. 런타임 재현 성공은 host CPU·디스크·스케줄링 성능 동일성이나 Windows 간헐 503 해결을 뜻하지 않는다.

## 2026-12-01 GitHub Runner 한정 실검증 승인

이번 승인으로 실제 CI에는 **Runner 검증안의 Linux 후보 하나만** 포함한다. 조건은 `github.event_name == 'push' && github.ref == 'refs/heads/fix/transaction-write-scope'`다. 한 번의 브랜치 push가 기존 push·PR workflow를 모두 생성하더라도 Linux는 push에서만 1회 실행한다. PR 쪽 후보의 `skipped`는 의도한 이벤트 분리이며, Linux 검증 성공으로 집계하지 않는다. 별도 dispatch·실패 재실행·B안 적용·PR 병합은 승인 범위가 아니다.

위의 두 초안 및 공급 실패 기록은 각 준비 시점의 이력이다. 이번 선택은 기존 필수 집계와 6개 Python 환경을 유지하는 첫 번째 안이며 B안 집계로 교체하지 않았다. `Required checks`가 성공하더라도 별도 Linux 후보가 실패하면 Runner 재현 검증은 실패다. 반대로 Linux 후보가 성공해도 기존 Windows/Required checks 실패를 통과로 바꾸지 않는다.

커밋에는 실행에 필요한 Dockerfile·run.py·fingerprint.py·inputs.lock.json과 이 설명, CI 후보 및 DEV-009의 이번 근거만 포함한다. 다른 로컬 문서 현행화와 PR #5 변경은 별도로 보존한다. 실제 Runner 결과는 해당 커밋의 Actions 로그·런타임 artifact 및 실행 보고서로 확인한다. 기록된 이전 로컬 120/120·41/41 수치를 새 Runner 결과로 대신하지 않는다.

Push 전 actionlint 1.7.12가 job 수준의 `runner.temp` 참조 위치를 거부했다. 경로 설정을 run 단계의 `RUNNER_TEMP`와 `GITHUB_ENV`로 옮겼고, 증거 경로가 설정된 경우에만 업로드하도록 제한했다. 이는 준비안의 구문 오류 수정이며 빌드·회귀 또는 운영 설정 변경이 아니다. 최초 lint 실패도 검증 기록에 보존한다.

## 2026-12-01 B안 필수 검사 정책 적용

직전 커밋 `20d0a7c23372bd60dde967a31e30bbb9bf1a34a5`의 [push 실행](https://github.com/nuyhsp02/maison-de-gourmet-stamp/actions/runs/46549816680)에서 무캐시 Linux 빌드 1회, PROD/PR4 지문 각각 19/19, Python 120/120, JavaScript 41/41, 원본 400명·동시30 부하를 통과했다. [PR 실행](https://github.com/nuyhsp02/maison-de-gourmet-stamp/actions/runs/46549824361)에서는 당시 승인 범위에 따라 Linux만 생략됐으며 기존 검사는 모두 성공했다. 이 과거 성공으로 이번 PR 필수 Linux 실행을 대신하지 않는다.

이번 사용자 승인은 B안의 필수/호환성 분리 적용·선별 commit·일반 push·실제 CI 확인까지다. 기존 비활성 B안 초안의 job 분리와 엄격한 집계를 재사용하며, Linux 본문은 actionlint 오류를 이미 수정하고 Runner에서 검증한 현재 구현을 유지한다.

- 필수: `linux-operating`, `windows-supported`(Windows Python 3.15.2와 수정 SQLite 검사), `frontend`, `powershell`, `public-source`.
- 호환성: Ubuntu Python 3.12·3.13·3.15.2, Windows Python 3.12·3.13. 원래 lock·전체 시험·제한시간을 유지하고 `fail-fast: false`로 다른 조합의 결과도 보존한다. `continue-on-error`는 사용하지 않는다.
- 집계: 이름은 기존 `Required checks` 하나다. `if: always()`와 필수 5개 `needs`를 사용하고, 정확한 결과 집합 및 모든 값이 `success`인지 확인한다. 실패·취소·생략·누락·잘못된 결과는 성공 처리하지 않는다. 호환성 실패 시 전체 workflow는 실패로 남으며 필수 집계 성공을 전체 CI 성공이라고 표현하지 않는다.
- 이벤트: Linux의 기존 push-only 조건을 제거한다. 기존 push·PR·수동 실행 트리거를 유지하여 PR에서는 checkout한 실제 merge SHA로 빌드·지문·전체 회귀를 수행한다. 한 번의 push가 Push와 PR 실행을 만들면 Linux도 각각 1회 실행된다. 중복을 피하기 위한 Required checks 생략이나 이전 push 결과 재사용은 하지 않는다. 두 실행은 자동 재시도가 아니다.
- 보존: 기존 Windows의 push 전용 `[b-probe]`·`[field-tool]` 옵트인 경로, 15초 admission, 600초 회귀, 400명·동시30 원본 시험, 트랜잭션·내구성·무결성 검사를 변경하지 않는다.

main 보호 규칙의 `Required checks` 이름과 GitHub Actions 앱 연결은 유지하며 보호 규칙 자체를 수정하지 않는다. PR #5의 head/base 설정·코드·13개 의존성도 이번에 동기화하지 않는다. PR #5에 이 CI를 연결하기 전에는 해당 lock과 소스에 맞는 별도 검증이 필요하다.

이번 커밋의 결과는 해당 SHA의 Push·PR Actions와 artifact에서 각각 확인한다. 이 기록은 실행 전 적용 범위이며 아직 그 실행의 성공을 선언하지 않는다. 공급·빌드·지문·필수 시험 실패 시 로그를 보존하고 성공할 때까지 재실행하지 않는다. 호환성 실패에서 공통 데이터 무결성·인증·트랜잭션 결함이 의심되면 필수 집계 결과와 관계없이 병합을 보류한다. 과거 Windows 간헐 503 원인은 계속 미해결이며 이 정책은 Windows 현장 운영 승인이나 PR 병합 승인이 아니다.

## 2026-12-01 PR #5 의존성·HTTPS 검증 연결

PR #4 병합 후 PR #5를 최신 main과 동기화하면서 B안 필수 집계 및 호환성 5개 환경을 유지한다. 과거 PR #4의 10개 런타임 환경을 그대로 최신 앱 검사에 사용하면 연락처 암호화 의존성이 빠지므로, 현재 브랜치 lock에 이미 존재하는 PyNaCl·cffi·pycparser를 포함한 13개 런타임과 시험 5개를 별도 `test` 가상환경에 연결했다. 기존 공개 입력에 이 13개 wheel이 모두 있어 새 wheel이나 버전 대체는 필요하지 않았다.

- `requirements-windows.lock`의 검토된 SHA-256은 `2bbeeabe8222ffb274d997d0bad5481da6c37d260861e51c34f678ce00d4419c`다. `requirements-test.lock` 및 원본 테스트 조건은 유지한다.
- Python 3.12.3·SQLite 3.51.3·source ID·39개 컴파일 옵션·핵심 바이너리 3개 지문, Ubuntu/BuildKit digest·snapshot·기존 APT 112개 버전·PROD 13개 기대값은 변경하지 않는다.
- 테스트 환경의 역할 이름은 `pr4`에서 `test`로 바꿨다. 과거 PR4 모드를 잘못 재사용하면 실패하도록 하며, source lock 불일치도 다운로드 전에 거부한다. PROD 비교 환경은 계속 별도다.
- HTTPS 통합시험에 필요한 `htpasswd`를 확보하기 위해 같은 snapshot에서 `apache2-utils=2.4.58-1ubuntu8.19`, `libapr1t64=1.7.2-3.1ubuntu0.1`, `libaprutil1t64=1.6.3-1.1ubuntu7.1` 세 패키지만 추가 고정했다. 기존 112개 버전 변경 없이 총 115개를 확인한다. 기존 이미지의 서명 검증된 공식 목록과 InRelease 서명을 확인했으며 의존성 시뮬레이션은 업그레이드 0·신규 3·삭제 0이었다.
- 해당 공식 파일 세 개를 각각 한 번 다운로드해 HTTP 200 및 공식 크기·SHA-256을 확인했다. 순서대로 100756/107650/92674바이트이며 SHA-256은 `c924933d3667e10a413f4f1403f50acadbed068aa3e3abd481b0911f74413558`, `3c719ecc010f5ad3aadb19dc192fc24eb4e0f2293ace527e9a8532810df14a92`, `f39c3cd8a87076d3bd586c192a25ed98c9c5b5ce80d37f92ce66021722995aba`다. Docker 빌드는 기존 APT 공식 서명·패키지 무결성 검증을 그대로 사용한다.
- 필수 Linux 회귀에는 `MAISON_HTTP_TESTS=1`과 `MAISON_HTTPS_TEST=1`을 전달한다. HTTPS 실행 도구가 없으면 시험을 생략하여 통과하지 않고 기존 시험이 실패한다. 기존 Ubuntu 3.13의 HTTPS 설치/검사 및 Frontend 관리자 시험도 CI에서 보존한다.

컨테이너는 네트워크 차단·읽기 전용 root·비특권 UID·임시 합성 자료만 사용한다. 실제 운영 DB·키·QR·설정은 입력에 포함하지 않는다. 기존 Git 소스 재구성·tree 지문 검증, 원본 400명·동시30·15초 admission·600초 전체 회귀 조건을 유지한다. 이번 변경은 검증 입력 연결이며 아직 이 변경의 전체 빌드·지문·회귀·GitHub 결과를 성공으로 선언하지 않는다. 각 결과는 해당 소스와 실제 실행 증거로 구분한다.

후속 로컬 실행은 `967a57e105c37f8683b9a179ac0a853db2782338`의 커밋 소스로 한 번 수행했다. 캐시 없는 고정 빌드와 임시 빌더 정리가 성공했고, PROD·브랜치 지문은 각각 19/19였다. Python 전체 571/571(484.19초, 기존 568개와 입력 보호 시험 3개), JavaScript 141/141이 실패·생략 없이 통과했다. 원본 400명·동시 30 부하 시험은 28.048초에 성공했으며 15초 admission·600초 전체 제한은 그대로다. HTTPS 통합시험을 명시적으로 켰고 실제 운영 자료는 사용하지 않았다. 이 결과는 로컬 격리 실행이며, 최종 커밋의 Push·PR Actions 성공을 대신하지 않는다. GitHub 실행은 PR #5의 해당 HEAD 검사와 artifact에서 별도로 확인한다.
