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
| Codex App Server | `agent/transports/codex_app_server_session.py:run_turn` | 새·재개 스레드가 보고한 공급자와 매 턴 계정·사용량을 검사한다. 실제 endpoint, 추가 과금 설정 및 동시 호출의 원자적 예약은 별도 검증 필요 |
| 다른 모델 경로 | `agent/codex_runtime.py`, `agent/prompt_cache_lifecycle/warmer.py`, 도구·플러그인 | 독립 SDK 호출·process provider·MCP·외부 도구의 실행 경계를 조사해야 함 |

## 이번 구현과 한계

| 자동 호출 계기 | 모델 호출 경로 | 아델에서의 처리 |
|---|---|---|
| Codex App Server 전송 뒤 알림 처리 오류(B03) | `turn/start`·`thread/compact/start` → 전송 예약 → 알림 투영·서버 요청 처리 → 세션 사용량 | 전송을 시도한 뒤 로컬 처리에서 예외가 발생하면 해당 요청의 결과와 이미 받은 사용량을 원장 기록 경로에 전달한다. 보고가 없으면 전송 시도 한 건만 기록한다. 동일 턴의 종료 증거가 없으면 예약 보류를 유지한다. |
| 일반 대화의 자동 요약 및 선행 요약(B01·B04) | 턴 시작·유휴 시간·다음 모델 요청 직전·도구 결과·컨텍스트 초과 → `_compress_context`; `compression.prepare_ahead` → `_run_pass` | 자동 요약과 지연 재시도에 로컬 모델 정책을 적용한다. 외부 압축 엔진·필수 체크포인트·서버 측 압축은 보류한다. 로컬 요약이 없으면 대화 원문을 유지한다. 원래 요청이 주 모델 한도에 들어가면 계속 진행하고, 한도를 넘거나 적합 여부를 알 수 없으면 `compression_deferred`를 반환한다. 명시적 `/compress`와 주 모델의 원래 요청은 각자의 모델 설정을 따른다. |
| Gateway의 턴 시작 전 대화 자동 압축(B01·B04) | `_hmwa_run_session_hygiene` → 분리된 압축 작업 → `call_llm(task="compression")` | 대화와 도구 결과는 루프백 `auxiliary.compression` 또는 상속한 로컬 모델로 요약한다. 외부 컨텍스트 엔진·필수 기억 체크포인트·Codex 서버 측 압축 요청은 보류한다. 로컬 요약을 얻지 못하면 저장된 대화를 유지하고 해당 턴에 보낼 메시지 수만 제한한다. 기존 워터마크가 확보된 로컬 작업은 대기 시간 이후에도 성공한 요약을 반영할 수 있다. 직접 요청한 `/compress`와 공급자 자체의 자동 압축은 별도 경로다. |
| 일반 `/goal` 턴 종료 후 계속·완료 판단(B01·B04) | CLI·TUI·Gateway의 턴 종료 → `GoalManager.evaluate_after_turn` → `judge_goal` → 로컬 `auxiliary.goal_judge` | 목표·계약·직전 응답·해당 세션 프로세스의 명령 및 최근 출력이 자동 판정 입력에 포함된다. 판정 호출 범위에서 루프백 정책을 사용한다. 외부 경로 거절 시 목표를 일시 정지하고 후속 턴을 큐에 넣지 않는다. 일반 대화 턴과 사용자가 요청한 `/goal draft`는 각자의 모델 설정을 사용한다. |
| Kanban 목표 카드의 자동 완료 판정(B01·B04) | 워커의 `run_kanban_goal_loop`, `kanban_complete`·`kanban_request_review` 도구와 대응 CLI → `judge_goal` → `call_llm(task="goal_judge")` | 카드 본문과 결과 요약을 판정할 때 로컬 정책을 적용한다. 인계 전 클라이언트 조회도 같은 정책으로 로컬 제공자와 HTTP 주소를 대조한다. 원격 경로 설정이나 주소 불일치는 판정 보류로 전달하고 워커 반복을 중지하며, 인계 호출에는 보류 사유를 반환한다. 허용된 로컬 서버 자체의 장애에 대한 기존 인계 처리는 별도다. |
| Supermemory 일반 세션·기억 미러링(B01·B04/Q069·Q086) | 공급자 `initialize → _refresh_profile`, `prefetch` 검색, `sync_turn` 대화 인덱싱, `on_memory_write` 미러링 및 세션 전환·종료 시 실패한 문서 재전송 | 호스트가 고정 카탈로그 설치본을 확인한 뒤 자동 콜백과 SDK를 분리한다. 일반 세션은 프로필·검색·저장 요청이나 재시도 큐를 생성하지 않는다. 직접 사용은 ID 지정 문서 읽기·기억 삭제만 지원한다. 목적지·네임스페이스·ID·읽기 위치를 제시한 1회 승인 후 실제 HTTP 클라이언트를 같은 주소에 묶는다. 별도 관리자 설정·상태 조회는 공급자의 접속 점검을 사용한다. [고정 공급자 소스](https://github.com/supermemoryai/hermes-supermemory/blob/2b5eb2e9d23eb998925b2b2e2639fa2c0052d90a/__init__.py) |
| 네이티브 HTTP 압축 및 예약 없는 직접 호출(B03/Q068–070) | `native_compaction_context_management → ResponsesApiTransport.build_kwargs → run_codex_stream` | Hermes는 별도 압축 POST 대신 일반 Responses 요청에 `context_management`를 담는다. 본 요청의 예약에 인라인 압축 허용 여부를 표시하고 동일 응답의 종료를 기다린다. 이는 서버가 실제로 압축을 수행했다는 뜻은 아니다. 현재 소스에서 호출자를 찾지 못한 독립 `/responses/compact` 경로와 예약을 거치지 않은 모델 POST는 호스트의 HTTP 검사에서 보류한다. App Server의 명시적 압축 RPC는 자체 예약을 계속 사용한다. |
| 보조 동기·비동기 Codex SDK(B03/Q068–070) | `CodexAuxiliaryClient`와 `AsyncCodexAuxiliaryClient → asyncio.to_thread`가 같은 `_CodexCompletionsAdapter.create → open_responses_stream`으로 합류 | 주 모델과 App Server가 공유하는 호스트 예약 및 계정별 포함 한도 조회를 실제 SDK 전송에 적용한다. 사용량을 확인하는 동안 마감되거나 취소된 보조 작업은 전송 전에 중단한다. 종료 이벤트 없이 닫힌 스트림은 기존 보류를 유지한다. 독립 서드파티 SDK는 이 어댑터를 사용하지 않을 수 있다. |
| 주 모델의 Codex HTTP 스트림과 대체·위임 작업(B03/Q068–070) | `run_codex_stream → open_responses_stream → responses.create`, 압축 전송 거절 후 평문 재전송 및 스트림 재시도 | 공식 HTTP 요청에 실제로 붙은 자격과 계정 ID로 포함 사용량을 조회한다. 개인 구독, 현재 한도 창, 크레딧·지출 제한 상태를 확인하고 App Server와 동일한 WSL 호스트 예약을 차지한다. 같은 요청의 명확한 거절 또는 같은 응답 ID의 공급자 종료 이벤트에서만 예약을 해제한다. 전송 후 결과가 끊기면 세션·응답 ID를 기존 운영자 보류 조회에 제공한다. 다른 호스트와 요청별 토큰 예측은 이 단위 밖이다. [공식 사용량 응답 스키마](https://github.com/openai/codex/blob/592e0c28f25ad311d957f64cfcbec4a6ee73d44f/codex-rs/codex-backend-openapi-models/src/models/rate_limit_status_payload.rs) |
| MCP 서버의 `sampling/createMessage` 요청 | `tools/mcp/sampling.py` → `call_llm(task="mcp")` | 서버가 요청한 모델 이름은 로컬 경로에서만 사용한다. 로컬 호출 실패는 MCP 오류로 반환한다. |
| 메모리 검색어 재작성 | `plugins/memory/query_rewrite.py` → `call_llm(task="memory_query_rewrite")` | 사용자 메시지를 루프백 모델로만 전달한다. 재작성에 실패하면 기존 검색 방식으로 돌아간다. |
| 자동 세션 제목 개선 | `auto_title_session` → `generate_title` → `call_llm` | 자동 처리에서만 로컬 정책을 적용한다. 실패하면 기존 규칙으로 제목을 만든다. 직접 실행한 제목 재생성은 일반 요청 정책을 따른다. |
| 자동 이미지 설명(B01·B04) | CLI·Gateway 사진 전처리, 비전 미지원 이력의 이미지 변환, Telegram 정적 스티커 → `describe_image_automatically` → 보조 비전 호출 | 자동 설명과 재시도는 로컬 모델을 사용한다. 실패하면 설명이 없다는 사실이나 스티커 이모지를 전달하며 외부 비전 재시도를 지시하지 않는다. 직접 요청한 도구 및 주 모델의 네이티브 이미지 전송은 고유 경로를 따른다. |
| 플러그인의 세션 시작·열기·종료·최종 처리·초기화 훅 | `PluginDispatchMixin.invoke_hook` → 플러그인 콜백 → `ctx.llm` → 동기·비동기 보조 모델 호출 | 호스트가 훅 실행 범위에 로컬 정책을 바인딩한다. 중첩 호출과 호스트가 컨텍스트를 복사한 작업 스레드에도 적용한다. |
| 발신자 확인 전 Gateway 플러그인 처리(B01·B04) | 메시지 수신 → `_hm_pre_gateway_dispatch_hook` → `ainvoke_hook("pre_gateway_dispatch")` → 플러그인 콜백 | 메시지를 받았다는 이유로 훅이 원격 모델을 사용할 수 없도록 동기·비동기 디스패치 모두에서 호스트 관리 모델을 로컬로 제한한다. 세션 생명주기 훅도 비동기 디스패치에서 같은 정책을 사용한다. |
| 그룹 음성의 호출어 사전 판별 | Telegram·WhatsApp·Photon·BlueBubbles → `spoken_mention_clips` → `transcribe_one_clip` → `transcribe_audio` | 사용자 호출 여부가 확인되기 전에는 설치된 faster-whisper와 캐시된 모델로만 판별한다. 사전 판별에 실패하면 해당 메시지를 접수하지 않는다. |
| Gateway 수신 음성의 자동 전사(B01·B04) | 즉시 처리 또는 진행 중인 턴의 대기열 → `GatewayInboundTranscriptionMixin._transcribe_one_clip` → `transcribe_audio` | 전사 대상 첨부는 일대일 대화와 그룹 모두에서 설치된 faster-whisper와 캐시된 모델로 전사한다. 로컬 전사에 실패하면 첨부 경로를 남기며, 인식된 단어가 없으면 재전송이나 텍스트 입력을 안내한다. |
| Gateway 답변 자동 낭독 및 Discord 도구 시작 알림(B01·B04) | 메시지 수신 후 `synthesize_auto_tts`, 턴 완료 후 `_send_voice_reply`, Discord `play_ack_in_voice`, 응답 스트림의 `StreamingTTSConsumer` | 채팅별 음성 모드·전역 자동 낭독은 로컬 모델 범위에서 처리한다. 툴 자격 조회, PCM 공급자 자동 선택, 외부 플러그인·명령, 기본 Edge를 통한 전송을 건너뛴다. 선택한 Piper 음성 파일이 설치되어 있거나 선택한 KittenTTS 모델이 이미 메모리에 있으면 로컬로 합성한다. 실패 시 기존 텍스트 응답이 전달된다. 명시적 TTS 도구, 데스크톱 자체 낭독·CLI 음성 모드는 별도 경로다. |
| 유휴 시간에 시작하는 스킬 정리(Q.067·068) | `maybe_run_curator` → `run_curator_review(trigger="scheduled")` → `_consolidation_pass` → `_run_llm_review` → 자식 `AIAgent` | 후보 선별과 사용 이력에 따른 상태 변경은 로컬 규칙으로 수행한다. 자동 통합은 자식 생성 전 로컬 모델 주소를 확정한다. 로컬 경로를 확인할 수 없거나 별도 기억 공급자의 체크포인트가 필수이면 통합을 보류하고 사유를 기록한다. |
| 등록된 플러그인의 주기적 유휴 작업(Q.067·068) | `run_plugin_idle_tasks` → `_execute` → 등록 콜백 → `ctx.llm.complete/acomplete` | 호스트 작업 스레드에서 콜백이 실행되는 동안 로컬 정책을 유지한다. 콜백 밖까지 전달된 경로 거절은 작업별 `deferred` 상태로 기록하고 설정 주기를 따른다. |
| 예약 중요 메일 분류(B01·B04) | `important-mail-monitor` → 별도 프로세스 `cron.scripts.classify_items` → `call_llm(task="monitor")` | 주기적으로 모은 메일 발신자·제목·본문을 분류하는 프로세스 안에서 로컬 모델 경로를 요구한다. 빈 목록은 모델을 부르지 않는다. 분류할 항목이 있는데 로컬 경로를 확인하지 못하면 오류 종료로 점검 보류를 알린다. |
| 로컬 전용 에이전트의 외부 기억 공급자 부팅(B01·B04) | `AIAgent` 생성 → `_init_memory` → 기존 공급자 세션 재사용 또는 플러그인 로드·`initialize` | 로컬 정책이 활성화된 작업은 외부 SDK 및 추출 스레드의 경로를 확인할 수 없으므로 공급자를 로드하거나 기존 세션을 재사용하지 않는다. 설정된 기본 파일 저장소는 계속 사용할 수 있다. 필수 압축 체크포인트는 기존 완료 조건을 따른다. |
| 일반 세션의 자동 기억 회상·동기화·추출(B01·B04) | `MemoryManager.on_turn_start/prefetch_all` → 조회, `sync_all/queue_prefetch_all` → 작업 스레드, `on_session_end` → 세션 추출 | 호스트가 공급자 콜백을 실행하는 동안 공통 모델 클라이언트는 로컬 정책을 따른다. 호스트 기억 작업 큐 및 `spawn_context_thread`로 만든 스레드에도 이 정책이 전달된다. 일반 세션에서 설치된 공급자가 별도 SDK로 직접 전송하는 범위는 공급자의 구현에 달려 있다. |
| Mem0 Platform·자체 호스팅 HTTP SDK(B01·B04) | 자동 회상·사실 추출 및 `handle_tool_call` → HTTP 서비스 | API 뒤의 모델 경로를 확인할 수 없어 로컬 주소의 서버를 포함해 검색·추출·편집을 보류한다. 고정 버전에서 소유권 조회와 삭제만 수행하는 `mem0_delete`는 확인된 외부 주소에 대해 1회 승인받는다. Platform SDK 사용 통계가 켜져 있으면 보류한다. [고정 공급자 소스](https://github.com/mem0ai/mem0/blob/43849c6e9d4d773b83a8144b6373aedc67241a5d/integrations/hermes-plugin-mem0/__init__.py) |
| Mem0 일반 세션 시작(B04·Q069·Q086) | `resolve_memory_provider` → 스키마 등록 → `initialize_all` → 공급자 `_create_backend` | 설치본의 카탈로그 고정 커밋을 확인하고 SDK 생성 직전에 공급자가 다시 읽은 실제 프로필을 검사한다. Platform 인증 ping, 원격 컬렉션 차원 점검, Ollama 모델 확인·가져오기가 필요한 시작은 보류하고 설정된 기본 파일 기억을 사용한다. 확인한 로컬 OSS 후보는 SDK 2.0.10, 명시적 루프백 OpenAI 호환 임베더·추출 모델, 경로 지정 내장 Qdrant, 비활성 SDK 통계 조합이다. 커스텀 HTTP 어댑터는 생성 시 접속하지 않으며 실제 도구 호출은 별도 전송 정책을 따른다. [공급자 생성자](https://github.com/mem0ai/mem0/blob/43849c6e9d4d773b83a8144b6373aedc67241a5d/integrations/hermes-plugin-mem0/_backend.py) · [확인한 SDK 초기화](https://github.com/mem0ai/mem0/blob/v2.0.10/mem0/memory/main.py) |
| Mem0 OSS의 자동 회상·대화 인덱싱 및 직접 도구(B04·Q069·Q086) | `sync_turn/prefetch/handle_tool_call` → `OSSBackend` → `Memory`의 임베더·추출 모델·벡터 저장소 | 초기화된 OpenAI·Ollama 클라이언트와 Qdrant의 경로를 각각 검사한다. 빈 공급자 필드가 선택한 기본 OpenAI, 외부·미확인 모델, 미확인 저장소, 활성 재정렬기·SDK 통계는 전송 동의로 허용할 수 없다. 확인된 원격 Qdrant REST는 자동 처리에서 보류하고 직접 호출에서만 모델·저장소 목적지와 인자를 표시해 승인받는다. 내장 Qdrant와 루프백 모델을 지원한다. 설정·초기화 자체와 서버 내부의 후속 통신은 이 경계 밖이다. [OSS 백엔드](https://github.com/mem0ai/mem0/blob/43849c6e9d4d773b83a8144b6373aedc67241a5d/integrations/hermes-plugin-mem0/_backend.py) · [SDK 모델 기본값](https://github.com/mem0ai/mem0/blob/43849c6e9d4d773b83a8144b6373aedc67241a5d/mem0/embeddings/configs.py) |
| 턴 종료 뒤 대화 이력의 점진적 요약(B01·B04) | `finalize_turn` → `_micro_compact` → 교환 내용 병합 또는 기존 요약 재압축 → `call_llm(task="compression")` | 이 선택 기능을 켜면 자동 요약은 로컬 경로만 사용한다. 경로 거절은 `local_route_deferred`로 기록한다. 대화 이력·기존 요약·처리 위치를 보존하며, 해당 교환의 연속 요약 실패 횟수를 늘리지 않는다. |
| 로컬 전용 작업에서 Codex App Server 턴·압축을 요청하는 경우(Q.067–069) | `run_codex_app_server_turn`·`compact_thread` → `_run_with_usage_slot` → 구독 계정 조회 및 모델 RPC | 로컬 정책이 활성화된 동안에는 서버 시작·재개, 사용량 예약, 계정 조회 및 턴·압축 명령 전에 요청을 보류한다. 건너뛴 압축은 통신 실패 대기시간을 발생시키지 않는다. |
| App Server 요청 전 보류의 사용량 귀속(B03) | `_request_under_usage_slot`의 `model_dispatch_attempted` → `_finish_codex_turn` → `_record_codex_app_server_usage` → 세션 사용량 저장소 | 예약 충돌·구독 확인 실패·전송 전 중단은 세션 호출 수와 DB 사용량에 더하지 않는다. 전송을 시도한 뒤 응답에서 사용량을 받지 못한 턴은 요청 시도 1회로 기록한다. |
| 전송 후 실패·중단된 명시적 App Server 압축의 사용량(B03) | `_compress_context_via_codex_app_server` → `compact_thread` → `_record_codex_app_server_usage` | 압축 실패 전 수신한 토큰과 전송 시도를 원래 세션에 기록한다. 토큰 보고가 없으면 시도 횟수만 기록한다. 실패한 압축으로 대화의 토큰 기준점을 갱신하지 않는다. |
| App Server 승인 대기·중단 중 수신한 회계 이벤트(B03) | `_run_started_turn`의 서버 요청 처리 및 `_drive_turn`의 중단 알림 소비 → 세션 사용량·구독 예약 | 승인 처리 직전에 대기열에서 꺼낸 같은 스레드·턴의 종료를 일반 종료 처리로 보내 예약을 해제한다. 중단 직후 이미 대기하는 토큰 알림은 동일한 스레드·턴의 보고값만 사용한다. 종료 확인이 없으면 불확실 예약을 유지한다. |
| 재시작 뒤 미확인 예약 조회(B03) | `turn/start` 응답 또는 같은 스레드의 압축 `turn/started` → 내구성 있는 예약 → `hermes adele-control status`의 `result.codex_usage` | 운영자는 보류 ID, 요청 종류·시각, 공급자 스레드 ID와 확인된 턴 ID를 대조할 수 있다. 턴 ID를 확보하기 전 중단된 요청은 알려진 항목만 표시한다. 식별 정보는 종료 증거가 아니며 운영자 해제에는 기존 서명과 증거 참조가 필요하다. |
| 기억·스킬 검토 중 부모 세션 교체(B03) | `spawn_background_review_thread` → `_run_review_fork`의 마무리 → 저장소 `record_auxiliary_usage` | 검토를 예약할 때 귀속 세션 ID를 고정한다. 완료 전에 부모 세션이 바뀌어도 기존 세션의 검토 사용량을 기록하며, 부모의 DB 참조가 해제된 경우에도 검토 스레드가 보유한 쓰기 핸들을 사용한다. |
| 매 턴 이후 자동 기억·스킬 검토(B01·B04) | `spawn_background_review_thread` → 자식 에이전트 생성 → 주 모델 재시도·보조 모델 호출 | 기존의 첫 모델 주소 확인에 이어 자동 검토 스레드 전체에 로컬 정책을 적용한다. 자식 생성 시 원격 Codex 대체 후보를 제외하고 호스트가 관리하는 보조 호출에도 로컬 경로를 요구한다. 사용자가 직접 요청한 `/refine`은 일반 요청 정책을 따른다. |

호스트가 관리하는 보조 LLM 호출은 명시된 로컬 Chat Completions 서버와 모델을 사용하고, 루프백에 연결된 HTTP 클라이언트를 확인한다. 기본 모델을 상속할 때도 같은 조건을 적용한다. 오류가 발생하면 다른 모델 공급자 탐색이나 계정 교체 없이 호출자에게 반환한다. 외부 MCP 서버 자체의 추론과 루프백 서버의 외부 재전송은 이 경계 밖에 있다. 이번 변경은 소스 경로를 대조했으며 실행 시험은 보류했다.

그룹 호출어 판별과 Gateway 수신 첨부 전사는 일반 전사 공급자를 조회하기 전에 로컬 경로로 분기한다. 따라서 자동 전사 중에는 클라우드 STT, 파일을 받는 플러그인 훅, 사용자 정의 명령을 호출하지 않는다. 사용자가 직접 시작한 음성 모드 녹음은 기존 전사 공급자 설정을 따른다.

설정된 대체 후보를 고르는 주 실행·보조 호출·cron 경로에서 명시된 외부 유료 provider, 외부 custom endpoint, 확인 불가능한 custom 경로를 제외한다. 원본 설정을 읽거나 변경하는 함수는 설정된 후보를 보존한다. loopback으로 명시된 로컬 서버와 표준 Codex 후보는 다음 단계에서 확인하도록 남긴다. 이 검사는 후보 설정만 대상으로 하며 주소의 실제 연결 대상, 프록시·DNS·서버 내부 동작, 활성 자격증명, 구독 잔량, 주 호출 및 도구 내부 호출을 검증하지 않는다. 따라서 이 변경만으로 유료 호출 차단을 주장하지 않는다.

주 에이전트 턴 콜백은 해석된 경로가 명시된 loopback 모델 서버 또는 표준 Codex endpoint일 때만 통과시킨다. 이 경계는 공급자·URL·전송 모드의 메타데이터 검사이며 요청별 실제 클라이언트, 프록시, 인증과 사용량을 검증하지 않는다. 아직 검증하지 않은 process 기반 전송은 이 콜백에서 허용하지 않는다. 별도 경로인 Codex App Server는 새로 시작하거나 재개한 스레드가 일관되게 `openai` 공급자를 보고하고, 각 턴마다 개인 ChatGPT 구독 및 포함 사용 허용·한도와 크레딧 부재를 확인하지 못하면 시작하지 않는다. 공급자·한도 정보나 크레딧 상태가 제공되지 않는 서버에서는 보수적으로 실행이 차단될 수 있다.

이 사전 조회는 예약이 아니며 진행 중 턴의 후속 호출, 동시 요청, 확인 직후 계정 변경이나 추가 과금 설정을 통제하지 못한다. `hasCredits=false`만으로 추가 과금이 꺼져 있다고 단정하지 않는다. 실제 사용자 계정과 모델 호출에 대한 허용·과금 여부는 여전히 미검증이다.

보조 호출의 세 dispatcher는 클라이언트 주소와 Codex 래퍼 여부를 확인하며, 래퍼와 내부 클라이언트 주소가 다르면 거절한다. 이 역시 실제 소켓·HTTP 리다이렉트·로컬 프록시의 외부 전달, 구독 인증·사용량, dispatcher를 우회하는 도구·플러그인을 차단한다는 증거가 아니다.

주 요청용 일반 SDK 클라이언트는 생성·캐시 재사용 시 agent 설정 및 실제 클라이언트의 주소가 일치하는지 확인한다. 불일치한 새 클라이언트는 닫고, 캐시 클라이언트는 반납한다. 기존 MoA와 Mock 객체의 별도 반환 경로, 프로세스·비 SDK 전송, 연결 후 redirect·proxy 등은 이 검사만으로 보장되지 않는다.

다음 단계: 인증 방식과 실제 소켓 경계를 검증하고, 다른 전송·외부 실행 경로를 추적한다. 사용량을 알 수 없거나 소진된 경우의 정책과 하위 작업 간 원자적 예산 제어는 별도 구현·통합 시험이 필요하다.

타이머가 보내는 프롬프트 캐시 유지 요청은 예약 전에 설정 주소와 클라이언트 주소가 같은 명시적 loopback인지 검사하고, 전송 직전 옵션 적용 후 클라이언트를 다시 검사한다. 외부 주소와 불일치는 전송 전에 거절한다. 이는 주소 메타데이터 기준이며 로컬 프록시의 외부 전달, 소켓·리다이렉트와 다른 도구의 호출을 통제하지 못한다. WSL Python 3.14 격리 환경에서 전용 정책 시험 8개가 통과했다. 캐시 생명주기 시험 102개는 정책 검사를 모의 처리한 별도 회귀 시험이다.
MoA 집계에서 Codex 응답 래퍼를 직접 호출하는 스트리밍 예외 경로에도 보조 클라이언트 주소 검사를 적용했다. 외부 주소 및 래퍼·내부 주소 불일치 거절, 일치하는 Codex 주소의 통과를 합성 클라이언트로 확인했다. 관련 정책 시험 60개와 기존 MoA 회귀 시험 1개가 통과했으며, 이는 실제 계정·사용량·네트워크 검증은 아니다.
보조 호출의 동기·비동기 일반 및 스트리밍 요청은 각 실제 전송과 스트리밍 실패 후 재전송 직전에 클라이언트 경로를 다시 확인한다. 테스트 중 첫 스트리밍 시도 이후 주소가 바뀌면 두 번째 요청이 나가지 않는다. WSL 격리 환경에서 전용·회귀 시험 80개가 통과했으며, 합성 클라이언트 및 로컬 mock 전송을 사용했다. 이 검사는 소켓·프록시·계정 정책을 증명하지 않는다.
보조 호출의 Relay 콜백은 요청 준비 후와 콜백 실행 사이에 클라이언트 주소가 바뀌어도 실제 호출 전에 재검사한다. 동기·비동기·스트리밍 세 경로와 관련 회귀를 WSL 격리 환경에서 시험해 71개가 통과했다. 이는 프로세스 내 주소 메타데이터 검사이며 네트워크 경계 보장은 아니다.
Codex App Server의 대화 압축 요청도 시작 전에 현재 구독 계정과 포함 사용량을 확인하고, 확인 중 중지 신호가 오면 압축을 시작하지 않는다. 합성 App Server의 계정·사용량 거절, 중지 및 기존 세션 회귀 시험 114개가 통과했다. 이는 실제 계정·동시 사용량 예약 검증이 아니다.
자동 백그라운드 검토는 해석된 모델 주소가 명시적 loopback일 때만 자식 에이전트를 생성한다. 사용자가 명시적으로 요청한 검토는 이 자동 검토 제한을 적용하지 않고 다른 모델 경로 정책을 따른다. 관련 합성 테스트 70개가 통과했다. 설정 해석 과정의 통신, 로컬 서비스의 외부 전달, 다른 자율 작업은 별도 검증이 필요하다.
Codex Responses 스트리밍은 실제 SDK 전송과 각 재시도 직전에 에이전트의 공급자·모드·주소와 사용 중인 클라이언트 주소를 다시 검증한다. 합성 클라이언트에서 최초 주소 불일치와 연결 실패 뒤 주소 변경을 전송 전 거절하는 시험 2개가 통과했다. 관련 스트리밍 회귀 시험도 통과했으며, 합성 유료 공급자를 다루는 프로토콜 시험에서는 아델 주소 정책을 격리했다. 실제 인증·포함 사용량·소켓·프록시는 이 검사로 보장되지 않는다.

주 모델·보조 호출에서 사용하는 HTTPX SDK의 허용 경로에 요청별 전송 검사를 추가했다. 허용된 scheme·host·port에 직접 연결하며 환경 및 시스템 프록시와 자동 리다이렉트를 사용하지 않는다. 클라이언트가 리다이렉트를 명시적으로 따라가도 동일한 요청 검사를 거친다. 로컬 `localhost`는 DNS나 hosts 설정을 사용하지 않고 숫자 loopback 주소로 연결한다. Codex의 공식 SDK 경로는 TLS 인증서 확인을 요구하며 모델 목록, Responses 요청 및 압축 경로로 한정한다. HTTPX가 감싼 전송 거절은 다시 보내거나 다른 공급자로 넘기지 않는다. 이 구현은 HTTPX 주·보조 경로와 로컬 Messages 생성에 적용했다. 로컬 서버 자체의 외부 재전송, 별도 프로세스와 도구·플러그인의 독립 요청, 실제 구독 자격과 과금 설정 검증은 남아 있다.

Codex App Server 턴과 대화 압축은 같은 Hermes 루트의 배타적 실행 자리를 사용한다. 자리를 보유한 실행만 계정·포함 사용량을 새로 조회하고 모델 실행을 접수할 수 있다. 서버가 제공한 리셋 시각이 지났으면 해당 관측을 사용하지 않는다. 경쟁 요청은 실행 중으로 안내한다. 이 자리는 해당 호스트의 협력하는 프로세스 사이에서 동시 진입을 제한한다.

요청을 보내기 전에 복구 기록을 디스크에 남기고, 같은 스레드·턴 ID의 종료 알림을 확인해야 자동 해제한다. 전송 유실, 프로세스 종료 또는 종료 알림 없는 중단은 호스트 재시작 후에도 추가 Codex App Server 실행을 보류한다. Gateway 상태에 보류 ID가 표시되며, 공급자 결과를 대조한 운영자의 서명 요청으로 해당 건을 해제할 수 있다. WSL/POSIX의 Hermes App Server 경로에 적용했다. 표준 HTTP SDK의 주·보조 스트림은 위의 별도 구현을 적용한다. 다른 호스트·앱의 구독 사용량, 요청별 토큰 예약, 실제 계정 자격과 추가 과금 설정은 별도 통제 범위다.

### 구독 한도와 예약의 근거 (B03·Q069–070)

| 공급자 | Hermes 코드가 읽는 정보 | 아델의 원격 모델 실행 |
| --- | --- | --- |
| ChatGPT/Codex | App Server의 `account/read`·`account/rateLimits/read`, HTTP의 `wham/usage`에서 개인 플랜, 보고된 창별 사용률과 리셋 시각, 크레딧·한도 도달 정보를 확인한다. | WSL/POSIX 로컬 예약 안에서 각 요청을 판단한다. 어느 창이든 사용률·유효한 리셋 시각이 없거나 소진되면 보류한다. 디스크에 예약을 기록하는 사이 가장 이른 리셋 시각이 지나면 모델 요청을 보내기 전에 예약을 해제한다. 전송 결과가 불확실하면 재시작 후에도 기존 보류를 유지한다. |
| Claude | `agent/account_usage.py`는 OAuth 응답의 5시간·주간 및 모델별 주간 사용률, 초기화 시각, 응답에 포함된 추가 사용액을 표시할 수 있다. | ADE-069-02의 허용 후보에 포함되지 않는다. 표시된 사용량으로 아델 호출을 승인하지 않는다. |
| Gemini | 내장 Google/Solstice 어댑터는 모델 응답에 포함된 토큰 사용량을 처리한다. 이 프로필에는 계정 잔여 구독량을 반환하는 `fetch_account_usage` 구현이 없다. | ADE-069-02의 허용 후보에 포함되지 않는다. 응답 토큰 수로 구독 잔여율이나 다음 초기화 시각을 추정하지 않는다. |

한도 창은 공급자의 관측값이다. 코드에서 확인한 예약 범위는 같은 Hermes 루트의 협력 프로세스이며, 다른 기기·앱의 소비량과 전송 후 공급자 한도 변경은 알 수 없다.

## 검증 기록

2026-12-03: WSL Ubuntu의 격리된 Python 3.12 시험 환경에서 `scripts/run_tests.sh tests/agent/test_adele_model_policy.py`의 12개 사례가 통과했다. 후보 주소·공급자, 설정 원본 보존과 초기화 시 거절된 공급자를 해석하지 않는 동작을 확인한 결과다. 프로젝트의 전체 의존성과 Python 3.14 정식 환경, 나머지 대체 경로·실제 전송·구독 계정에 대한 통합 시험을 대체하지 않는다. Windows 파일시스템에서 전체 bytecode 사전 컴파일이 지연되어 해당 최적화만 중단한 뒤 테스트 러너를 계속 실행했다.

같은 환경에서 주 턴 콜백의 허용·거절 검사와 기존 스트리밍 회귀 테스트를 함께 실행해 32개 사례가 통과했다. 허용된 로컬 스트리밍 콜백은 호출되고 거절된 경로는 일반·스트리밍 콜백에 도달하지 않음을 격리된 모의 호출로 확인했다. 외부 통신이나 실제 자격증명은 사용하지 않았다. 기존 프로세스 공급자 스트리밍 자체의 회귀 시험에서는 정책 검사를 격리해 실행했으며, 해당 공급자가 아델에서 허용된다는 뜻이 아니다.

이후 보조 dispatcher 검사와 기존 자동 공급자 선택 회귀 시험에서 30개 사례가 통과했다. 동기·비동기·스트리밍 유료 주소 거절, 로컬 요청, 동기·비동기 Codex 래퍼의 주소 불일치 거절을 합성 클라이언트로 확인했다. 실제 서비스·구독 및 네트워크 경계 검증은 남아 있다.

주 요청 클라이언트 생성·재사용 검사 및 기존 재사용 회귀 시험은 같은 격리 환경에서 36개 사례가 통과했다. 시험은 합성 클라이언트를 사용했으며 Python 3.14 정식 환경과 실제 구독·소켓 검증은 남아 있다.

Codex App Server 계정 검사와 기존 세션 회귀 시험은 같은 환경에서 94개 사례가 통과했다. API 키·불명 계정과 사용자 지정 공급자를 거절하고, 매 턴 계정을 다시 읽어 중간 변경을 감지하는지 합성 응답으로 확인했다. `account/read` 응답 형식은 로컬 Codex가 생성한 프로토콜 스키마와 대조했으며, 실제 사용자 계정 조회나 모델 호출은 실행하지 않았다.

App Server 사용량 사전 검사와 기존 세션 회귀 시험은 같은 격리 환경에서 105개 사례가 통과했다. 합성 응답의 누락·소진·크레딧 보유 및 검사 도중 중단을 확인했다. 실제 응답의 제공 여부와 최신성, 다른 모델 호출 경로, 추가 과금 설정 및 턴 안팎의 동시성은 이 시험 범위 밖이다.

새·재개 스레드의 공급자 누락·불일치 거절 및 기존 세션 회귀 시험은 같은 환경에서 111개 사례가 통과했다. 공급자 이름은 서버 보고 값일 뿐 실제 네트워크 endpoint나 추가 과금 설정의 증거가 아니다.

## WSL 정식 환경 검증

2026-12-03: 별도 Linux 작업 트리의 커밋 `750057b55f`에서 프로젝트 PM이 고정한 Python 3.14.9와 테스트 환경을 격리 설치했다. Ubuntu에 없는 `libatomic.so.1`은 별도 sysroot에 두고 해당 시험 프로세스에만 `LD_LIBRARY_PATH`로 제공했다. `hermes --version`은 정상 종료했으며, 정책·App Server 세션·클라이언트 재사용 시험 115개가 통과했다. 추가 회귀 시험은 54개 통과, cron 대체 테스트 2개 실패였다. 이 두 테스트는 기존 유료 provider를 가정해 실패했으며, 허용 로컬 경로로 시험을 조정하고 유료 provider 거절 사례를 추가한 뒤 cron 테스트 20개가 통과했다. 이는 CLI 버전 조회 및 한정된 자동 시험이며 실제 로그인·대화·Gateway 통합 시험은 아니다.
