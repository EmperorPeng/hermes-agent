# Adele 중지 제어 경로와 구현 차이

기준: Adele 설계 v0.2 `07_Security_Design.md` §7, `24_Control_and_Device_Continuity.md` §1–2, `28_Execution_Protocol.md` §7–10 및 RTM `ADE-056-01`, `ADE-056-02`, `ADE-106-08`. 아래는 Hermes 포크 `adele/core`의 소스 조사이며, 제품 수락이나 실제 기기 통합 결과가 아니다.

## 요구되는 제어 의미

- 개별 업무 취소는 해당 업무와 후손의 신규 실행을 막고 중단을 요청한다. 요청 접수, 중단 확인과 확인 불가, 이미 완료됐거나 결과를 모르는 외부 효과를 구분한다. 취소한 업무는 일반 재개로 부활하지 않는다.
- 전역 긴급 중지는 인증된 허용 주체의 요청을 영속 통제부가 처리해 전역 latch와 세대를 갱신하고 신규 admission을 막으며 활성 실행기에 취소를 전달한다. 중복 요청은 세대를 중복 증가시키지 않는다. 오래된 관측 세대만으로 유효한 긴급 중지를 거부하지 않는다.
- 전역 rearm은 현재 authority/stop 세대와 신뢰된 복구 검토가 일치해야 한다. 재가동은 신규 업무 수락만 복구하며 취소된 업무, 과거 승인과 실행 lease를 되살리지 않는다. 요청 주체를 실행기나 모델의 자체 주장으로 판단하지 않는다.
- 실행기는 시작·재연결·복원 후 현재 권위 상태와 유효한 소유권을 확인해야 한다. 이미 외부에 도달한 효과는 되돌려졌다고 가정하지 않는다.

## 현재 코드의 경로와 한계

| 대상 | 현재 진입점·소유권 | 현재 동작과 부족한 점 |
|---|---|---|
| 기존 일시정지 | `agent/estop.py`의 `engage`, `is_engaged`, `disengage`; `hermes_cli/subcommands/pause.py`; `gateway/run_busy.py::_handle_pause_command` | 프로필 또는 공통 루트의 ESTOP 파일로 새 작업을 보류한다. `disengage`는 보이는 표식을 제거한다. 영속 전역 세대, 중복 요청 기록, 복구 검토와 rearm 권한 경계가 없고 진행 중 작업을 취소하지 않는다. |
| 신규 대화·예약 | `gateway/run_inbound.py::_hm_estop_gate`, `cron/scheduler_tick.py`, `cron/scheduler.py::_process_due_job`, `gateway/cron_fire.py`, `tools/cronjob_tools.py`, `gateway/kanban_watchers_common.py`, `gateway/run_goals.py` | 각각 기존 표식을 확인한다. 확인과 실행 사이의 원자적 admission/fencing은 없다. 내부·제어 트래픽에는 별도 예외가 있어 전역 통제 설계 시 호출별 범위 확인이 필요하다. |
| 채팅 중지 | `gateway/run_busy.py::_busy_stop_command`, `gateway/stop_processes.py` | 해당 채팅의 세션을 중단 요청하고 스냅샷에 포함된 프로세스의 확인·미확인을 구분한다. 다른 채팅·프로필 또는 별도 실행기를 중지하는 전역 명령이 아니다. |
| cron 작업 | `cron/cancellation.py::cancel_run`, `CancelRequest`; `cron/scheduler.py::_FireOwnership`, `_run_agent_with_watchdog`; `cron/scheduler_script.py` | 실행 ID별 취소 표식을 소유 실행기가 확인한다. 스크립트와 에이전트는 각각 기존 중단 경로를 사용한다. 취소 요청과 완료 확인은 다르며 전역 stop 세대와 연결되지 않았다. |
| 하위 에이전트 | `agent/interrupt_control.py::interrupt`, `agent/subagents/child_run.py::_attach_child` | 부모가 보유한 자식에게 중단을 전달하고 중단 후 늦게 연결된 자식에도 신호를 전달한다. 독립 백그라운드 실행과 원격 실행기 전체의 중단 확인을 증명하지 않는다. |
| 로컬 제어 통로 | `gateway/control_socket.py`, `gateway/control_dispatch.py`, `gateway/adele_stop_control.py`, `hermes_cli/adele_control.py` | POSIX 피어 확인에 운영자 서명과 명령별 권한을 추가했다. Windows에서 지정된 WSL Gateway로 상태·중지·복구 검토·재가동 요청을 전달하는 CLI를 구현했다. 앱 화면과 실제 Windows 실행기의 취소 확인이 남아 있다. |
| 브라우저·Windows·외부 서비스 | 각 실행기와 외부 서비스 | 공통 stop 세대와 실행기별 확인 경로가 아직 연결되지 않았다. 전달되지 않은 요청, 응답 지연, 이미 확정된 효과는 미확인 또는 외부 완료로 남겨야 한다. |

## 다음 구현과 검증 순서

1. 신뢰 통제부의 저장소와 인증된 호출 경계를 정한다. latch·authority epoch·generation·revision, 주체별 request ID 및 의미 충돌, 재가동 검토 record를 원자적으로 보관한다. 파일 삭제나 모델이 제시한 ID만으로 rearm을 허용하지 않는다.
2. 기존 `/pause off`와 `hermes resume`을 포함한 모든 전역 해제 경로가 같은 권위 검증을 통과하도록 연결한다. 독립 프로필·공통 루트·로컬 및 메시징 주체의 실제 권한을 검증한다.
3. 각 실행기의 admission과 실제 부작용 경계에 현재 세대와 소유권 검사를 연결하고 활성 실행의 취소를 전달한다. 채팅 중단, cron 실행 ID, 하위 실행, 로컬 프로세스 및 외부 실행기 각각의 확인 상태를 유지한다.
4. 실제 저장소의 동시 stop/rearm, 중복 요청·내용 충돌, 프로세스 재시작·구버전 복원, 오래된 실행 결과와 늦은 외부 응답을 시험한다. 취소 확인 실패와 외부 결과 불명을 성공으로 표시하지 않는다.

## 아직 충족하지 못한 조건

`persistence/authority/adele_stop.py`에 전역 상태와 주체별 요청의 중복 방지 기록을 함께 저장하는 트랜잭션을 추가했다. Gateway 진입점과 cron 실행의 취소 확인 경로가 같은 상태를 읽으며, 기존 재개 명령은 전역 중지 상태가 활성 또는 미확인이면 재개를 거절한다. 공통 Hermes 루트의 소유권을 가진 Gateway는 시작 시 권위 ID를 새로 발급한다. 기존 중지 여부는 유지하며 이전 권위의 검토 기록과 실행 버전은 효력을 잃는다.

Hermes가 세션 상태를 백업에서 복원할 때, 구성된 전역 중지 저장소에 새 권위와 활성 중지를 먼저 기록한다. 복원 게시가 끝날 때까지 복구 검토와 재가동을 거절한다. 복원 중 프로세스가 종료되어 미완료 기록이 남으면 자동으로 재가동하지 않는다. 일반 백업·프로필 복사에는 전역 제어 저장소를 포함하지 않으며 가져오기에서 이 경로의 덮어쓰기도 거절한다. 운영체제나 VM이 저장소를 통째로 되돌리는 경우의 감지와 복원 중단 기록의 별도 복구 경로는 남아 있다.

복구 검토 기록은 저장 당시 권위 ID·중지 세대·상태 revision과 Gateway 관측 내용에 묶인다. 서명된 복구 검토와 재가동은 현재 중지 세대에 대해 설정에 명시된 Gateway마다 관측이 정확히 하나씩 있고, 관측이 최신이며 추적 업무가 0인 경우에만 허용된다. 재가동 트랜잭션은 복구 검토 서명 키가 여전히 허용되는지와 관측 내용이 그대로인지를 확인한 후 다음 세대에서 latch를 해제한다. 외부 실행기의 종료·외부 효과 대조는 복구 담당자가 별도로 확인해 서명된 근거 참조로 남긴다. Gateway 종료나 재시작 후 기존 관측과 새 인스턴스의 관계를 확인할 수 없는 경우에는 재가동을 보류한다.

cron은 분리 작업자에게 실행 세대를 넘기고, 늦게 읽은 실행 결과와 대기열 결과가 현재 권위에서 발송 가능한지 확인한다. Linux에서 분리된 작업자는 프로필 플러그인 초기화 전에 호스트 잠금을 획득한 뒤 세대를 확인한다. 잠금은 실행 기록이 마감된 뒤에도 프로세스가 종료될 때까지 유지된다. 복구 검토와 재가동은 Gateway 관측에 더해 이 잠금을 직접 확인한다. 잠금 경로는 Hermes의 백업 및 프로필 복제 대상에서 제외한다. 이전 세대의 복구 저널은 외부 결과 대조의 근거로 보존한다. 권위 프로세스의 계정과 OS 격리, 다른 외부 실행기와 하위 프로세스의 종료 확인, 외부 효과 대조가 남아 있다.

Kanban은 보드에서 카드 선점 기록과 실행 세대를 함께 저장한다. Gateway는 새 요청을 수락할 때 보드의 세대를 읽고 대기열 기록까지 같은 세대를 요구한다. 작업자는 최초 실행과 후속 턴에서 세대를 확인한다. 접수된 실행의 영수증은 원래 실행을 조회한다. 카드가 접수되기 전에 중지되면 원래 대기 상태로 되돌린다. 이미 접수된 카드는 외부 반영 여부를 운영자가 확인할 때까지 보류한다. 작업자 클라이언트는 세대가 바뀌면 영수증 대기를 중단하며, POSIX 복구 검토는 이 클라이언트의 호스트 잠금도 직접 확인한다. 디스패처는 종료 기록을 남기지 못한 로컬 작업자의 접수 카드도 자동 복구 전에 같은 기준으로 보류한다.

Gateway는 실행 중인 공유 세션, 기존 채팅 턴, 관리 작업자, 사이드 에이전트, API 에이전트 및 백그라운드 하위 에이전트에 중단을 요청한다. Gateway 내부 cron 취소 이벤트도 설정한다. API 요청은 접수와 직접 실행에서 중지 세대를 확인한다. 백그라운드 하위 에이전트는 예약 전과 실행 시작 직전에 세대를 확인한다.

상태 조회는 Gateway 인스턴스별 `gateway_observations`를 제공한다. `signal_attempted`는 중단 요청을 보낸 적이 있음을 나타낸다. API는 요청 처리와 실제 작업자 수를 각각 기록한다. 하위 에이전트는 논리 상태가 먼저 마감돼도 실행기 Future가 종료될 때까지 집계한다. cron은 이 프로세스에 등록된 작업, 진행 중인 발화 접수, 논리 마감 후 남은 정리 작업을 집계한다. `detached_cron_workers`와 `kanban_clients`는 공통 Hermes 루트에 각 잠금의 보유자가 있으면 1, 없으면 0이다. 이렇게 추적되기 전에 시작된 분리 프로세스와 브라우저·Windows·외부 서비스의 종료는 복구 담당자의 근거 확인 범위다.

공유 세션의 대기 업무에는 접수 당시 권위 ID와 전역 중지 세대를 서버 필드로 기록한다. 이 값은 입력의 재전송 식별과 독립적이며, 재가동 후 오래된 대기 업무는 실행하는 대신 기존 취소 경로로 마감한다. 그 사이 들어온 현재 세대 업무는 오래된 업무 때문에 대기 한도를 소진하지 않는다. 대기 업무를 진행 중인 턴에 전달하거나 자동화 세션을 옮길 때도 세대를 확인한다. 이 변경의 범위는 영속 세션 대기열과 해당 실행 직전 검사다. 별도 실행기와 외부 효과의 취소·대조 경로는 추가 구현이 필요하다.

## 운영자 명령 계약

WSL의 비루트 Gateway에서 `hermes pause --fleet-status`로 상태를 읽는다. `hermes pause --signed-request <파일>`, `hermes resume --signed-review <파일>`, `hermes resume --signed-request <파일>`은 서명된 JSON 객체를 로컬 제어 소켓에 전달한다. 복구 검토의 접수 결과는 재가동 요청에서 쓸 `review_id`를 돌려준다. 중지 응답의 `accepted`는 저장소가 요청을 접수했다는 뜻이다. 각 실행기의 종료 및 이미 외부에 전달된 효과는 별도 증거로 확인한다.

- 시스템 관리자가 `/etc/adele/fleet-operators.json`의 `fleets`에 정규화된 Hermes 루트 경로를 키로 등록한다. 각 항목은 고유한 `fleet_id`와 `keys`를 포함한다. 복구를 허용할 때는 중복 없는 정규화된 Gateway 실행 홈 경로를 `recovery_gateways`에 나열한다. 각 키 항목은 `public_key`와 허용하는 명령의 불리언 플래그인 `adele-emergency-stop`, `adele-recovery-review`, `adele-rearm` 중 해당 권한을 포함한다. 공개 키는 32바이트 Ed25519 키의 패딩 있는 표준 Base64다. 정책 디렉터리와 파일은 root가 소유하며 그룹과 다른 사용자의 쓰기 권한을 허용하지 않는다.
- 중지 객체는 `fleet_id`, `key_id`, `request_id`, `reason`, `signature`를 포함한다. 이유가 없으면 빈 문자열을 사용한다. 재가동 객체는 `reason` 대신 `authority_epoch`, 정수 `generation`, `review_id`를 포함한다. 서명은 64바이트를 표준 Base64로 표현한다.
- 서명 바이트는 `signature`를 제외한 객체를 `params`로 넣은 `{"protocol":"adele-stop-v1","verb":"<명령>","params":{...}}`의 ASCII JSON이다. 모든 객체 키를 정렬하고 비ASCII 문자를 이스케이프하며 구분자 주변 공백을 생략한다. Gateway에는 공개 키만 배치한다.
- 복구 검토는 재가동 객체에서 `review_id`를 빼고 `observations_digest`와 `evidence_ref`를 넣는다. `observations_digest`는 운영자가 확인한 상태 조회 값이다. `evidence_ref`는 원인 해소, 외부 실행기 및 효과 확인을 마친 복구 담당자가 사용하는 근거 식별자다. 서버는 로컬 Gateway 관측을 대조하며 외부 근거의 내용은 직접 판독하지 않는다.

### Windows에서 WSL 제어 호출

Windows의 `hermes adele-control`은 설치된 WSL 배포판, 비루트 계정, Hermes가 설치된 Linux Python, Gateway 홈 및 플릿 ID를 명시적으로 지정한다. `wsl.exe`는 셸을 호출하지 않고 WSL에서 `hermes_cli.adele_control` 모듈을 실행한다. WSL 내부에서 직접 호출할 때는 `--wsl-*` 옵션을 생략한다. 아래 경로와 이름은 설치에 맞게 바꾼다.

```powershell
hermes adele-control status --fleet-id adele-local --gateway-home /home/operator/.hermes --wsl-distro Ubuntu --wsl-user operator --wsl-python /home/operator/hermes-venv/bin/python
```

- `status`는 입력 없이 호출한다. `stop`, `review`, `rearm`, `reconcile-codex`, `observe-tool-exit`, `reconcile-tool`에는 UTF-8로 인코딩된 서명 JSON 객체 한 개를 표준 입력으로 전달하고 입력을 닫는다. 서명 키는 호출자 측에 보관한다. 표준 입력 한도는 16 KiB다.
- 응답은 표준 출력의 JSON 한 줄이다. `protocol`은 `adele-control-v1`이고 `action`, `fleet_id`, `request_id`, `outcome`을 반환한다. 확인된 Gateway 응답은 `result`에 들어간다. 응답의 `fleet_id`와 서명 요청의 `request_id`가 일치해야 접수로 처리한다.
- 앱은 화면을 새로 조회할 때마다 `status --request-id <조회 ID>`에 새 ID를 넣고 최신 조회의 응답을 표시한다. ID는 영문자·숫자·점·밑줄·하이픈으로 구성한 1~128자다. Gateway가 돌려준 ID를 WSL과 Windows에서 각각 대조한다. ID가 빠지거나 다르면 결과는 `unconfirmed`다. 옵션을 생략한 기존 호출은 응답의 `request_id`가 `null`이다.
- 종료 코드 0은 `available`, `accepted` 또는 로컬 조회안의 `prepared`, 1은 `rejected` 또는 `unconfirmed`, 2는 입력 오류다. `unconfirmed`는 요청 결과를 확인하지 못한 상태다. 상태를 다시 조회하거나, 재전송을 결정했다면 동일한 서명 요청과 요청 ID를 유지한다.
- 상태 응답의 `codex_usage`는 예약이 활성인지 또는 종료 미확인 보류가 있는지 보여 준다. `reconcile-codex`는 `adele-codex-usage-reconcile` 권한이 있는 운영자가 공급자 결과를 확인한 후 사용한다. 서명 대상은 동일한 `adele-stop-v1` 규칙으로 `verb`에 `adele-codex-usage-reconcile`을 넣는다. 요청 필드는 `fleet_id`, `key_id`, `request_id`, `hold_id`, `evidence_ref`, `signature`이다. 일치하는 보류만 해제할 수 있으며 전역 중지 상태는 계속 적용된다. 재가동 검토의 `codex_model_operations` 관측은 활성 Codex App Server 예약을 확인한다.

### Kanban 카드 상태 조회

#### 단일 실행 중지 준비와 관측

`hermes adele-control task-stop-prepare --fleet-id FLEET --gateway-home /home/operator/.hermes --board default --task-id t_12345678 --run-id 42 --key-id workstation --request-id read-stop-42`는 Windows에서 서명할 읽기 전용 조회안을 만든다. 실행 ID는 카드의 실행 기록에서 선택한다. 같은 값과 조회 ID로 준비하면 같은 서명 대상이 만들어진다. `prepared`는 로컬 준비 결과이며 Gateway의 중지 접수 영수증이 아니다.

운영자는 `result.sign`을 기존 Ed25519 규칙으로 서명하고, `result.sign.params`에 Base64 서명을 추가한 JSON을 `hermes adele-control task-stop-check`에 표준 입력으로 준다. Gateway·WSL 대상 옵션은 기존 제어 요청과 같다. 서명은 `adele-kanban-run-stop-inspect` 조회에만 유효하다. 시스템 관리자는 해당 키에 다음 두 필드를 명시해야 한다.

```json
{"adele-kanban-run-stop-inspect":true,"kanban_stop_targets":{"default":["t_12345678"]}}
```

Gateway는 키의 공개키 서명과 플릿·조회 ID·보드·카드·실행 ID를 대조한 후 지정한 보드에서 한 번 읽는다. `selected_current`는 카드가 해당 실행을 현재 배정한 상태, `no_longer_current`는 해당 배정이 바뀌었으나 그 실행의 종료 기록이 없는 상태, `recorded_ended`는 해당 실행 원장에 종료 시각이 있는 상태, `not_found`는 보드에서 카드·실행 쌍을 찾을 수 없는 상태다. 동일 서명 조회를 다시 보내도 실행 상태를 바꾸지 않는다. 이 관측만으로 운영자의 중지 요청 전달, 프로세스 종료 또는 외부 효과의 종료를 확정할 수 없다. 플릿 중지 키와 카드 완료 승인 키의 기존 권한은 이 조회 권한을 부여하지 않는다.

#### 실행 중인 카드 한 건 취소

Windows 앱의 **설정 → Gateway → 진단 → 아델 작업 카드 상태**에서 카드를 조회하고 **실행 기록**을 펼친다. 취소할 실행 번호를 확인한 뒤 운영자 키 ID를 입력하고 **서명안 저장**을 누른다. 파일에는 같은 대상을 지정하는 `cancel`과 `inspect` 두 서명안이 들어 있다. 운영자는 각각의 전체 봉투를 기존 Ed25519 규칙으로 서명해 해당 `params`에 `signature`를 추가한 파일 두 개를 만든다. 앱에 표시된 취소 요청 ID를 보관한다.

현재 실행에서 **서명한 취소 파일 선택**을 누르면 앱이 로컬 파일과 플릿·보드·카드·실행·키·요청 ID를 대조한다. Windows 확인 창에서 대상을 확인하고 제출한다. **서명한 조회 파일로 재조회**에서는 같은 요청 ID로 `inspect`에 서명한 파일을 선택한다.

시도가 둘 이상이면 **과거 실행 조회**에서 같은 카드의 실행을 페이지당 최대 8건씩 읽는다. 최근 실행은 상단에 표시된다. 목록에서 실행 번호를 선택하면 시작·마지막 활동·종료 기록과 해당 실행의 취소 영수증을 확인할 수 있다. 원래 키 ID와 취소 요청 ID를 입력해 조회 서명안을 다시 만들거나 서명한 조회 파일을 선택한다. 과거 실행의 화면에서는 조회 서명안만 생성한다. CLI에서는 `hermes adele-control task-runs --board <보드> --task-id <카드>`에 플릿·Gateway 옵션을 붙여 첫 페이지를 요청하고, 다음 페이지는 반환된 `history.next_cursor`를 `--cursor`에 넣는다. 커서는 조회한 플릿·보드·카드·테넌트에 묶여 있다.

운영자는 `task-cancel-prepare`에 플릿, Gateway 홈, 보드, 카드 ID, 실행 ID와 키 ID를 지정한다. 조회안과 같은 형식의 `result.sign`을 받으며 취소 서명의 verb는 `adele-kanban-run-cancel`이다. 요청 ID를 생략하면 `보드.UUID`가 생성된다. 직접 지정할 때도 보드 이름 뒤에 점과 고유 ID를 붙인다. 서명한 params를 `hermes adele-control task-cancel`의 표준 입력에 주고 해당 플릿·Gateway·WSL 옵션을 지정한다. 시스템 관리자가 키에 허용할 실행을 명시한 예시는 다음과 같다.

```json
{"adele-kanban-run-cancel":true,"kanban_cancel_targets":{"default":{"t_12345678":["42"]}}}
```

`accepted`와 `cancellation.accepted_at`은 요청이 접수된 시점이다. Gateway는 현재 카드와 실행이 같은 유효한 claim을 보유하고 취소를 지원하는 관리 워커가 배정된 상태에서만 새 요청을 기록한다. 같은 서명을 재전송하면 기존 영수증을 돌려준다. 한 실행에 두 번째 취소를 제출하거나 요청 ID를 다른 대상에 재사용하면 거부한다.

배정된 워커는 서명과 현재 실행을 재확인하고 자기 모델 턴에 중단을 요청한다. 해당 턴이 반환한 뒤에도 같은 배정이 유효하면 카드가 `blocked/needs_input`, 실행이 `cancelled`가 된다. 조회 권한이 있는 동일 키로 원래 요청 ID와 대상을 사용해 `task-stop-prepare` → `task-stop-check`를 하면 `observation.cancellation.worker_turn_returned_at`을 확인할 수 있다. 값이 없으면 접수 후 턴 반환이 확인되지 않은 상태다. 반환 시각은 관리 워커의 해당 턴에 한정되며 외부 서비스의 효과 또는 운영체제 프로세스 종료를 보증하지 않는다.

#### 카드 상태와 의존 관계

Windows 기본 창의 채팅 입력창에서 **+ → 아델 작업 상태**를 연다. PC에 설정한 아델 플릿의 보드와 카드 ID를 입력하고 **카드 조회**를 누르면 요약을 확인할 수 있다. 실행 기록과 같은 테넌트의 의존 관계는 필요할 때 펼친다. 패널을 닫으면 작성 중인 대화 입력창으로 돌아간다. 카드 취소와 승인 영수증 대조는 아래 진단 화면에서 이용한다.

같은 대화에서 패널을 다시 열면 **이 대화에서 최근 조회한 카드**에 직접 조회에 성공한 보드·카드 ID가 최대 5개 표시된다. 항목을 선택하면 기존 Windows 플릿과 WSL 대상을 대조한 후 상태를 다시 읽는다. 최근 항목은 창 메모리에만 보관하며 대화의 연결·프로필·세션과 플릿 대상별로 구분한다. 새 대화처럼 소유 범위를 확인할 수 없으면 보드와 카드 ID를 직접 입력한다.

로컬 채팅의 **아델 작업 상태**에서 내 업무 카드를 조회하고 **공유된 회의 후보 조회**를 누르면 `hermes kanban find-meeting-times --tenant TENANT --share-with-task TASK_ID`에서 확인 후 공유한 가장 최근 기록을 읽는다. 이를 사용하려면 해당 플릿의 `fleet-operators.json` 항목에 `"meeting_candidates":{"gateway_home":"/home/operator/.hermes","profile":"default","board":"default","tenant":"organization"}`처럼 사용할 Gateway 홈·프로필·보드·테넌트를 지정한다. 설정값은 실제 대상과 일치해야 한다.

화면은 가용성을 확인한 시각, 카드에 공유한 시각, 이번 조회 기준 시각을 Windows 시간대로 표시한다. 조회 기준까지 시작한 후보는 개수로, 이후 후보는 시작·종료 시각으로 최대 10개 표시한다. Outlook을 다시 조회하지 않으며 참석자 주소는 Desktop으로 전달하지 않는다. 공유 기록에는 외부 일정 생성·초대 발송 영수증이 없다.

로컬 채팅의 **아델 작업 상태 → 개인 카드 → 이 업무의 승인 기록**에서 해당 카드를 실행하며 남긴 승인과 호출 영수증을 최신순으로 20개씩 조회할 수 있다. 해당 플릿의 `fleet-operators.json`에서 `"card_approval_history":{"gateway_home":"/home/operator/.hermes","profile":"default","board":"default","tenant":"organization"}`의 값을 실제 대상으로 지정해야 한다. Gateway는 현재 소유자·테넌트를 확인한 뒤 해당 프로필과 보드 파일·카드 ID로 연결된 원장 색인만 읽는다. 색인이 도입되기 전 기록과 카드 실행에 연결되지 않은 호출은 이 화면의 조회 범위에서 제외된다.

터미널·플러그인 호출은 승인 상태와 호출 영수증, 운영자가 별도로 확인한 대상 변경 결과를 표시한다. 메모리·스킬 변경은 제안의 적용 상태와 **제안 생성 호출**의 영수증을 구분한다. 승인·제안·영수증 ID는 CLI와 대조할 수 있다. 명령, 인수, 제안 본문, 검토 토큰, 서명, 증빙 원문은 전송하지 않는다.

로컬 채팅의 **승인된 프로젝트 DOCX 구절 검색**에서 고객·프로젝트·검색어를 입력한다. Gateway는 `fleet-operators.json`의 해당 플릿에 명시한 범위만 조회한다. 예를 들어 `"document_passage_search":{"gateway_home":"/home/operator/.hermes","profile":"default","board":"default","tenant":null,"projects":[{"customer":"고객명","project":"프로젝트명"}]}`으로 쌍을 지정한다. `null`은 테넌트가 지정되지 않은 카드와 일치한다.

현재 승인 이력과 첨부 해시가 일치하는 DOCX에서 한 페이지당 승인 카드 최대 5개, 카드당 문단 최대 3개를 표시한다. 결과에는 카드 ID, 검수·승인 이벤트 번호, 파일명, 문단 번호와 짧은 발췌가 포함된다. 산출물·출처·양식은 파일 역할로 구분한다. 한 단어뿐인 짧은 문단은 위치만 표시한다. 새 검색이나 페이지 이동은 사용자가 버튼을 눌렀을 때만 수행하며 검색어나 구절을 대화 이력에 기록하지 않는다.

프로젝트로 분류된 본인의 개인 업무 카드에서는 **이 업무의 프로젝트 결정·요구사항**을 조회할 수 있다. 관리자는 해당 플릿의 `document_passage_search` 범위에 `"personal_project_records":true`를 추가한다. 이미 지정한 Gateway 홈·프로필·보드·테넌트와 고객·프로젝트 쌍이 카드의 현재 분류와 모두 맞아야 한다. 프로젝트 기록에는 이름이 있는 테넌트가 필요하다.

**현재 유효한 항목 조회**는 카드를 직접 참조하거나 직접 참조된 기록의 후속인 결정·요구사항 중 아직 대체되지 않은 항목을 표시한다. **대체 이력 조회**에서는 최신 항목부터 원래 연결과 후속 관계, 이전·다음 기록 키를 확인한다. 페이지당 최대 30개와 짧은 요약만 전달한다. 장문 키는 식별 가능한 해시 접미사를 붙여 단축한다. 근거 본문·작성자·첨부·원본 내용은 응답에 포함하지 않는다.

Windows 로컬 채팅의 **내 업무의 문서 제안 조회**는 개인 업무 브리핑에 있는 보고서·제안서·회의록 제안을 한 번에 16개씩 보여준다. 현재 플릿·프로필·보드·테넌트와 조회 시각, 업무 제목과 ID, 기존 계획 카드 또는 원본 변경 여부를 표시한다. 브리핑의 우선순위나 제안 버전이 바뀌면 첫 페이지를 다시 조회한다.

같은 패널의 **내 업무 기간·병목**에서 최근 7일 또는 30일을 선택하면 완료 카드의 생성~완료 경과 시간과 계획 시 예상 소요 시간의 중앙값을 각각 유효 표본 수와 함께 확인한다. 경과 시간은 대기 시간을 포함한다. 같은 제목으로 두 번 이상 완료된 후보는 최대 20개까지 표시하며 각 그룹의 최근 카드 ID를 확인할 수 있다. 병목 근거는 해당 기간에 기록된 차단 원인별 이벤트 수·서로 다른 카드 수·반복 차단 감지 건수다.

이 읽기 전용 조회는 `fleet-operators.json`의 해당 플릿에 `"work_measurements":{"gateway_home":"/home/operator/.hermes","profile":"default","board":"default","tenant":""}`로 명시한 범위에 적용된다. 사용자 화면으로 전달하는 텍스트는 비밀값이 가려진 반복 제목과 카드 참조로 제한한다. 업무 본문, 메일, 원본 근거 및 이벤트 상세 내용은 조회 응답에서 제외한다.

허용할 범위는 `fleet-operators.json`의 해당 플릿에 `"work_documents":{"gateway_home":"/home/operator/.hermes","profile":"default","board":"default","tenant":""}`로 지정한다. 빈 테넌트는 개인 업무 브리핑의 기본 범위다. 계획 준비도 허용할 운영자 키에는 `"adele-work-document-prepare":true`와 같은 범위의 `"work_documents_write"` 객체를 별도로 지정한다. Gateway에 테넌트가 고정되어 있으면 이 값과도 일치해야 한다.

사용자는 해당 업무를 선택하고 키 ID를 입력해 **문서 계획 서명안 작성**을 누른다. 기존 운영자 서명 방식으로 전체 봉투를 서명한 뒤 `params`에 `signature`를 추가한 파일을 선택한다. 확인 창에서 제출하면 Gateway가 보드 쓰기 잠금을 획득한 후 제출 기한과 선택한 업무 버전을 검사한다. 새 계획에는 초안 개요와 원본 근거가 첨부된다. 같은 제안을 다른 창에서 먼저 준비했다면 기존 계획 ID를 표시하고, 원본이 바뀐 미준비 제안은 브리핑을 다시 조회하도록 안내한다. 실제 문서 제작은 계획 검수와 서명 승인을 거친다.

로컬 채팅에서 서명 승인된 `document-docx` 카드를 조회하면, 현재 프로필과 테넌트에 허용된 프로젝트 저장본을 확인할 수 있다. 운영자가 해당 완료 승인 키의 `fleet-operators.json` 항목에 `"document_publication":{"gateway_home":"/home/operator/.hermes","profile":"default","board":"default","tenant":null}`를 추가해야 한다. 설치의 실제 홈·프로필·보드·테넌트로 지정한다. `null`은 테넌트가 없는 카드와 정확히 일치한다. 제작 검수 단계에서 목적지와 파일 해시를 `project_publication`으로 확정한 승인본이 대상이다.

**서명 승인본 저장**에서 해당 카드의 원래 서명 완료 승인 파일을 선택한다. Windows 확인 창은 Gateway가 확인한 목적지, 검수·승인 이벤트, DOCX 해시를 표시한다. 제출하면 승인한 위치에 저장하고, 저장 영수증의 이벤트 번호와 실제 파일을 다시 읽은 결과를 표시한다. 통신이 끊겼거나 파일 이동·변경이 의심되면 **저장본·인용 업무 상태 확인**에 같은 서명 파일을 지정한다. 이미 저장 영수증이 있으면 남아 있는 파일을 대조하고 결과만 반환한다. Word 자체의 화면 렌더링은 별도 단계다.

같은 플릿의 `work_documents` 조회 범위도 프로필·보드·테넌트와 일치하면, 승인 문서에 인용한 개인 업무 자료를 현재 기록과 대조한다. 저장본 해시가 일치하더라도 인용 자료가 바뀌면 해당 건수와 재검토 안내를 표시한다. 확인 가능한 미완료 원업무 중 가장 이른 현재 기한을 보여주며, 조회 시각을 기준으로 지난 기한과 24시간 이내 기한을 표시한다. 이 기한은 원업무에 입력한 날짜다. 문서 본문이나 근거 구절은 전달하지 않는다.

영수증과 저장본이 일치하면 **Windows 기본 문서 앱에서 원본 열기**를 사용할 수 있다. 같은 서명 파일을 선택하고 확인 창에서 실제 Windows 경로·영수증·해시를 확인한다. 앱은 선택한 WSL 배포판과 사용자의 `wslpath`로 저장 경로가 양방향으로 일치하는지 확인한다. Windows의 고정 NTFS·ReFS 드라이브에 있는 일반 DOCX가 대상이다. 배포판 내부 전용 경로, UNC 공유, 재분석 지점을 거치는 경로는 지원하지 않는다. Windows에서 원본과 상위 폴더를 잠근 상태로 SHA-256을 대조한 뒤 등록된 기본 앱에 열기를 요청한다. 결과에는 전달한 경로가 표시되며 Office의 렌더링 완료 여부는 해당 앱에서 확인한다.

로컬 연결에서는 같은 패널의 **이 PC의 업무 제안 모드 조회**로 개인 업무 제안에 적용된 상태와 조회 시각을 확인한다. 직접 설정한 상태가 만료되면 저장된 Outlook 가용성 또는 기본값을 적용한다. 다시 누르면 최신 값을 읽는다. 일정 제목과 업무 본문은 조회하지 않는다. **업무 제안 모드 직접 변경 방법**을 펼치면 확인된 프로필·보드·테넌트를 지정한 WSL 운영자 명령을 볼 수 있다. 실제 변경은 그 플릿의 운영자 세션에서 수행한다.

이 조회를 허용하려면 기존 `fleet-operators.json`의 해당 플릿 항목에 `"personal_presence":{"gateway_home":"/home/operator/.hermes","profile":"default","board":"default","tenant":""}`를 추가한다. 경로와 프로필은 해당 Gateway의 실제 값으로 지정한다. 빈 테넌트는 기본 개인 범위다. 정책에 지정된 범위만 기존 로컬 제어 소켓의 `presence-status` 조회로 읽을 수 있다.

운영자가 앱에서 서명 변경도 허용하려면 해당 플릿의 특정 `keys` 항목에 `"adele-personal-presence-set":true`와 별도 `"personal_presence_write":{"gateway_home":"/home/operator/.hermes","profile":"default","board":"default","tenant":""}`를 함께 지정한다. 해당 보드가 통상적인 Kanban 초기화로 설정 변경 추적을 설치한 뒤, 이 범위를 조회하면 **서명으로 업무 제안 모드 변경**을 사용할 수 있다.

운영자 키 ID와 원하는 모드를 선택하고 필요하면 현지 만료 시각을 입력해 서명 요청을 작성한다. 전체 봉투를 기존 Ed25519 규칙으로 서명하고 `params`에 `signature`를 추가한 JSON 파일을 선택한다. 앱이 파일을 대조한 뒤 Windows 확인 창에 대상, 모드, 만료, 요청 작성 시각과 제출 기한을 표시한다. 서명 요청의 제출 기한은 작성 후 15분이며 모드의 만료 시각은 별도다. `auto`는 모드 만료를 지정하지 않는다. 같은 파일은 운영자 CLI의 `presence-set` 표준 입력으로도 제출할 수 있다.

Gateway는 작성 당시의 설정 버전과 현재 버전을 대조하고, 모드 설정과 영수증을 같은 트랜잭션에 기록한다. 앱에는 사용자가 제출을 확인한 시각과 Gateway 적용 시각이 각각 표시된다. 결과를 받지 못하면 같은 서명을 다시 제출해 최초 적용 기록을 확인한다. 그사이에 다른 설정이 적용됐거나 미적용 요청의 기한이 지났으면 다시 조회해 새 요청을 작성한다.

패널, 실행 기록과 카드 취소 확인 문구는 앱에서 선택한 언어를 따른다. 표시 언어를 지정하지 않은 한국어 Windows에서는 Gateway가 한국어 Desktop 언어팩을 제공하면 한국어를 적용한다. 이 부분 언어팩은 채팅 작업 진입점의 공통 문구를 제공하며, 앱의 다른 미번역 항목에는 영어 기본값을 사용한다.

**같은 테넌트의 직접 의존 관계**를 펼치면 동일 보드·테넌트 안의 직접 선행 카드와 후속 카드에 대해 전체 수와 미종료 수를 표시한다. 완료·보관 카드는 의존성 검사에서 종료된 것으로 집계한다. 목록은 방향별 최대 8건이며 미종료 카드부터 ID와 공통 상태를 표시한다. 전체 수가 더 크면 표시 건수와 전체 건수를 함께 보여 준다. 제목·본문·작업자 정보는 전송하지 않는다. 이 집계는 선택한 테넌트 안의 연결만 보여주므로 플릿 전체 스케줄러의 실행 가능 판정과 범위가 다르다.

카드 조회 결과의 **실행 기록**에는 실행 횟수가 표시된다. 펼치면 보드가 현재 배정한 실행의 ID·실행 상태·시작 시각·마지막 활동 보고·종료 시각을 확인할 수 있다. 현재 배정이 없으면 마지막으로 기록된 실행을 표시한다. 활동 보고는 워커가 남긴 당시의 기록이며, 조회 순간의 프로세스 생존이나 외부 작업 종료를 보증하지 않는다. 구버전 보드에서 상세를 제공하지 않는 경우와 실행 횟수가 0인 경우를 구분한다.

Windows 기본 창의 **설정 → Gateway → 진단 → 아델 작업 카드 상태**에서 보드 식별자와 작업 ID를 각각 입력하고 **카드 조회**를 누른다. 조회는 입력한 플릿 대상의 해당 보드에서 한 번 수행한다. 응답의 플릿·조회 ID·보드·작업 ID가 일치하면 카드 상태와 공통 작업 상태, 서명 완료 승인 대상 여부, 완료 승인 영수증과 조회 시각을 표시한다. 수신된 영수증이 있으면 승인 이벤트 번호가 함께 표시된다. 구버전에서 영수증 필드를 제공하지 않는 경우, 제공했지만 승인 기록이 없는 경우, 카드가 없는 경우, 보드 자체를 확인할 수 없는 경우를 구분한다. 입력 대상을 바꾸면 이전 결과를 지운다.

Windows에서 `hermes adele-control task-status --board default --task-id t_12345678 --request-id read-42`에 위 예시의 플릿·Gateway·WSL 대상 옵션을 붙여 호출한다. 보드와 카드 ID는 필수다. Gateway는 선택한 플릿 안의 기존 보드 DB를 읽기 전용으로 연다.

`outcome=available`이면 `result.board`와 `result.task_id`가 요청과 일치한다. `result.task`에는 카드의 원래 `status`, 공통 `work_state`, 운영자 완료 승인 대상 여부인 `operator_review`, 마지막 카드 이벤트 번호 `last_event_id`가 들어간다. 운영자 승인 대상 카드가 검토 단계에 들어가면 `work_state`는 `awaiting_approval`이다. 읽을 수 있는 보드에 카드가 없으면 `task`는 `null`이다. 보드를 열 수 없거나 응답을 대조할 수 없으면 `outcome=unconfirmed`이다.

운영자 승인 후 응답이 끊기면 같은 보드·카드를 다시 조회한다. 완료되거나 보관된 카드의 `completion_receipt`는 보드에 기록된 마지막 완료 승인의 `request_id`, `review_digest`, `review_event_id`, `event_id`, `decision_sha256`를 담는다. 앱은 보관해 둔 원래 서명 요청과 이 값들을 대조할 수 있다. `decision_sha256`의 입력은 서명을 포함한 결정 객체 전체를 Python의 `json.dumps(decision, ensure_ascii=True, sort_keys=True, separators=(",", ":"))`로 직렬화한 ASCII 바이트다. 영수증이 없거나 이전 Gateway가 필드를 생략한 경우 카드 상태만 확인할 수 있다.

같은 보드에서 같은 서명 주체가 완료 승인에 이미 쓴 요청 ID를 다른 결정에 사용하면 승인이 거절된다. 완료된 카드를 보관한 후에도 같은 서명 결정의 재전송은 기존 승인을 확인한다. 이 검사는 보드에 남아 있는 승인 이벤트를 사용한다. 카드를 영구 삭제하면 해당 카드의 승인 이벤트도 삭제된다.

### 운영자 완료 승인안 조회

Desktop 진단의 **아델 작업 카드 상태**에서 같은 보드와 작업 ID를 입력한 뒤 **서명 승인 파일 대조**를 누르고 원래 결정 JSON을 선택한다. 앱은 파일의 플릿·보드·카드를 대조하고 Gateway의 `task-status`를 새로 읽는다. 카드의 마지막 완료 승인 영수증에 담긴 원래 요청 ID·검토 해시·서명 결정 전체의 SHA-256이 일치할 때만 **선택한 서명 결정과 일치함**을 표시한다. 서명 원본과 계산한 해시는 Windows 기본 프로세스에 남는다. 과거 거래 조회이므로 현재 시각이 결정의 제출 유효시각을 지났어도 영수증을 대조할 수 있다.

`task-review --board <보드> --task-id <카드> --key-id <운영자 키 ID>`에 플릿과 Gateway 대상 옵션을 지정한다. `--request-id`로 화면의 조회 요청을 구분할 수 있다. 응답의 `result.proposal.review`에는 검토 대상 카드·제출 요약·첨부 목록·댓글이, `result.proposal.sign`에는 운영자가 확인한 뒤 서명할 객체가 들어 있다. 앱은 조회 요청 ID와 서명할 결정의 요청 ID를 별도로 보관한다. 승인을 기다리는 동안 카드를 편집했거나 15분의 유효기간이 지났으면 승인안을 다시 조회한다.

확인한 승인안을 제출하려면 `result.proposal.sign` 객체를 기존 Ed25519 규칙으로 서명한다. `sign.params`에 Base64 `signature`를 추가한 JSON을 `hermes adele-control approve-task`의 표준 입력에 전달한다. 대상 옵션은 조회와 같다. 보드와 카드 ID는 서명된 객체에 포함되어 있다. `accepted` 응답의 `result.completion_receipt`에는 보드에 기록된 승인 이벤트 번호와 서명 결정의 해시가 들어간다. WSL과 Windows가 이 해시를 각각 대조한다. 시간 초과 또는 `unconfirmed` 응답 후에는 `task-status`로 결과를 조회한다. 다시 제출할 때는 원래 서명 결정을 사용한다.

승인 결과를 자동 대조할 때는 `hermes adele-control approval-status`에 같은 대상 옵션을 붙이고, 표준 입력으로 원래 서명한 결정을 전달한다. Windows는 선택한 플릿의 보드·카드 상태를 WSL에 조회하고 서명 결정과 영수증을 로컬에서 대조한다. 조회 ID를 생략하면 새로 발급한다. 일치할 때만 `available`과 영수증을 반환한다. `approval_not_observed`는 조회 시점에 영수증이 없다는 뜻이고, `approval_receipt_mismatch`는 다른 결정의 영수증이 있다는 뜻이다. 카드 삭제, 구버전 Gateway 또는 조회 실패로 확인할 수 없는 경우에도 `unconfirmed`를 반환한다.

### Windows에서 긴급 중지 제출과 상태 확인 (ADE-056-07)

로컬 채팅 입력창의 **+ → 플릿 긴급 중지 및 상태**, 또는 **설정 → Gateway → 진단**에서 **플릿 전체 긴급 중지 → 서명된 중지 요청 선택…**을 누른다. Windows 기본 창에서 대상 플릿의 원래 서명 요청 JSON을 고른다. 이어지는 확인 창에서 플릿, WSL 배포판·계정, Gateway 홈, 요청 ID, 키 ID와 사유 해시를 확인한 후 제출한다.

이 동작은 `adele-emergency-stop` 권한을 가진 서명을 기존 `hermes adele-control stop`으로 전달한다. 보이는 채팅 한 개를 넘어 플릿 전체에 적용된다. 화면은 신규 접수와 같은 요청의 기존 영수증을 구분한다. 응답이 끊기면 같은 파일로 **긴급 중지 접수 기록**을 먼저 조회하고, 현재 잠금과 남은 작업은 **상태 조회**에서 확인한다. 서명·사유 본문은 렌더러에 전달하지 않는다.

Desktop은 알림 종류별 사용자 설정과 창의 포커스를 적용한다. 포커스된 창에서 대화 본문이나 분할 대화 탭에 승인 요청이 보이면 카드로 처리한다. 설정 화면이나 다른 탭이 해당 대화를 가리면 같은 런타임이 선택된 상태여도 OS 알림을 보낼 수 있다. 창을 벗어나면 마지막으로 집중한 대화의 완료 알림이 대상이다. 같은 대화에 연달아 도착한 서로 다른 승인은 각각의 큐 요청 ID 또는 프레임 ID로 구분하고, 같은 승인 이벤트의 단시간 재전송만 합친다. OS 알림을 꺼도 대기 카드는 유지한다.

Windows Desktop의 **설정 → Gateway → 진단** 영역에서 **로컬 WSL 아델 플릿 상태**를 조회할 수 있다. 새 설정 화면에서는 저장된 연결의 고급 설정을 펼친다. **상태 조회**는 한 번 조회한다. **자동 조회 켜기**를 선택하면 창에 포커스가 있고 해당 항목이 보일 때만 조회를 이어간다. 정상 응답 후 10초, 통신 실패 후 30초 뒤 다시 시도한다. 창을 떠나거나 항목을 숨기면 후속 요청을 멈추고 돌아오면 다시 조회한다. 설정 화면을 닫으면 자동 조회가 종료된다. 대상 설정이 없거나 잘못됐을 때는 설정을 고친 뒤 다시 켠다.

표시된 조회 시각과 플릿·배포판으로 대상을 확인할 수 있다. Gateway 관측의 유효시각이 지나면 남은 작업을 확인 불가로 표시한다. 통신이 실패하면 잠금·세대·잔여 작업 값 대신 확인 불가를 표시하고, 마지막으로 확인한 플릿과 시각을 함께 남긴다. 수동 조회와 자동 조회가 겹치면 진행 중인 요청 하나의 결과를 공유한다.

처음 조회하면 앱 데이터 폴더의 `adele-fleet.json` 경로가 표시된다. Windows 운영자가 그 위치에 다음 형식으로 기존 WSL 설치의 대상 정보를 지정한다. `python`은 해당 배포판에 Hermes가 설치된 신뢰하는 인터프리터 절대 경로다. 플릿 ID와 Gateway 홈은 WSL 운영자 제어 설정의 값과 일치해야 한다.

```json
{"distro":"Ubuntu","user":"operator","python":"/opt/hermes/venv/bin/python","gateway_home":"/home/operator/.hermes","fleet_id":"my-fleet"}
```

앱은 Windows 기본 창에서 고정된 읽기 전용 `status` 호출을 실행하고 응답의 플릿과 조회 ID를 대조한다. 화면에는 잠금 여부와 세대, 남은 작업의 관측 결과가 표시된다. 설정 파일에 서명키나 API 토큰을 넣을 필요는 없다.

같은 진단 영역의 **긴급 중지 접수 기록 → 서명 요청 파일 선택**에서 보관한 원래 중지 JSON을 선택할 수 있다. Windows 기본 프로세스가 파일을 읽고 기존 읽기 전용 `stop-receipt`로 원장의 거래를 조회한다. 서명과 사유 본문은 WSL과 화면에 전달하지 않는다. 일치하는 경우 플릿·원래 요청 ID·중지 세대·기록 시각을 표시한다. 접수 기록은 과거의 거래를 설명하며 현재 잠금 상태는 별도 상태 조회에서 확인한다.

Windows 운영자 앱에서 중지 요청의 응답을 받기 전에 연결이 끊기면, 같은 플릿 옵션으로 `hermes adele-control stop-status`를 호출하고 원래 서명한 중지 객체를 표준 입력으로 전달한다. 조회용 `--request-id`를 생략하면 클라이언트가 새 ID를 발급한다. WSL에는 키 ID, 원래 중지 요청 ID, 사유의 SHA-256과 조회 ID를 전달한다. 서명과 사유 본문은 Windows에 남는다.

Gateway는 해당 플릿의 운영자 공개키에 연결된 원장의 과거 중지 거래를 읽는다. 일치하면 `available`과 `result.recorded_stop`에 당시 권위·세대·기록 시각을 반환한다. `stop_not_observed`는 해당 키와 요청 ID의 기록이 조회 시점에 없다는 뜻이다. `stop_receipt_mismatch`는 해당 ID에 다른 의미의 거래가 기록된 경우다. 두 경우 모두 `unconfirmed`를 반환한다. 현재 실행 중인 작업과 복구 후의 잠금 상태는 별도로 `status`에서 확인한다.

WSL과 Windows는 접수 영수증의 작업별 필드를 대조한다. 중지는 잠금이 설정된 세대, 복구 검토는 요청한 권위 식별자·세대와 발급된 검토 번호, 재가동은 같은 권위의 다음 세대·잠금 해제·서명한 검토 번호를 확인한다. Codex 사용량 보류 해제는 서명에 포함된 보류 번호와 일치해야 한다. 재가동 응답에 검토 번호가 없는 이전 Gateway를 사용하는 경우에는 `unconfirmed`로 처리하므로 현재 상태를 다시 조회한다.

`stop`의 `accepted`는 해당 요청이 원장에 기록됐다는 뜻이다. 이전 요청을 재전송하면 최초 영수증이 돌아온다. 앱은 현재 상태를 표시할 때 `status`의 `result.stop`과 `result.gateway_work`를 사용한다. 두 필드는 같은 시점의 중지 세대와 실행기 보고에서 나온다.

| `gateway_work.state` | 앱에 표시할 의미 |
|---|---|
| `not_applicable` | 조회 시점에 활성 중지가 없음 |
| `work_remaining` | 등록된 Gateway가 추적 중인 작업이 남아 있음 |
| `no_work_observed` | 등록된 모든 Gateway가 추적 대상 작업 수를 0으로 보고함 |
| `unconfirmed` | 명단 또는 관측값이 누락됐거나, 오래됐거나, 유효한 보고로 확인되지 않음 |

관측에 근거한 두 상태의 `valid_until`은 가장 먼저 만료되는 보고의 시각이다. 앱은 이 시각이 지나면 새 상태를 조회한다. 구버전 Gateway가 `gateway_work`를 생략하거나 조회가 끊기면 잔여 작업 확인 여부를 ‘확인 불가’로 표시한다. 외부 서비스에 이미 적용된 변경은 해당 서비스의 기록으로 대조한다.

### 도구 실행 결과 대조

운영자는 `status`의 `tool_dispatches.pending`에서 `receipt_id`를 선택한다. `state`가 `outcome_unknown`이고 `returned_at`이 기록된 호출을 대조할 수 있다. 외부 작업이 최종 상태에 도달했는지 서비스 기록에서 확인한다. 지연 실행 가능성이 남아 있으면 보류를 유지한다.

`returned_at`이 비어 있으면 Linux에서 `hermes adele-control observe-tool-exit`를 사용할 수 있다. `adele-tool-exit-observe` 권한이 있는 키로 `fleet_id`, `key_id`, `request_id`, `receipt_id`를 서명한다. Gateway는 같은 부팅과 PID 네임스페이스에서 커널이 해당 PID의 부재 또는 종료를 확인할 때만 `exit_observation_id`를 저장해 반환한다. 같은 요청을 재전송하면 기존 ID를 돌려준다. 실행기 식별 정보가 없는 구버전 기록, 재부팅, 사용 중인 PID의 재사용, 관측 권한 부족은 보류 상태를 유지한다.

운영자는 종료 관측 후 하위 프로세스와 외부 서비스의 대기 작업까지 확인한다. 최종 판정 요청에 해당 `exit_observation_id`를 포함해 새로 서명한다. 종료 관측만으로는 재시도가 허용되지 않는다.

`reconcile-tool`의 서명 명령은 `adele-tool-dispatch-reconcile`이다. 플릿 신뢰 파일에서 이 명령 권한을 부여받은 키로 `fleet_id`, `key_id`, `request_id`, `receipt_id`, `outcome`, `evidence_ref`를 서명한다. `evidence_ref`에는 증빙 파일의 SHA-256을 `sha256:`과 소문자 16진수 64자리로 넣는다. 증빙 파일은 운영자가 보관한다.

- `applied`는 외부 변경을 확인했다는 판정이다. 중복 쓰기를 막기 위해 자동 재시도 보류가 유지된다.
- `no_effect`는 외부 변경이 없고 뒤늦게 실행될 가능성도 없음을 확인했다는 판정이다. 해당 영수증의 원장 보류가 해제된다. 기존 호출 ID는 계속 소비된 상태이며, 이미 차단된 카드는 별도로 재개해야 한다.
- 같은 서명 요청을 재전송하면 기존 판정을 반환한다. `tool_dispatches.recent_reviews`에는 최근 판정 32건의 운영자, 증빙 해시, 판정 시각을 표시한다.

실제 설치에서는 운영자 서명 키와 Gateway 데이터에 에이전트 실행기가 접근하지 못하도록 OS 권한을 분리해야 한다. 이 호출은 운영자 제어를 전달한다. Windows 앱의 UI와 Windows에서 직접 실행하는 작업의 취소·종료 확인 및 전체 외부 효과 대조는 별도 작업이다.
