# prompts

에이전트·가드 프롬프트와 규칙을 버전 관리하는 곳. 코드 변경 없이 문구를 고칠 수 있다. 파일은 처음 쓸 때 읽어 프로세스가 끝날 때까지 캐시하므로 바꾼 뒤에는 API를 재시작해야 하며, 로컬 compose는 파일 변경을 감지해 자동으로 재시작한다(재시작하면 메모리 캐시도 비워진다). 이미지로 배포한 환경은 다시 빌드해야 반영된다.

| 경로 | 쓰는 곳 | 설명 |
| --- | --- | --- |
| `system/classifier.md` | 오케스트레이터(P1-AG-02) | 계획 JSON 지시(의도·도구·답하지 않을 부분 `refuse`·확신도, docs/interface.md). 모델은 `PLAN_MODEL` |
| `system/answer_{beginner,intermediate,expert}.md` | 답변 합성(P1-AG-06) | 설명 수준별 역할·구성·분량·형식 예시 |
| `system/answer_rules.md` | 답변 합성 | 입력 자료([ETF 데이터]·[공시]·[근거 N]) 설명, 작성 순서, 공통 규칙. 수준별 파일 뒤에 붙는다 |
| `system/general.md` | 일반 대화(로컬 전용) | 근거 없는 자유 답변 |
| `guard/rules.yaml` | 가드 ①(P1-AG-06) | 금칙 표현 정규식, 근거 수치 검사 설정, 개인정보 검사 켜기 |
| `guard/disclaimers.yaml` | 합성(가드 ①이 결과를 검사) | 의도별 필수 고지 |
| `guard/judge.md` | 가드 ② | 검증 모델 JSON 판정 지시 |
| `templates/high_risk/*.md` | 가드 ③ | 고위험 의도 고정 답변. 준법감시 검토 전 초안(화면에는 표시하지 않음) |
| `templates/*.md` | 그래프·채팅 서비스 | 추천(거절·비교 기준 안내)·범위 밖·차단·안전 답변 |
| `templates/refusals.yaml` | 답변 합성 | 섞인 질문에서 답하지 않은 부분(`refuse`)에 붙이는 거절 문장 |
| `templates/clarify.md` | 그래프 되묻기(`agents/clarify.py`) | 계획 모델이 쓴 되물을 문장이 비었거나 가드 규칙에 걸렸을 때 대신 쓰는 문구 |
| `templates/pii_blocked.md` | 그래프 전처리(P1-AG-06) | 개인정보가 든 질문 안내. 분류 LLM·임베딩 호출 전에 답한다 |
| `templates/timeout.md` | 채팅 서비스 | 답변 전체가 `ANSWER_TIMEOUT_SECONDS`를 넘었을 때의 안내("잠시 후 다시"). LLM 생성 없이 쓴다 |

템플릿의 `{inquiry_channel}`은 설정값 `INQUIRY_CHANNEL`로 바뀐다.