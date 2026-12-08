"""1순위 LLM → 폴백 라우터. # P1-AG-06

- FALLBACK_PROVIDER=none: 1순위가 실패하면 LLMUnavailableError → 그래프가 안전 답변을 낸다.
- FALLBACK_PROVIDER=openai_compat: FALLBACK_ALLOWED_INTENTS에 든 의도만 다른 OpenAI 호환 엔드포인트
  (FALLBACK_BASE_URL·FALLBACK_MODEL)로 다시 호출한다(예: 자체 호스팅 sLLM 장애 시 FAQ만 Azure OpenAI로).
- 의도를 밝히지 않은 호출(의도 분류 등)은 폴백으로 보내지 않는다. 어떤 질문인지 모르는 채로
  질문 원문을 다른 엔드포인트에 보내면 허용 의도 제한이 무의미해진다. 복수 의도는 'a+b'로 받고
  모두 허용돼야 한다.
- 호출 1건의 상한(LLM_TIMEOUT_SECONDS)을 여기서 건다. SDK의 요청별 타임아웃은 재시도마다 새로
  시작하므로, 재시도까지 합친 시간을 공급자와 상관없이 끊는다. 넘으면 실패(LLMError)와 같게
  다룬다: 허용 의도면 폴백으로, 아니면 LLMUnavailableError. 폴백 호출도 같은 상한을 따로 받는다.
"""

import asyncio

from app.llm.base import ChatMessage, LLMClient, LLMError, LLMResponse, LLMUnavailableError
from app.logging import get_logger
from app.settings import FallbackProvider, Settings

log = get_logger(__name__)


def build_fallback(settings: Settings) -> LLMClient | None:
    if settings.fallback_provider is FallbackProvider.OPENAI_COMPAT:
        if not settings.fallback_base_url or not settings.fallback_model:
            raise ValueError(
                "FALLBACK_PROVIDER=openai_compat이면 FALLBACK_BASE_URL과 FALLBACK_MODEL이 필요합니다"
            )
        from app.llm.openai_compat import OpenAICompatLLM

        key = settings.fallback_api_key
        effort = settings.fallback_reasoning_effort
        return OpenAICompatLLM(
            base_url=settings.fallback_base_url,
            api_key=key.get_secret_value() if key else None,
            model=settings.fallback_model,
            timeout=settings.llm_timeout_seconds,
            default_max_tokens=settings.llm_max_tokens,
            default_temperature=settings.llm_temperature,
            max_tokens_param="max_completion_tokens",
            omit_temperature=True,
            reasoning_effort=None if effort == "off" else effort,
        )
    return None


class LLMRouter(LLMClient):
    def __init__(
        self,
        primary: LLMClient,
        fallback: LLMClient | None,
        allowed_intents: list[str],
        *,
        timeout: float | None = None,
    ) -> None:
        self.primary = primary
        self.fallback = fallback
        self.allowed_intents = set(allowed_intents)
        self.model = primary.model
        self.timeout = timeout  # None이면 상한 없음(SDK 타임아웃만)

    def _may_fall_back(self, intent: str | None) -> bool:
        if self.fallback is None or not intent:
            return False
        return all(i in self.allowed_intents for i in intent.split("+"))

    async def _call(
        self, client: LLMClient, messages: list[ChatMessage], kwargs: dict, *, which: str
    ) -> LLMResponse:
        try:
            async with asyncio.timeout(self.timeout):
                return await client.complete(messages, **kwargs)
        except TimeoutError as e:
            # 질의 원문 없이 단계 라벨과 상한만 남긴다
            log.warning("llm_call_timeout", task=kwargs["task"], which=which, seconds=self.timeout)
            raise LLMError(f"LLM 호출 시간 초과({self.timeout}초)") from e

    async def complete(
        self,
        messages: list[ChatMessage],
        *,
        task: str = "generate",
        intent: str | None = None,
        model: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        json_mode: bool = False,
    ) -> LLMResponse:
        kwargs = {
            "task": task,
            "intent": intent,
            "model": model,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "json_mode": json_mode,
        }
        try:
            return await self._call(self.primary, messages, kwargs, which="primary")
        except LLMError as e:
            if not self._may_fall_back(intent):
                raise LLMUnavailableError(str(e)) from e
            # 폴백은 자기 모델을 쓴다(1순위용 모델 이름·judge 모델 이름을 넘기지 않는다).
            try:
                resp = await self._call(
                    self.fallback, messages, {**kwargs, "model": None}, which="fallback"
                )
            except LLMError as fe:
                raise LLMUnavailableError(str(fe)) from fe
            resp.fallback_used = True
            return resp
