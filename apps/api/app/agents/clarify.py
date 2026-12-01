"""되묻기: 되물을지 정하고, 되물을 문장을 고르고, 답을 받은 다음 턴에 계획 모델이 볼 맥락을 만든다.

되물을지는 코드가 정한다. 되묻기는 연속 1회까지다(반복은 코드가 제한한다).
"""

from typing import Any

from app.agents import faq
from app.agents.guard.rules import check_rules
from app.agents.guard.templates import template_answer
from app.agents.orchestrator import Plan
from app.agents.state import AGENT_INTENTS, EtfEntity, GraphState, Intent

# 되물을 문장은 한 문장이다. 더 길거나 여러 줄이면 설명이 섞였을 수 있어 템플릿을 쓴다.
MAX_QUESTION_CHARS = 150
HISTORY_CHARS = 300
# 코드가 계획 모델이 모르는 정보(데이터에 있는 브랜드 상품, 직전 대화)로 정한 ETF
_RESOLVED_BY_CODE = frozenset({"brand", "context"})


def _last(state: GraphState, role: str) -> dict[str, Any]:
    history = state.get("history") or []
    return next((h for h in reversed(history) if h.get("role") == role), {})


def last_was_clarify(state: GraphState) -> bool:
    """직전 답변이 되묻기였는지(이번 질문은 그 답일 수 있다)."""
    return _last(state, "assistant").get("intent") == Intent.CLARIFY


def should_clarify(
    state: GraphState,
    plan: Plan,
    *,
    intents: list[str],
    entities: list[EtfEntity],
    unknown_etf: bool,
) -> bool:
    """계획이 되묻기를 켰을 때 실제로 되물을지. 아래에 해당하면 되묻지 않고 원래 경로로 간다.

    1. 고정 문구 의도(차단·고위험·추천·범위 밖)와 일반 대화
    2. 직전 답변이 되묻기였다(연속으로 되묻지 않는다)
    3. 코드가 이미 정했다. 계획 모델은 앞 대화와 상품 목록을 보지 못해 확신도가 낮을 수 있다:
       브랜드 상품·데이터에 없는 상품 안내(#73), 직전 ETF나 앞 질문을 잇는 후속 질문
    """
    if not plan.needs_clarification or not any(i in AGENT_INTENTS for i in intents):
        return False
    if last_was_clarify(state):
        return False
    if unknown_etf or any(e.method in _RESOLVED_BY_CODE for e in entities):
        return False
    return not (intents == [Intent.FAQ] and faq.is_followup(state))


def question_text(question: str | None, *, user_text: str, channel: str) -> tuple[str, list[str]]:
    """(되물을 문장, 모델 문장을 쓰지 않은 사유). 사유가 비어 있으면 모델이 쓴 문장이다.

    모델 문장은 가드 규칙(금지 표현·순위·개인정보·근거 없는 수치)을 통과할 때만 쓴다.
    조회 전이라 근거가 없으므로 단위가 붙은 수치는 질문에 나온 조건만 쓸 수 있다.
    """
    text = (question or "").strip()
    if not text:
        reasons = ["note:clarify_empty"]
    elif len(text) > MAX_QUESTION_CHARS or "\n" in text:
        reasons = ["note:clarify_too_long"]
    else:
        reasons = check_rules(
            text,
            included_disclaimers=[],
            required_disclaimers=[],
            evidence=[],
            question=user_text,
        )
    return (template_answer("clarify", channel), reasons) if reasons else (text, [])


def reply_hint(state: GraphState) -> str:
    """직전 답변이 되묻기였으면 계획 모델에 줄 맥락(저장된 마스킹본). 아니면 빈 문자열.

    답('KODEX 200이요')만 보내면 무엇을 물었는지 알 수 없다. 다른 턴의 계획 입력은 바뀌지 않는다.
    """
    if not last_was_clarify(state):
        return ""
    asked = str(_last(state, "user").get("content", ""))[:HISTORY_CHARS]
    clarify = str(_last(state, "assistant").get("content", ""))[:HISTORY_CHARS]
    return (
        f"[직전 질문] {asked}\n[되물은 문장] {clarify}\n"
        "[지시] 아래 질문이 되물은 문장에 대한 답이면 직전 질문과 합쳐 계획하고, "
        "새 질문이면 아래 질문만 보고 계획하라."
    )
