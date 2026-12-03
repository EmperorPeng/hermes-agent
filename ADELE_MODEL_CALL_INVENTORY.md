# 아델 모델 호출 경로 조사

기준: Hermes `0bd9b61b723ef3a6c4f9e170a5319814b8425e3c`, 아델 요구 Q.065–070, Q.071–073. 이 목록은 정적 조사이며 완전한 호출 차단이나 실제 과금 방지의 증거가 아니다.

| 경로 | 확인된 진입점 | 대체·우회와 다음 검증 |
|---|---|---|
| CLI·Gateway 시작 시 공급자 선택 | `hermes_cli/runtime_provider.py:resolve_runtime_with_fallback` | 기본 인증 실패 시 `get_fallback_chain` 순회; 해석 후 실제 endpoint·인증 상태 검사 필요 |
| 에이전트 초기화 | `agent/agent_init_fallback.py:walk_init_fallback_chain` | 기본 클라이언트 실패 시 별도 대체 순회; 생성된 클라이언트의 실제 경로 확인 필요 |
| 주 모델 일반·스트리밍 | `agent/turn_api_call.py:perform_api_call`, `agent/client_lifecycle.py:_create_request_openai_client` | 턴 실행 콜백의 경로와 요청용 클라이언트의 URL을 비교한다. 소켓·별도 직접 호출·복구·재시도와 인증 검증 필요 |
| 주 모델 실행 중 대체 | `agent/chat_completion_helpers.py:try_activate_fallback` | 에이전트의 `_fallback_chain`을 순회; 초기화 외 변경·경쟁 경로 검증 필요 |
| 보조 호출 | `agent/auxiliary_client.py:call_llm`, `_relay_sync_completion`, `_relay_async_completion`, `_relay_sync_stream` | 동기·비동기·스트리밍 dispatcher에서 실제 client URL을 확인한다. wrapper와 내부 client URL이 다르면 거절; 다른 직접 호출·인증·소켓은 미검증 |
| 보조 작업 개별 대체 | `agent/auxiliary_client.py:_try_configured_fallback_chain`, `_try_main_fallback_chain` | 작업별 fallback과 공통 fallback 각각 검사; 생성된 클라이언트의 경로와 후속 재시도 검증 필요 |
| 하위 에이전트·백그라운드 작업 | `agent/subagents/spawn.py`, `agent/background_review.py`, `agent/curator.py` | 부모 설정·예산이 자동으로 전역 상한을 보장하지 않음. 별도 실행·경쟁 시험 필요 |
| Codex App Server | `agent/transports/codex_app_server_session.py:run_turn` | 매 턴 계정과 사용량을 조회하고 누락·소진·크레딧 보유 시 시작을 막는다. 실제 endpoint, 추가 과금 설정 및 동시 호출의 원자적 예약은 별도 검증 필요 |
| 다른 모델 경로 | `agent/codex_runtime.py`, `agent/prompt_cache_lifecycle/warmer.py`, 도구·플러그인 | 독립 SDK 호출·process provider·MCP·외부 도구의 실행 경계를 조사해야 함 |

## 이번 구현과 한계

설정된 대체 후보를 고르는 주 실행·보조 호출·cron 경로에서 명시된 외부 유료 provider, 외부 custom endpoint, 확인 불가능한 custom 경로를 제외한다. 원본 설정을 읽거나 변경하는 함수는 설정된 후보를 보존한다. loopback으로 명시된 로컬 서버와 표준 Codex 후보는 다음 단계에서 확인하도록 남긴다. 이 검사는 후보 설정만 대상으로 하며 주소의 실제 연결 대상, 프록시·DNS·서버 내부 동작, 활성 자격증명, 구독 잔량, 주 호출 및 도구 내부 호출을 검증하지 않는다. 따라서 이 변경만으로 유료 호출 차단을 주장하지 않는다.

주 에이전트 턴 콜백은 해석된 경로가 명시된 loopback 모델 서버 또는 표준 Codex endpoint일 때만 통과시킨다. 이 경계는 공급자·URL·전송 모드의 메타데이터 검사이며 요청별 실제 클라이언트, 프록시, 인증과 사용량을 검증하지 않는다. 아직 검증하지 않은 process 기반 전송은 이 콜백에서 허용하지 않는다. 별도 경로인 Codex App Server는 각 턴마다 개인 ChatGPT 구독과 기본 공급자를 확인하고 `account/rateLimits/read`에서 포함 사용 허용·한도와 크레딧 부재를 확인하지 못하면 시작하지 않는다. 한도 정보나 크레딧 상태가 제공되지 않는 서버에서는 보수적으로 실행이 차단될 수 있다.

이 사전 조회는 예약이 아니며 진행 중 턴의 후속 호출, 동시 요청, 확인 직후 계정 변경이나 추가 과금 설정을 통제하지 못한다. `hasCredits=false`만으로 추가 과금이 꺼져 있다고 단정하지 않는다. 실제 사용자 계정과 모델 호출에 대한 허용·과금 여부는 여전히 미검증이다.

보조 호출의 세 dispatcher는 클라이언트 주소와 Codex 래퍼 여부를 확인하며, 래퍼와 내부 클라이언트 주소가 다르면 거절한다. 이 역시 실제 소켓·HTTP 리다이렉트·로컬 프록시의 외부 전달, 구독 인증·사용량, dispatcher를 우회하는 도구·플러그인을 차단한다는 증거가 아니다.

주 요청용 일반 SDK 클라이언트는 생성·캐시 재사용 시 agent 설정 및 실제 클라이언트의 주소가 일치하는지 확인한다. 불일치한 새 클라이언트는 닫고, 캐시 클라이언트는 반납한다. 기존 MoA와 Mock 객체의 별도 반환 경로, 프로세스·비 SDK 전송, 연결 후 redirect·proxy 등은 이 검사만으로 보장되지 않는다.

다음 단계: 인증 방식과 실제 소켓 경계를 검증하고, 다른 전송·외부 실행 경로를 추적한다. 사용량을 알 수 없거나 소진된 경우의 정책과 하위 작업 간 원자적 예산 제어는 별도 구현·통합 시험이 필요하다.

## 검증 기록

2026-12-03: WSL Ubuntu의 격리된 Python 3.12 시험 환경에서 `scripts/run_tests.sh tests/agent/test_adele_model_policy.py`의 12개 사례가 통과했다. 후보 주소·공급자, 설정 원본 보존과 초기화 시 거절된 공급자를 해석하지 않는 동작을 확인한 결과다. 프로젝트의 전체 의존성과 Python 3.14 정식 환경, 나머지 대체 경로·실제 전송·구독 계정에 대한 통합 시험을 대체하지 않는다. Windows 파일시스템에서 전체 bytecode 사전 컴파일이 지연되어 해당 최적화만 중단한 뒤 테스트 러너를 계속 실행했다.

같은 환경에서 주 턴 콜백의 허용·거절 검사와 기존 스트리밍 회귀 테스트를 함께 실행해 32개 사례가 통과했다. 허용된 로컬 스트리밍 콜백은 호출되고 거절된 경로는 일반·스트리밍 콜백에 도달하지 않음을 격리된 모의 호출로 확인했다. 외부 통신이나 실제 자격증명은 사용하지 않았다. 기존 프로세스 공급자 스트리밍 자체의 회귀 시험에서는 정책 검사를 격리해 실행했으며, 해당 공급자가 아델에서 허용된다는 뜻이 아니다.

이후 보조 dispatcher 검사와 기존 자동 공급자 선택 회귀 시험에서 30개 사례가 통과했다. 동기·비동기·스트리밍 유료 주소 거절, 로컬 요청, 동기·비동기 Codex 래퍼의 주소 불일치 거절을 합성 클라이언트로 확인했다. 실제 서비스·구독 및 네트워크 경계 검증은 남아 있다.

주 요청 클라이언트 생성·재사용 검사 및 기존 재사용 회귀 시험은 같은 격리 환경에서 36개 사례가 통과했다. 시험은 합성 클라이언트를 사용했으며 Python 3.14 정식 환경과 실제 구독·소켓 검증은 남아 있다.

Codex App Server 계정 검사와 기존 세션 회귀 시험은 같은 환경에서 94개 사례가 통과했다. API 키·불명 계정과 사용자 지정 공급자를 거절하고, 매 턴 계정을 다시 읽어 중간 변경을 감지하는지 합성 응답으로 확인했다. `account/read` 응답 형식은 로컬 Codex가 생성한 프로토콜 스키마와 대조했으며, 실제 사용자 계정 조회나 모델 호출은 실행하지 않았다.

App Server 사용량 사전 검사와 기존 세션 회귀 시험은 같은 격리 환경에서 105개 사례가 통과했다. 합성 응답의 누락·소진·크레딧 보유 및 검사 도중 중단을 확인했다. 실제 응답의 제공 여부와 최신성, 다른 모델 호출 경로, 추가 과금 설정 및 턴 안팎의 동시성은 이 시험 범위 밖이다.
