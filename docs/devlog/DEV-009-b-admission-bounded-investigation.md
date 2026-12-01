# DEV-009 · B 방식 간헐 admission timeout 한정 조사

기록일: 2026-10-31 (Asia/Seoul). 대상 [Draft PR #4](https://github.com/nuyhsp02/maison-de-gourmet-stamp/pull/4). [DEV-006](DEV-006-windows-concurrency-investigation.md)~[008](DEV-008-python315-runtime.md)의 근거를 보존합니다. A/B 실험을 다시 만들지 않습니다.

## 기존 사실과 이번 조사 범위

[41083540047 / Windows 3.15.2](https://github.com/nuyhsp02/maison-de-gourmet-stamp/actions/runs/41083540047/job/124158634903)은 수정 SQLite 3.53.4에서도 원본 400명/동시 30개 검사가 503으로 실패했습니다. 97 passed/1 failed, admission timeout 경고 7건, SQLite OperationalError 로그 0건입니다. 이 로그에는 대기 중 다른 요청의 진행/COMMIT/close 구간이 없어 느린 직렬 쓰기와 특정 요청의 장기 배제를 구분할 수 없습니다. 이후 같은 앱 코드의 성공 CI가 있어도 해결 근거로 바꾸지 않습니다.

[Python Lock 문서](https://docs.python.org/3.15/library/threading.html#lock-objects)는 대기 스레드 중 누가 다음에 획득하는지 정의하지 않습니다. 불공정성은 가능한 가설이며 이 사실 자체가 이번 실패의 원인 증명은 아닙니다. [SQLite WAL 문서](https://sqlite.org/wal.html#automatic_checkpoint)는 COMMIT/마지막 연결 close에서 자동 checkpoint가 생길 수 있음을 설명합니다. close와 COMMIT의 겹침만으로 내부 checkpoint나 OS 원인을 확정하지 않습니다.

## 제한된 계측 설계

운영 app.py, 스키마, 설정, 15초, 내구성, 원본 test_load.py를 바꾸지 않습니다. `tests/b_admission_probe.py`는 명시적으로 실행할 때만 쓰는 pytest 플러그인입니다. 기존 원본 비계측 함수는 그대로 실행하고, 기존 timed twin에만 native Lock/연결 관찰자를 추가합니다. SQL/매개변수/고객 ID/QR/쿠키/오류 문자열을 기록하지 않습니다.

- 대기·보유 평균/최대/p95/p99, 최대 대기자 수, 503/OperationalError 분류
- 느린 대기 중 다른 획득/나중 진입자 획득/성공 POST 응답 수와 보유·COMMIT·close 겹침
- BEGIN/쓰기 SQL/COMMIT/rollback/연결·초기 PRAGMA/close 구간 및 느린 보유 분해
- 원본과 계측 각각 종료 후 별도 읽기 연결로 고객/스탬프/지급, 중복, FK, 무결성, 지급-완성 관계 확인

성공이면 원본 함수의 400/4000/400과 모든 기존 조건을 그대로 요구합니다. 실패 후 부분 DB 검사는 성공 고객 400명 완료 주장과 구분합니다. 계측은 추가 Python 작업/짧은 내부 mutex로 스케줄링을 바꿀 수 있으므로 원본 비계측 결과를 우선 보존합니다. close 겹침 합계는 동시 연결 시간을 더하므로 실제 벽시계보다 클 수 있습니다. SQLite 내부 checkpoint를 직접 계측하거나 강제 checkpoint를 실행하지 않습니다.

추가 Windows **진단 실행 상한은 3회**, 우선 1회 실행합니다. `[b-probe]`가 포함된 push 커밋의 Windows 3.15.2 CI 한 작업만 opt-in하며, 일반 PR/다른 버전의 필수 검사는 원래 전체 검사 명령을 유지합니다. 자동 재시도는 없고 추가 진단 없이 생성되는 통상 필수 CI를 진단 반복으로 세지 않습니다. 진단 결과와 원본 PR CI 결과를 함께 기록합니다. 결과 확인 전 공정 큐나 추가 운영 변경은 하지 않습니다.

## 개선 후보의 최소 비용과 위험 (아직 구현하지 않음)

| 선택지 | 필요한 구현/검증 | 판단 조건과 위험 |
|---|---|---|
| 현 B 유지 | 운영 코드 변경 없음, 실패 안내·상태 재조회·수동 재시도 절차 확인 | 원인 미확정이면 기본값. 합성 실패를 해결로 표현하지 않음 |
| 임계 구간 추가 축소 | 재검증/쓰기/COMMIT/rollback을 밖으로 옮기지 않음 | 현재 안전 경계상 명백히 제거할 I/O가 확인되지 않음 |
| 공정한 admission | 작은 FIFO ticket/deque+Condition, timeout 취소/취소된 head 제거/예외 해제 테스트 필요 | 후발 요청의 반복 추월 근거가 있을 때만 후보. 느린 COMMIT 총량은 해결하지 못하고 head-of-line 지연·교착 위험 추가 |
| 별도 writer worker | 큐/수명/종료/예외/결과 전달까지 추가 검증 | 현재 한정 조사에 과도함. 필요성 확인 전 도입하지 않음 |

시간 제한 증가·모든 POST 자동 재시도·synchronous 완화는 후보에서 제외합니다.

## 운영 규모와 수용 기준 제안

합성 검사는 400명 각각 새 세션 1+적립 11(중복 1 포함)+지급 1로 총 5,200회 POST를 30개 작업에서 지체 없이 보냅니다. 실제 카페의 동시에 열린 고객 화면 30개와 같은 요청량이 아닙니다. 이 검사는 그대로 정합성/최악 부하 회귀로 보존합니다.

별도 현장 인수에서는 실제 노트북에서 평상시·짧은 주문 집중 시 요청률, 응답 p95/p99/최대, 503/429 및 수동 재시도 후 중복/유실 여부를 측정하고 허용 기준을 운영자와 정할 것을 제안합니다. 임의 고객/초당 수치나 운영 성과를 만들지 않습니다. 현재 앱은 오류 문구를 보이고 일반 동작 실패 시 상태를 다시 읽으며, 스캐너는 503에 중지해 요청 폭주를 피합니다. 적립·지급은 현재 상태 확인 후 사용자가 한 번 수동 재시도하고, 신규 카드/복구 링크 회전은 무조건 재전송하지 않는 방식이 안전합니다. 이는 정책 제안이며 이번 작업에서 UX/운영 기준을 변경하지 않습니다.

## 결과

[진단 1 / 41089936300](https://github.com/nuyhsp02/maison-de-gourmet-stamp/actions/runs/41089936300/job/124180868984), source 93e5a3a: 공식 Windows 3.15.2 x64/GIL, SQLite 3.53.4 및 기존과 동일 source ID입니다. runner image도 과거 실패와 같은 windows-2025-vs2026 20261021.278.1이며 다른 VM의 순간 자원 부하는 같다고 볼 수 없습니다. Python 100 passed / 94.90초입니다. [비식별 원본](../evidence/b-admission-diagnostic-1.json).

- 원본 비계측 부하 23.922초, 계측 부하 34.357초. 둘 다 400/4000/400, FK/무결성 정상, 중복/지급 관계 오류 0입니다. 순차 실행의 호스트 변동과 계측 영향을 분리할 수 없습니다.
- 계측: 5200회 획득, timeout/OperationalError 0, 최대 대기자 29. 대기 최대 661.243ms/p99 593.581ms, 보유 평균 6.547ms/최대 221.474ms/p95 17.285ms/p99 25.679ms.
- COMMIT 평균 6.071ms/최대 219.853ms, 보유 합계 대비 약 92.7%. 최장 대기 동안 다른 획득 27회/성공 POST 응답 27회, 후발 진입자 획득 0회, 보유 겹침 654.951ms/COMMIT 겹침 627.596ms입니다. 상위 대기 8건 모두 후발 추월 0회. 이 실행은 정상 큐의 누적 COMMIT 대기로 설명되지만 실패 실행의 기아 여부를 소급 확정하지 않습니다.
- 정상 잠금 밖 close와 겹친 보유 5131건/5200건. 최장 보유 221.474ms의 COMMIT 219.853ms, close 겹침 합계 6.265ms입니다. 겹침 존재를 checkpoint 원인으로 간주하지 않습니다.
- 계측 POST 처리율 150.953/s는 동일 함수의 응답 완료 수/계측 경과이며 현장 Waitress/네트워크 처리량이 아닙니다.

동일 도구로 진단 2회차를 한 번 더 실행합니다. 새로운 운영 변경이나 대기열 프로토타입은 추가하지 않습니다. 원인은 미확정이며 PR #4는 Draft·미병합, 운영 승인 보류입니다. main·PR #3·v1.4.0·실제 DB/설정·배포는 변경하지 않습니다.


### 2회차 및 중단 판단

[진단 2 / 41090654070](https://github.com/nuyhsp02/maison-de-gourmet-stamp/actions/runs/41090654070/job/124183341487), source 8a74ac5: 진단/운영 코드는 1회차와 같고 첫 결과 문서만 추가했습니다. 실제 Windows 3.15.2/SQLite 3.53.4/source ID/runner image가 같습니다. Python 100 passed / 108.57초, 취소/timeout 없음입니다. [비식별 원본](../evidence/b-admission-diagnostic-2.json).

| 측정 | 진단 1 | 진단 2 |
|---|---:|---:|
| 원본 비계측 부하 초 | 23.922 | 28.492 |
| 같은 원본 함수 계측 부하 초 | 34.357 | 34.954 |
| 잠금 대기 평균/최대 ms | 179.908 / 661.243 | 181.391 / 507.385 |
| 잠금 대기 p95/p99 ms | 416.839 / 593.581 | 421.978 / 456.222 |
| 보유 평균/최대 ms | 6.547 / 221.474 | 6.600 / 142.890 |
| 보유 p95/p99 ms | 17.285 / 25.679 | 16.039 / 25.364 |
| COMMIT 평균/최대 ms | 6.071 / 219.853 | 5.571 / 84.801 |
| COMMIT 합계/보유 합계 (반올림) | 92.7% | 84.4% |
| BEGIN 최대 ms | 29.017 | 127.372 |
| close 평균/최대 ms | 2.793 / 48.913 | 2.164 / 103.864 |
| 최대 대기자 | 29 | 29 |
| 최장 대기 중 다른 획득/성공 POST 응답 | 27 / 27 | 28 / 29 |
| 상위 대기 8건의 후발 진입 획득 | 모두 0 | 모두 0 |
| 계측 POST 완료/s (현장 성능 아님) | 150.953 | 147.943 |
| 정상 close와 겹친 보유 수 | 5131 / 5200 | 5154 / 5200 |
| timeout/OperationalError | 0 / 0 | 0 / 0 |

2회차 최장 대기 507.385ms 중 보유 겹침 496.674ms/COMMIT 겹침 445.978ms입니다. close 겹침 합계는 103.374ms입니다. 최장 보유 142.890ms의 COMMIT은 14.943ms로 모든 긴 보유가 COMMIT인 것은 아닙니다. 전체 BEGIN 최대 127.372ms도 관찰했습니다. 잠금 밖 close/OS·GIL 스케줄링이 BEGIN/보유 시간을 늘릴 가능성은 있지만 내부 checkpoint나 특정 syscall을 직접 관측하지 않았습니다.

두 진단 모두 계측/비계측 각각 원본 함수의 모든 assertion 및 사후 400고객/4000스탬프/400지급, FK·무결성, 중복 0, 지급-완성 일치 검사를 통과했습니다. 단위 계측 산술 2개를 추가해 기존 98개에 더한 전체 Python 100개가 통과했습니다. 별도 JavaScript 41개도 통과했습니다. 원본 부하 강도/성공 조건/15초/운영 앱은 바꾸지 않았습니다.

**추가 진단은 2회로 종료합니다 (허용 상한 3회 중 1회 미사용).** 실패가 재현되지 않은 상태에서 임의 부하/지연 주입, FIFO 실험, 무제한 재실행으로 범위를 늘리지 않습니다. 각 push와 별도로 자동 생성되는 일반 PR 필수 CI는 계측 없이 기존 전체 검사 명령을 실행했습니다. 1회차 [PR CI 41089945852](https://github.com/nuyhsp02/maison-de-gourmet-stamp/actions/runs/41089945852/job/124180901920)는 Windows 3.15.2 Python 100 passed / 143.14초이며 실제 엔진/image도 같습니다. 이는 첫 계측 결과보다 전체 suite 시간이 길지만 원본 부하의 개별 시간이 출력되지 않아 그 차이를 모두 계측 효과로 해석하지 않습니다. 2회차 [일반 PR CI 41090659494](https://github.com/nuyhsp02/maison-de-gourmet-stamp/actions/runs/41090659494/job/124183358940)도 Windows 3.15.2 Python 100 passed / 156.59초입니다. 두 push/PR의 Ubuntu·Windows 3.12/3.13/3.15.2, 프런트 41개, PowerShell, 공개 검사 및 Required checks가 모두 성공했습니다. 이번 두 진단 workflow에 시간 제한 취소는 없습니다.

### 최종 결론: 원인 미확정, 운영 수정 보류

- **확정:** 기존 실패는 admission timeout입니다. 이번 성공 실행의 긴 대기는 다른 요청들이 진행하며 쌓인 직렬 쓰기 대기이고 COMMIT wall time의 기여가 큽니다. 원본 비계측도 정상 완료했습니다. 이번 관측에서 상위 대기 8건씩에는 후발 추월이 없었습니다.
- **가장 유력한 후보:** Windows runner의 순간 SQLite 마무리/동기화 및 스케줄링 지연이 직렬 쓰기의 누적 대기를 늘렸을 가능성입니다. 이는 이번 성공 구간의 직접 측정과 과거 A의 COMMIT/close 비용에 근거한 **작업 가설**이며, 실패 B 실행의 직접 원인으로 확정하지 않습니다. 15초 실패 당시 세부 시계열이 없어 A(누적 느린 쓰기)와 B(개별 대기자의 장기 배제)를 최종 구분하지 못했습니다.
- **남은 가설:** 실패 시에만 발생하는 Lock 불공정성, 느린 BEGIN/COMMIT, close/checkpoint 경합, VM I/O·GIL/OS 스케줄링. 공식 Lock 계약은 FIFO 보장이 없지만 이번 두 성공 실행은 새 FIFO 구현의 필요성을 입증하지 않습니다. WAL-reset 수정 유무와 이번 대기 실패는 별개입니다.
- **최소 선택:** B의 BEGIN~COMMIT/rollback 경계 유지, 운영 코드 변경 없음. 세션/이벤트 재검증·지급 확인을 밖으로 빼거나 COMMIT 전 unlock하지 않습니다. 큐/재시도/timeout 변경은 추가 복잡도 대비 근거가 부족해 보류합니다. 작은 카페의 실제 요청량/지연 허용 기준을 별도 현장 인수에서 정하고, 503 시 상태 확인 및 수동 재시도 절차를 확인하는 것을 다음 선택지로 제안합니다.
- **승인:** 현재 B 후보를 보존하는 것이 합리적이지만 실패 해결/운영 안정성을 보증할 수 없습니다. **PR #4 Draft·미병합·운영 승인 보류 유지.** 과거 실패와 부분 DB 미감사 사실도 그대로 유지합니다. 재현 실패를 해결로 바꾸지 않습니다.

## 직접 재확인

진단 플러그인은 운영 프로세스가 import하지 않습니다. `python tests/b_admission_probe.py --output <임시경로>/b-admission-results.json`이 기존 전체 suite를 실행하고 실패 시 기존 exit code를 유지합니다. 진단 없는 명령은 `python -m pytest -q app/tests tests`입니다. 이 명령 안내는 이번 실행 상한을 넘어 추가 Windows 반복을 이미 수행했다는 뜻이 아닙니다.

새 코드 검토 지점은 `Probe.acquire/release/summary`(native lock 의미와 지연/추월 수 계산), `observe_connection`(SQL/값을 출력하지 않는 구간 관찰), `Plugin.pytest_runtest_call`(원본 유지 및 종료 후 감사)입니다. AI가 구현한 진단 코드이며 사용자는 원본 함수가 유지됐는지와 관측/가설의 차이를 직접 검토해야 합니다. 두 성공 기록을 실패 해결 경험이나 실제 카페 운영 성과로 적지 않습니다.

## 2026-12-01 후속 결정: Linux 운영 기준 조건부 병합

사용자는 현재 상업 운영 대상이 **AWS Linux**이며 Windows 10은 초기 TEST 환경이라고 확정했습니다. Windows 현장 인수는 완료되지 않았습니다. 기존 `PR4-MERGE-JUDGMENT-20261201` 검토에 따라 PR #4는 **B. 조건부 병합 가능**으로 판단합니다. 위의 실패 기록과 당시 보류 결론은 이력으로 보존하며, 이번 판단은 Windows 실패 해결이나 Windows 현장 운영 승인을 뜻하지 않습니다. 실제 병합은 최종 필수 CI 확인과 별도 사용자 승인을 거칩니다.

### 남아 있는 위험과 검토 범위

- 과거 Windows 동시 부하 시험에서는 15초 admission timeout에 따른 `503 storage_unavailable`이 발생했습니다. 원인은 확정되지 않았고 해당 실패 실행의 마지막 건수·무결성 검사는 완료되지 않았습니다. SQLite 오류 로그가 없었다는 사실을 그 실행의 무결성 검증 완료로 해석하지 않습니다. [기존 실패 기록](DEV-008-python315-runtime.md)
- 잠금 로직은 Linux와 Windows에 공통입니다. Linux에서도 과부하나 디스크 지연에 따른 일시적 503 가능성이 남습니다. 이번 코드 검토에서는 트랜잭션·롤백·중복 적립 방지·보상 및 감사 기록의 원자성을 깨뜨리는 공통 결함을 발견하지 못했습니다. 이는 모든 장애 가능성이나 과거 실패 원인을 해소했다는 보증이 아닙니다.
- 기존 Linux PROD 운영·자동 백업·격리 복원 증거를 Linux 기준 조건부 병합 판단에 사용합니다. 복원 증거는 승인된 매장 테스트 데이터와 해당 백업 시점에 한정되며 장기 무장애나 모든 고객 데이터의 복구를 입증하지 않습니다. [후속 운영 소스 인수 기록의 고정 버전](https://github.com/nuyhsp02/maison-de-gourmet-stamp/blob/b4859aaa556859a000997563eb02f7483583adfd/docs/devlog/DEV-024-production-source-handoff.md)

### 유지할 조건과 운영 원칙

- 기존 **15초 제한, BEGIN부터 COMMIT/rollback까지의 트랜잭션 경계, SQLite 내구성, 원본 400명·동시 30 부하 테스트와 성공 조건**을 그대로 유지합니다. SQLite WAL-reset 수정 엔진 요구도 별개로 유지합니다.
- 503 또는 응답 유실 시 처리 상태를 재확인하고 필요한 경우 안전하게 수동 재시도합니다. admission timeout 자체는 업무 쓰기 시작 전 거절되지만, 모든 503·통신 실패가 미반영을 뜻하는 것은 아닙니다. 자동 POST 재전송이나 제한·내구성 완화로 대체하지 않습니다.
- Windows 현장 인수 미완료를 현재 Linux 기준 소스 병합의 무조건적인 차단 사유로 삼지 않습니다. Windows를 실제 운영 대상으로 다시 채택할 때는 해당 환경의 인수를 별도로 판단합니다. 실제 Linux에서 반복적인 admission timeout이나 무결성 이상이 확인되면 그 증거에 따라 재검토합니다.

이번 결정은 **기존 검토와 기존 실행 증거**에 근거합니다. 새로운 성능 시험이나 복원 시험을 실행한 기록이 아닙니다. 문서 push 이후 자동으로 수행되는 최종 CI 결과는 PR #4에 별도로 기록하며, 그 성공도 과거 간헐 실패 해결의 근거로 사용하지 않습니다. 실행 코드·테스트 조건·운영 설정은 이번 결정 기록에서 변경하지 않습니다.


## 2026-12-01 Linux GitHub Runner 한정 실검증 — B안 미적용

사용자는 기존 PR #4 브랜치에서 Linux Runner 재현 후보만 선별 commit·일반 push하여 확인하도록 승인했다. 실제 CI에는 `linux-operating` / `Linux production runtime` 하나만 추가하며 `fix/transaction-write-scope`의 push에서만 실행한다. PR 이벤트에서는 중복 빌드를 막는다. 기존 6개 Python 환경·Windows 수정 SQLite 검사·Frontend·PowerShell·공개 소스 감사와 `Required checks`의 이름·집계 대상은 그대로다. B안 필수/호환성 정책 전환·보호 규칙 변경·PR 병합은 포함하지 않는다.

근거는 공개 고정 입력의 후속 로컬 빌드 1회 성공이다. 2026-12-01 09:33 KST 이전 실패 4개 패키지 공급과 공식 크기·SHA-256·목록 서명을 확인했고, 09:35:47–09:38:48 KST 무캐시 빌드가 성공했다. Python·`_sqlite3`·SQLite 바이너리 3개와 SQLite source ID·39옵션·의존성이 저장된 PROD 지문과 일치했으며, PR4 Python 120/120·JavaScript 41/41·원본 400명/동시30 부하 21.972초를 1회 통과했다. 이 수치는 GitHub Runner 실행 결과가 아니다. 앞선 Ubuntu 공급 HTTP503 실패와 Windows admission503 기록을 소급하여 성공으로 바꾸지 않는다.

[고정 실행 절차](../../tools/ci_linux/README.md)는 Ubuntu·BuildKit digest, snapshot, 패키지 버전과 공개 입력 해시를 저장소에 포함한다. APT 두 호출은 검증된 recipe의 재시도0을 사용하고, `prepare → build → verify → test` 순서로 진행한다. source lock·빌드·지문 검사가 실패하면 회귀를 실행하지 않는다. 원본400명/동시30 및 admission15초, 전체회귀600초를 유지한다. Linux job의30분은 공개 입력 준비와 빌드를 포함한 유한 상한이며 기존 Python job10분 제한은 그대로다.

PR4런타임10개+시험5개와 PROD비교13개는 분리한다. 운영 DB·비밀값·서버 파일은 입력으로 사용하지 않고 공개 패키지만 사용한다. 로그·JSON만 artifact로 보존하고 DB·source tar·wheel은 제외한다. PR5의13개 의존성은 이 PR4 전용 source lock과 다르므로 후속 동기화 때 별도 연결·검증이 필요하며 임의 덮어쓰지 않는다.

실제 결과는 새 커밋의 push·PR Actions와 Linux 지문/회귀 artifact를 각각 확인해야 한다. 후보 실패 시 원본 로그를 보존하고 성공할 때까지 재실행하지 않는다. 기존 Windows 간헐 실패가 나타나면 과거의15초 admission503과 비교하고, 공통 무결성·트랜잭션·인증 결함은 별도로 병합을 보류한다. 바이너리 지문 일치도 Runner와 PROD의 CPU·디스크·스케줄링 성능 동일성이나 Windows 간헐503 해결을 뜻하지 않는다.

Push 전 actionlint 1.7.12에서 후보의 job env에 둔 runner.temp 참조가 허용되지 않는다는 오류를 확인했다. run 단계에서 RUNNER_TEMP로 경로를 만들고 GITHUB_ENV에 전달하도록 후보만 수정했으며, 경로 미설정 시 artifact 업로드를 막았다. 최초 lint 실패를 보존하고 수정된 workflow를 다시 검사한다. 이는 앱 부하 실패나 실제 Runner 실행 결과가 아니다.
