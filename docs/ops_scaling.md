# 운영 확장 계획

지금 배포 구성과 그 이유, 사용자가 늘면 무엇을 바꿀지 정리합니다(멘토 피드백, 개인 포크 12-08). Azure 자원은 바꾸지 않았고, 코드는 LLM 타임아웃만 바꿨습니다. 배포 구성의 원본은 [infra/azure/README.md](../infra/azure/README.md), 결정은 [decisions.md](decisions.md) D9와 1장 마지막 행입니다.

## 1. 요약

지금은 API 복제본 1개(최소 = 최대 = 1), 예비 모델 없음(`FALLBACK_PROVIDER=none`), API는 Korea Central이고 DB는 Japan East입니다. 발표·평가 규모(하루 상한 200건)에는 이것으로 충분했고, 11-21 리허설의 응답 시간은 p90 6.25초(목표 10초)였습니다. 사용자가 늘면 다음 순서로 바꿉니다. ① 프로세스 메모리에 있는 것(답변 캐시, 익명 토큰 발급 IP 상한)을 Redis 같은 공유 저장소로 옮기고 복제본을 늘립니다. ② LLM 호출과 답변 전체에 타임아웃을 두어, Azure OpenAI가 느리거나 멈추면 안내 문구로 빨리 끝냅니다(이 PR에서 반영: 호출 1건 15초, 답변 전체 30초). ③ 다른 공급자나 다른 지역의 Azure OpenAI를 예비 모델로 둡니다. ④ 다른 지역에 API를 하나 더 배포해 예비로 둡니다. ⑤ DB를 API와 같은 지역으로 옮깁니다.

## 2. 지금 구성과 이유

| 항목 | 지금 | 이유(기록) |
| --- | --- | --- |
| API 복제본 | 1개 고정(`minReplicas: 1`, `maxReplicas: 1`), 0.5 vCPU / 1Gi | 캐시가 프로세스 메모리에 있어 여러 개면 캐시 삭제가 전파되지 않음. 최소 1이라 콜드 스타트 없음(11-27 확인) |
| 예비 모델 | 없음(`FALLBACK_PROVIDER=none`) | 크레딧 범위 안의 무료 예비 체인은 필수가 아니고 공수가 커서 하지 않음(D14) |
| API 지역 | Korea Central | D9 |
| DB 지역 | Japan East(B1ms) | 우리 구독에서 koreacentral B1ms 생성이 `SkuNotAvailable`로 거부됨(영역 1·2·3 모두). Japan East는 한 번에 생성됨. SKU(B1ms, 무료 계정 12개월 무료 범위)는 그대로 둠(D9, 채팅방 11-20 Cloud Engineer 제안·반대 없음) |
| 하루 질문 상한 | 서비스 전체 200건(DB) | D13. 재시작·복제본 증가에도 유지됨 |
| 사용자별 분당 상한 | 토큰별 60초 10건(DB) | 개인 포크 12-02. 복제본이 늘어도 그대로 맞음 |
| 익명 토큰 발급 상한 | IP별 1시간 30개(메모리) | IP를 DB에 남기지 않으려고 메모리로 셈. 복제본마다 따로 셈 |

## 3. 사용자가 늘면 바꿀 것

1. **복제본 증가 + 공유 저장소.** `maxReplicas`를 늘리기 전에 프로세스 메모리에 있는 것을 공유 저장소(Azure Cache for Redis 등)로 옮깁니다. 답변 캐시(`app/cache`: ETF 마스터·시세·FAQ 답변)는 함수 시그니처를 그대로 두고 구현만 바꾸면 됩니다(모듈 주석). 익명 토큰 발급 IP 상한도 Redis의 TTL 키로 세면 복제본을 늘려도 상한이 그대로 맞고, IP를 DB에 남기지 않는다는 조건도 지킵니다. 하루 상한과 사용자별 분당 상한은 이미 DB에 있어 바꿀 것이 없습니다. 운영 화면 업로드 원본은 컨테이너 디스크에 있으므로 Blob 저장소(`STORAGE_PROVIDER`)로 옮겨야 합니다.
2. **LLM 타임아웃(이 PR).** 아래 5장. 값은 설정으로 바꿀 수 있습니다.
3. **예비 공급자.** 아래 6장. 설정만으로 켤 수 있지만, 생성·검증이 같은 예비 모델로 가는 한계가 있어 그 부분은 코드 변경이 필요합니다.
4. **다른 지역 예비 배포.** 같은 이미지를 다른 지역(예: Japan East, DB와 같은 지역)의 Container Apps에 하나 더 배포하고, 웹 앞단(Cloudflare)이나 Azure Front Door에서 상태 확인(`/health`)으로 넘깁니다. Azure OpenAI도 그 지역에 배포를 하나 두면 지역 장애 때 모델까지 함께 넘어갑니다. 지금 DB는 하나라 DB 지역 장애는 이것으로 막지 못합니다(읽기 복제본 또는 지역 간 복원은 다음 단계).
5. **DB를 API와 같은 지역으로.** 질문마다 DB 왕복(하루 상한 확인, 사용자별 상한, 대화·질문 저장, ETF 조회, 문서 검색, 답변 저장, 트레이스)이 지역 간 지연을 더합니다. 구독에서 koreacentral B1ms가 거부되므로, 옮길 때는 다른 SKU(Burstable 다른 크기 등)나 다른 구독에서 koreacentral 생성을 다시 시도하거나, 반대로 API를 Japan East로 옮겨 맞춥니다. 덤프·복원(`pg_dump`/`pg_restore`) 뒤 `DATABASE_URL`만 바꾸면 되고 코드는 바뀌지 않습니다. 개인정보 차단·마스킹 뒤 저장이라 국외 저장 위험은 작다고 봤지만(D9), 실제 서비스는 국내 리전에 둡니다([rfp_scope.md](rfp_scope.md)).

## 4. DB 왕복이 응답 시간에서 차지하는 비중

11-21 리허설(손 테스트 12문항, LLM이 답을 쓴 10문항 평균, [infra/azure/README.md](../infra/azure/README.md) "11-21 리허설 결과") 기준입니다.

| 단계 | 평균 | DB만인가 |
| --- | --- | --- |
| 준비(상한 확인, 대화·질문 저장) | 0.25초 | 예. DB(Japan East) 왕복 |
| 질문 유형 파악 | 1.4초 | 아니오. 문서 검색(임베딩 + DB)이 의도 분류와 동시에 돌아 DB 시간만 나오지 않음 |
| ETF 조회 | 0.1~0.2초 | 대부분 DB 조회 |
| 생성 | 2.2초 | 아니오(LLM) |
| 검증 | 1.5초 | 아니오(LLM) |

- 단계 평균 합 약 5.5초 중 준비(DB 왕복)가 약 5%, ETF 조회를 더해도 약 6~8%입니다. 응답 시간의 대부분은 LLM 호출(질문 유형 파악·생성·검증)입니다.
- **기록 없음:** Korea Central ↔ Japan East 왕복 시간(ms), 문서 검색 중 DB 부분, 답변 저장·트레이스 기록 시간(단계 표에 없음. 이 저장은 토큰을 보내기 전에 끝나므로 사용자가 기다리는 시간에는 들어감). 그래서 DB를 같은 지역으로 옮겼을 때 줄어드는 시간은 아직 말할 수 없습니다.

**지금 볼 수 있는 것.** 트레이스의 `stage_timings`에서 DB만인 단계는 `prepare`뿐입니다. 운영 API로 최근 200건의 `prepare` p50·p90을 볼 수 있습니다(운영 토큰은 `read -rs ADMIN_TOKEN`으로 넣어 셸 기록에 남기지 않습니다).

```bash
curl -s -H "X-Admin-Token: $ADMIN_TOKEN" "$API/admin/traces?limit=200" | python3 -c '
import json, statistics, sys
ms = sorted(s["ms"] for t in json.load(sys.stdin)["items"] for s in t["stage_timings"] if s["stage"] == "prepare")
if len(ms) > 1:
    print(f"n={len(ms)} p50={statistics.median(ms)}ms p90={statistics.quantiles(ms, n=10)[8]:.0f}ms")'
```

**다음 단계(이 PR에서 하지 않음).** DB 단계 전체 합계는 지금 트레이스로 만들 수 없습니다. 단계 이름이 화면 알림 단위라 DB 시간이 LLM 단계 안에 섞여 있기 때문입니다. 합계를 보려면 ① SQLAlchemy 엔진의 `before_cursor_execute`/`after_cursor_execute` 이벤트로 요청별 DB 시간을 모으고(요청 id는 contextvar로 연결) ② 그래프 뒤의 답변 저장·트레이스 기록도 재서 ③ 트레이스에 `db_ms`로 남기고 ④ 운영 화면에 p50·p90을 보여 줍니다. 계측 코드·트레이스 형식·운영 화면이 함께 바뀌어 이 PR 범위보다 큽니다.

## 5. LLM 타임아웃

| 설정 | 기본값 | 넘으면 |
| --- | --- | --- |
| `LLM_TIMEOUT_SECONDS` | 15초(이전 60초) | LLM 호출 1건 실패로 봄. SDK 재시도까지 합친 시간을 LLM 라우터가 끊음. 분류는 키워드 규칙으로, 개념 답변 생성은 실패로, 조회 답변은 설명 문장 없이 표로, 검증은 판정 불가 → 안전 답변("지금은 이 질문에 정확하고 안전한 답변을 드리기 어렵습니다") |
| `ANSWER_TIMEOUT_SECONDS` | 30초(이전 120초 고정) | 답변 작업을 멈추고 LLM 생성 없이 고정 문구 [`prompts/templates/timeout.md`](../prompts/templates/timeout.md)("지금은 답변을 만드는 데 시간이 오래 걸려 작성을 멈췄습니다. 잠시 후 같은 질문을 다시 보내 주세요.")로 끝냄. 판정 `timeout`, 사유 `error:answer_timeout`(운영 화면 판정 필터에 추가) |
| `EMBEDDING_TIMEOUT_SECONDS` | 60초(새로 둠, 이전에는 `LLM_TIMEOUT_SECONDS`를 같이 씀) | 문서 적재 작업이 여러 조각을 한 번에 보내므로 LLM보다 길게 둠. 채팅 중 질문 임베딩은 답변 전체 상한에 함께 걸림 |

- 값의 근거: 11-21 실측에서 가장 긴 단계가 4.8초(생성 + 재작성), 가장 긴 답변이 9.6초입니다. 호출 1건은 그 약 3배, 답변 전체도 약 3배로 잡았습니다. 재계획과 재작성이 겹쳐도(약 13초) 30초 안에 들어오고, Container Apps 요청 상한 240초보다 훨씬 짧습니다.
- 이전에는 Azure OpenAI가 응답하지 않으면 호출 1건이 60초 × 2회(SDK 재시도)까지 기다릴 수 있었고, 답변 전체 상한 120초에 닿아야 일반 안전 답변(판정 `error`)으로 끝났습니다. 화면에는 그동안 "답변을 작성하는 중" 같은 단계 알림만 보였습니다.
- 배포에는 아직 반영되지 않았습니다(다음 릴리스 이미지부터). 기본값을 쓰므로 환경변수를 새로 넣을 필요는 없습니다.

## 6. 예비 공급자(`FALLBACK_PROVIDER`)

**지금 코드의 동작**([`apps/api/app/llm/router.py`](../apps/api/app/llm/router.py)):

- `none`(배포값): 1순위 호출이 실패하거나 시간을 넘으면 바로 실패로 처리하고, 위 5장처럼 단계별로 규칙·표·안전 답변으로 대체합니다.
- `openai_compat`: 1순위가 실패하면 **`FALLBACK_ALLOWED_INTENTS`(기본 `faq`)에 든 의도의 호출만** 다른 OpenAI 호환 엔드포인트로 다시 보냅니다. 의도를 밝히지 않은 호출(질문 유형 파악)은 보내지 않고, 여러 의도가 섞인 질문은 모두 허용돼야 보냅니다. 예비 호출은 자기 모델(`FALLBACK_MODEL`)을 쓰고, gpt-5 계열 형식(`max_completion_tokens`, 온도 생략)으로 부르며, `LLM_TIMEOUT_SECONDS`를 따로 받습니다. 예비로 답했으면 트레이스에 `fallback_used`가 남습니다.
- 임베딩에는 예비가 없습니다. 임베딩이 실패하면 문서 검색만 실패로 처리됩니다.
- 개인정보 차단은 전처리에서 모든 LLM 호출 전에 하므로 예비 호출에도 그대로 적용됩니다.

**설정 예시: OpenAI API를 예비로**(값은 예시, 키는 쓰지 않음)

```bash
FALLBACK_PROVIDER=openai_compat
FALLBACK_BASE_URL=https://api.openai.com/v1
FALLBACK_MODEL=gpt-5.4-nano          # 로컬 기본 모델과 같은 계열. 바꿔도 됨
FALLBACK_REASONING_EFFORT=none       # gpt-5.1 이후는 none이 가장 빠름(gpt-5는 minimal)
FALLBACK_ALLOWED_INTENTS=faq         # 개념 질문만. 넓히려면 faq,etf_info 처럼 쉼표로
# FALLBACK_API_KEY는 파일에 쓰지 않는다. Key Vault에 넣고 secretref로 연결한다:
#   KV_NAME=<Key Vault 이름> scripts/set-secret.sh FALLBACK_API_KEY
#   containerapp-api.example.yaml의 secrets에 {name: fallback-api-key, keyVaultUrl: .../secrets/FALLBACK-API-KEY, identity: ...}
#   env에 {name: FALLBACK_API_KEY, secretRef: fallback-api-key}
```

다른 지역의 Azure OpenAI를 예비로 둘 때는 `FALLBACK_BASE_URL=https://<다른 리소스>.openai.azure.com/openai/v1/`, `FALLBACK_MODEL=<배포 이름>`으로 바꾸면 됩니다.

**켜기 전에 볼 것(한계)**

- **원칙 4(검증 모델 ≠ 생성 모델)를 어길 수 있습니다.** Azure OpenAI 리소스 전체가 멈추면 생성 호출과 검증 호출이 둘 다 예비로 가서, 같은 예비 모델이 답을 쓰고 검증합니다. 예비 검증 모델을 따로 두거나, 생성이 예비로 갔으면 검증은 예비로 보내지 않는 코드 변경이 필요합니다(다음 단계).
- OpenAI API는 국외 엔드포인트입니다. 질문 원문(개인정보 차단 뒤)이 나갑니다.
- 예비 모델은 평가셋으로 돌려 본 적이 없습니다. 켜기 전에 개발용 평가셋으로 정확도·차단을 확인합니다.
- 크레딧 밖 유료 결제가 생깁니다(D2는 크레딧 범위 안만 허용).
