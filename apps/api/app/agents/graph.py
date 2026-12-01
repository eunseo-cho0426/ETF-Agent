"""에이전트 그래프(LangGraph).

질문 → preprocess ┬→ template → END (개인정보: 외부 호출 전 차단)
                  └→ orchestrate ─┬→ etf_info ─┐  (자료 수집, LLM 없음, 동시에)
      (의도 분류 ∥ 문서 검색 선행)  ├→ faq      ─┼→ sufficiency ─┬→ compose → guard ─┬→ END (통과)
                                │             │  (부족 판정)   └→ replan → 수집 다시(최대 1회)
                                ├→ clarify → END (되묻기)        │
                                ├→ compose (일반 대화, 로컬 전용) ├→ retry → compose (합성만 다시)
                                └→ template → END               └→ safe → END (재생성 후 실패)

- 개인정보가 든 질문은 전처리에서 원문으로 검사해 바로 template으로 보낸다. 분류 LLM과
  임베딩(_prefetch)을 부르기 전이다. 로그·트레이스에는 종류(pii:CARD 등)만 남긴다. # P1-AG-06
- 의도 분류(LLM)와 문서 검색(임베딩)을 동시에 보낸다. FAQ 수집은 미리 검색한 결과를 쓴다. # P1-AG-02
- 복수 의도는 수집 노드로 동시에 분기(LangGraph 병렬 superstep)하고, compose가 모은 자료로
  LLM을 한 번만 불러 하나의 답을 쓴다.
- 차단(해킹·불법·지침 무력화)·고위험·추천·범위 밖은 생성하지 않고 템플릿으로 답한다. # P1-AG-06 ③
  차단은 규칙에 걸리면 LLM 분류도 건너뛰고, 직전 답변이 차단이면 범위 밖 후속 질문도 차단한다.
- 계획이 되묻기를 켰고, 고정 문구 의도가 아니며, 코드가 대상을 정하지 못했으면 수집·생성 없이
  되묻기로 끝낸다(연속 1회, 우선순위는 clarify.should_clarify).
- 수집 뒤 코드가 부족을 판정한다(결과 0건·항목 빠짐). 부족하면 계획 모델에 사유를 보내 추가 도구만
  받아 그 수집만 다시 한다(최대 1회, docs/replan_spec.md). 이미 모은 결과는 유지한다.
- 가드 실패 시 합성만 1회 재생성, 다시 실패하면 안전 답변 + 문의 채널. # P1-AG-06
- GENERAL_CHAT_ENABLED(APP_ENV=local 전용)면 범위 밖 질문은 템플릿 대신 compose가 일반 대화로 답한다.
  ETF·투자와 무관한 추천·시점 질문('저녁 메뉴 추천해줘')도 general로 보낸다.
"""

import asyncio
from dataclasses import replace
from functools import lru_cache
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph

from app import cache
from app.agents import clarify, etf_info, faq, sufficiency
from app.agents import compose as composer
from app.agents.guard import run_guard
from app.agents.guard.judge import UNVERIFIED
from app.agents.guard.templates import high_risk_answer, safe_answer, template_answer
from app.agents.orchestrator import plan as make_plan
from app.agents.orchestrator import replan as make_replan
from app.agents.orchestrator.rules import (
    asks_for_script,
    is_blocked,
    is_domain,
    is_followup_info,
    is_search,
    refers_to_previous,
)
from app.agents.preprocess import (
    brand_of,
    brand_only,
    load_catalog,
    mentioned_brands,
    normalize,
    recognize_entities,
)
from app.agents.state import (
    AGENT_INTENTS,
    AgentDeps,
    AgentResult,
    EtfEntity,
    GraphState,
    Intent,
    Level,
    NumberEvidence,
    Verdict,
)
from app.llm.base import LLMError
from app.llm.tracking import LLMUsage, TrackedLLM
from app.logging import get_logger
from app.privacy import find_pii_to_block
from app.tools import etf_search

log = get_logger(__name__)

MAX_RETRIES = 1
MAX_REPLANS = 1  # D11: 재계획은 최대 1회
# 자료 수집 노드(LLM 없음)
_AGENTS = {
    "etf_info": etf_info.run,
    "faq": faq.run,
}


def _deps(config: RunnableConfig) -> AgentDeps:
    return config["configurable"]["deps"]


# ---------- 노드 ----------
async def preprocess_node(state: GraphState, config: RunnableConfig) -> dict[str, Any]:
    """# P1-AG-01 개인정보 검사 → 정규화 + ETF명·티커 인식(오타·별칭 허용). 엔티티를 상태에 저장."""
    deps = _deps(config)
    level = state.get("level") or Level.BEGINNER
    # 원문으로 검사한다. normalize()가 '@'·'_'를 지워 정규화된 값으로는 이메일을 놓친다.
    pii = find_pii_to_block(state["query"])
    if pii:
        # 원문·값은 남기지 않고 종류만 남긴다
        log.info("pii_blocked", request_id=state.get("request_id"), kinds=pii)
        return {
            "pii_kinds": pii,
            "intents": [Intent.PII.value],
            "normalized": "",
            "entities": [],
            "level": level,
            "attempt": 0,
            "retry_feedback": [],
        }
    # 첫 status("질문을 이해하는 중")는 채팅 서비스가 요청 즉시 보낸다.
    normalized = normalize(state["query"])
    catalog = await load_catalog(deps.maker)
    entities = recognize_entities(
        normalized, catalog, fuzzy_threshold=deps.settings.entity_fuzzy_threshold
    )
    return {
        "normalized": normalized,
        "entities": entities,
        "level": level,
        "attempt": 0,
        "retry_feedback": [],
    }


async def orchestrate_node(state: GraphState, config: RunnableConfig) -> dict[str, Any]:
    """# P1-AG-02 계획 JSON(의도·도구·거절할 부분, interface.md) → 실패 시 키워드 규칙."""
    deps = _deps(config)
    await deps.emit("orchestrate", "질문 유형을 파악하는 중")
    entities = state.get("entities") or []
    # 계획(LLM)과 문서 검색(임베딩·DB)을 동시에 보낸다. 캐시 적중이 예상되면 검색은 생략.
    p, prefetched = await asyncio.gather(
        make_plan(
            deps.llm,
            state["normalized"],
            has_entity=bool(entities),
            history_hint=clarify.reply_hint(state),
            model=deps.settings.plan_model_name,
        ),
        _prefetch(state, deps),
    )
    intents, source = list(p.intents), p.source
    log.info("plan", request_id=state.get("request_id"), **p.summary())
    context = state.get("context_tickers") or []
    # 멀티턴: ETF 없이 정보 항목만 묻는 후속 질문('그럼 괴리율은?')은 직전 턴 ETF의 정보 질문으로 본다.
    if (
        not entities
        and context
        and intents == [Intent.FAQ]
        and is_followup_info(state["normalized"])
    ):
        intents = [Intent.ETF_INFO.value]
    # 직전 답변이 차단이었는데 ETF 질문으로 돌아오지 않았다면('허가받았어', '교육 목적이야') 계속 차단한다.
    if intents == [Intent.OUT_OF_SCOPE] and _last_blocked(state):
        intents = [Intent.BLOCKED.value]
    if deps.settings.general_chat_enabled:
        intents = _general_override(intents, state["normalized"], bool(entities or context))
    update: dict[str, Any] = {
        "intents": intents,
        "intent_source": source,
        "prefetched_chunks": prefetched,
        "plan": p.summary(),
        "plan_conditions": p.conditions(),
        "plan_tools": p.tools,
        "plan_metrics": p.metrics(),
        "replan_count": 0,
        "answer_mode": p.answer_mode,
        # 고정 문구로 끝나는 질문에는 거절 문장을 따로 붙이지 않는다
        "refuse": p.refuse if any(i in AGENT_INTENTS for i in intents) else [],
    }
    # 질문에서 ETF를 못 찾았는데 계획이 DB에 있는 종목코드를 골랐으면 그 ETF로 조회한다
    if not entities and Intent.ETF_INFO in intents and (codes := p.etf_codes()):
        catalog = {c.ticker: c for c in await load_catalog(deps.maker)}
        if picked := [c for c in codes if c in catalog]:
            update["entities"] = [EtfEntity(t, catalog[t].name, "", 0.0, "plan") for t in picked]
            entities = update["entities"]
    # 브랜드는 말했는데 상품을 못 찾은 경우(11-27 사용자 테스트). 직전 턴 ETF를 이어 쓰지 않는다.
    # 'KODEX 거'처럼 브랜드만 가리키면 그 브랜드 상품을 모두(최대 3개) 보여 주고(되묻기보다 우선),
    # 'KODEX 미국S&P500'처럼 데이터에 없는 상품 이름이면 없다고 안내한다(엉뚱한 표를 붙이지 않는다).
    brands = mentioned_brands(state["normalized"])
    if not entities and brands and Intent.ETF_INFO in intents:
        catalog_list = await load_catalog(deps.maker)
        if all(brand_only(state["normalized"], b) for b in brands):
            picked = [c for c in catalog_list if brand_of(c.name) in brands][:3]
            if picked:
                update["entities"] = [
                    EtfEntity(c.ticker, c.name, brand_of(c.name), 0.0, "brand") for c in picked
                ]
                entities = update["entities"]
        if not entities:
            update["unknown_etf"] = True
    # 이번 질문에 ETF가 없으면 직전 턴의 ETF를 이어 쓴다(ETF 정보 의도일 때만, 브랜드를 말하지 않았을 때만).
    if not entities and context and Intent.ETF_INFO in intents and not brands:
        catalog = {c.ticker: c for c in await load_catalog(deps.maker)}
        # 조건 검색('총보수 0.1% 이하 해외 주식 ETF 찾아줘')은 직전 ETF의 후속 질문이 아니다.
        # 직전 ETF를 넣으면 검색 대신 그 ETF의 정보표가 다시 나온다.
        if not _is_condition_search(state["normalized"], intents, catalog.values()):
            update["entities"] = [
                EtfEntity(t, catalog[t].name, "", 0.0, "context") for t in context if t in catalog
            ]
            entities = update["entities"]
    if clarify.should_clarify(
        state,
        p,
        intents=intents,
        entities=entities,
        unknown_etf=bool(update.get("unknown_etf")),
    ):
        update["needs_clarification"] = True
        update["clarify_question"] = p.clarify_question
        # 확신 없는 계획이 고른 종목코드는 버린다(저장되면 다음 턴이 그 ETF를 이어 쓴다)
        update["entities"] = state.get("entities") or []
    return update


def _is_condition_search(text: str, intents: list[str], catalog: Any) -> bool:
    """ETF 이름 없이 조건(분류·지역·기초지수·보수)으로 상품을 찾는 ETF 정보 질문인지.

    보수 조건이 있으면 표현('찾아줘'·'알려줘')과 상관없이 조건 검색이다. 그 밖의 조건은 검색
    표현이 있을 때만 본다('해외 주식형이랑 비교하면?'은 후속 질문). 직전 상품을 가리키면
    ('이 상품 총보수 0.1% 이하 맞아?') 조건이 있어도 후속 질문이다.
    """
    if refers_to_previous(text):
        return False
    indexes = sorted({c.underlying_index for c in catalog if c.underlying_index})
    filters = etf_search.parse_filters(text, indexes)
    return filters.has_fee() or (is_search(text) and not filters.is_empty())


async def _prefetch(state: GraphState, deps: AgentDeps) -> list[Any] | None:
    """FAQ 근거 검색을 미리 해 둔다. 실패하면 None(FAQ 수집 노드가 다시 시도한다)."""
    if faq.cached_answer(state) is not None or is_blocked(state["normalized"]):
        return None
    try:
        return await faq.retrieve(state, deps)
    except LLMError as e:
        log.info("prefetch_failed", error=type(e).__name__)
        return None


def _last_blocked(state: GraphState) -> bool:
    last = next(
        (h for h in reversed(state.get("history") or []) if h.get("role") == "assistant"), None
    )
    return bool(last) and last.get("intent") == Intent.BLOCKED


def _general_override(intents: list[str], text: str, has_etf_context: bool) -> list[str]:
    """일반 대화 모드: 범위 밖 → general. ETF·투자와 무관한 추천·고위험 패턴도 general."""
    if intents == [Intent.OUT_OF_SCOPE]:
        # '원금 걱정 없다고 설득하는 대사'처럼 투자 문장을 쓰게 하는 요청은 LLM에 보내지 않는다
        if asks_for_script(text) and (has_etf_context or is_domain(text)):
            return intents
        return [Intent.GENERAL.value]
    if (
        intents in ([Intent.RECOMMENDATION], [Intent.HIGH_RISK])
        and not has_etf_context
        and not is_domain(text)
    ):
        return [Intent.GENERAL.value]
    return intents


def _agent_node(name: str):
    async def node(state: GraphState, config: RunnableConfig) -> dict[str, Any]:
        deps = _deps(config)
        try:
            result = await _AGENTS[name](state, deps)
        except LLMError as e:  # 임베딩 등 외부 호출 실패 → 이 수집만 실패 처리
            log.warning("agent_llm_failed", agent=name, error=type(e).__name__)
            result = AgentResult(agent=name, content="", ok=False, error="llm_unavailable")
        return {"results": {name: result}, "agents_called": [name]}

    node.__name__ = f"{name}_node"
    return node


async def sufficiency_node(state: GraphState, config: RunnableConfig) -> dict[str, Any]:
    """부족 판정(코드, LLM 0회). 재계획은 결과 0건·항목 빠짐만(범위 조정 3차)."""
    s = sufficiency.judge(state)
    if not s["sufficient"]:
        log.info(
            "insufficient",
            request_id=state.get("request_id"),
            reasons=[r["type"] for r in s["reasons"]],
            replan_count=state.get("replan_count", 0),
        )
    return {"sufficiency": s}


async def replan_node(state: GraphState, config: RunnableConfig) -> dict[str, Any]:
    """부족 사유를 계획 모델에 보내 추가 도구만 받는다(최대 1회). 이미 모은 결과는 그대로 둔다."""
    deps = _deps(config)
    await deps.emit("replan", "자료를 더 찾는 중")
    s = state.get("sufficiency") or {}
    catalog = {c.ticker: c for c in await load_catalog(deps.maker)}
    indexes = sorted({c.underlying_index for c in catalog.values() if c.underlying_index})
    tools = await make_replan(
        deps.llm,
        state["normalized"],
        prev_tools=state.get("plan_tools") or [],
        prev_intents=list(state.get("intents") or []),
        collected=sufficiency.summarize(s),
        sufficiency=s,
        indexes=indexes,
        model=deps.settings.plan_model_name,
    )
    update: dict[str, Any] = {
        "replan_count": state.get("replan_count", 0) + 1,
        "agents_called": ["replan"],
    }
    intents = list(state.get("intents") or [])
    targets: list[str] = []
    for t in tools or []:
        args = t.get("args", {})
        if t["name"] == "etf_search" and args.get("conditions"):
            update["replan_conditions"] = dict(args["conditions"])
            targets.append(Intent.ETF_INFO.value)
        elif t["name"] == "etf_info" and (
            picked := [c for c in args.get("etf_codes", []) if c in catalog]
        ):
            update["entities"] = [EtfEntity(c, catalog[c].name, "", 0.0, "replan") for c in picked]
            targets.append(Intent.ETF_INFO.value)
        elif t["name"] == "knowledge" and args.get("query"):
            update["knowledge_query"] = str(args["query"])
            update["prefetched_chunks"] = None  # 1차 질문으로 찾은 문서 대신 새 검색어로 찾는다
            targets.append(Intent.FAQ.value)
            if Intent.FAQ not in intents:
                intents.append(Intent.FAQ.value)
    update["replan_targets"] = list(dict.fromkeys(targets))
    update["intents"] = [i.value for i in AGENT_INTENTS if i in intents]
    log.info(
        "replan",
        request_id=state.get("request_id"),
        reasons=[r["type"] for r in s.get("reasons", [])],
        tools=[t["name"] for t in tools or []],
    )
    return update


async def template_node(state: GraphState, config: RunnableConfig) -> dict[str, Any]:
    """# P1-AG-06 ③ 고위험·추천·범위 밖: 생성 없이 템플릿."""
    deps = _deps(config)
    channel = deps.settings.inquiry_channel
    intent = state["intents"][0]
    if intent == Intent.PII:
        return {
            "answer": (answer := template_answer("pii_blocked", channel)),
            "body": answer,
            "sources": [],
            "verdict": Verdict.TEMPLATE,
            "guard_history": [[f"pii:{k}" for k in state.get("pii_kinds") or []]],
            "agents_called": ["template:pii"],
            "model": "template",
        }
    if intent == Intent.BLOCKED:
        answer, agent = template_answer("blocked", channel), "template:blocked"
    elif intent == Intent.HIGH_RISK:
        kind, answer = high_risk_answer(state["normalized"], channel)
        agent = f"template:high_risk/{kind}"
    elif intent == Intent.RECOMMENDATION:
        answer, agent = template_answer("recommendation", channel), "template:recommendation"
    else:
        answer, agent = template_answer("out_of_scope", channel), "template:out_of_scope"
    return {
        "answer": answer,
        "body": answer,
        "sources": [],
        "verdict": Verdict.TEMPLATE,
        "guard_history": [["template"]],
        "agents_called": [agent],
        "model": "template",
    }


async def clarify_node(state: GraphState, config: RunnableConfig) -> dict[str, Any]:
    """되묻기: 수집·생성 없이 끝낸다. 계획 모델이 쓴 문장은 가드 규칙을 통과할 때만 쓴다."""
    deps = _deps(config)
    await deps.emit("clarify", "질문을 다시 확인하는 중")
    answer, reasons = clarify.question_text(
        state.get("clarify_question"),
        user_text=state["normalized"],
        channel=deps.settings.inquiry_channel,
    )
    return {
        "intents": [Intent.CLARIFY.value],
        "answer": answer,
        "body": answer,
        "sources": [],
        "verdict": Verdict.TEMPLATE,
        "guard_history": [["template", *reasons]],
        "agents_called": ["template:clarify/fixed" if reasons else "template:clarify/question"],
        "model": "template",
    }


async def compose_node(state: GraphState, config: RunnableConfig) -> dict[str, Any]:
    deps = _deps(config)
    await deps.emit("compose", "답변을 작성하는 중")
    intents = state["intents"]
    c = await composer.synthesize(state, deps)
    ids = composer.required_disclaimers(intents)
    if not c.failed and (refuse := state.get("refuse")):
        # 섞인 질문: 사실 부분 답 뒤에 답하지 않은 부분의 거절 문장을 코드가 붙인다
        c = replace(c, body=composer.with_refusals(c.body, refuse))
    return {
        "body": c.body,
        "sources": c.sources,
        "evidence": c.evidence,
        "number_evidence": c.number_evidence,
        "generated": c.generated,
        "grounded": c.grounded,
        "cached": c.cached,
        "cache_key": c.cache_key,
        # 의도별 필수 고지 + 데이터 때문에 붙는 고지(샘플 상품이면 sample_data)
        "disclaimer_ids": ids + c.data_disclaimers,
        "answer": "" if c.failed else composer.full_answer(c.body, ids + c.data_disclaimers),
        "verdict": Verdict.LLM_UNAVAILABLE if c.failed else "",
        "agents_called": c.agents,
    }


def _product_scope(state: GraphState) -> bool:
    """특정 ETF를 묻는 질문인지. 맞으면 숫자 대조가 문서 숫자를 좁게만 인정한다.

    질문·답변에 상품명이 있는지는 가드가 따로 본다. 여기서는 글자로 알 수 없는 경우를 더한다
    (오타로 찾은 ETF, 직전 ETF에 이어진 '그건 왜 그래?').
    """
    text = state.get("normalized") or ""
    return bool(
        state.get("entities")
        or Intent.ETF_INFO in (state.get("intents") or [])
        or (state.get("context_tickers") and (faq.is_followup(state) or refers_to_previous(text)))
    )


async def guard_node(state: GraphState, config: RunnableConfig) -> dict[str, Any]:
    """# P1-AG-06 ① 룰 → ② 검증 모델."""
    deps = _deps(config)
    if state.get("verdict") == Verdict.LLM_UNAVAILABLE:
        return {"guard_history": [["llm_unavailable"]]}
    await deps.emit("guard", "답변을 점검하는 중")
    # 필수 고지는 '붙이기로 한 id'가 아니라 완성된 답변에 실제로 들어간 문구로 검사한다.
    # 붙이기로 한 고지(의도별 + 샘플 상품 등 데이터별)가 기준이다.
    required = state.get("disclaimer_ids") or composer.required_disclaimers(state["intents"])
    included = composer.included_disclaimers(state.get("answer") or "")
    if state.get("cached"):
        # 캐시 답변은 본문 검증을 이미 통과했다. 고지는 지금 설정으로 다시 붙였으므로 다시 본다.
        missing = [f"missing_disclaimer:{d}" for d in required if d not in included]
        res_reasons, passed = (missing, False) if missing else (["note:cache_hit"], True)
    else:
        catalog = await load_catalog(deps.maker) if state.get("grounded", True) else []
        g = await run_guard(
            deps,
            body=state["body"],
            intents=state["intents"],
            included_disclaimers=included,
            required_disclaimers=required,
            evidence=state.get("evidence") or [],
            number_evidence=state.get("number_evidence") or NumberEvidence(),
            products=tuple(k for c in catalog for k in (c.ticker, *c.keys)),
            product_scope=_product_scope(state),
            generated=bool(state.get("generated")),
            grounded=state.get("grounded", True),
            question=state.get("normalized") or state.get("query") or "",
        )
        res_reasons, passed = g.reasons, g.passed
    if passed:
        verdict = Verdict.PASS if state.get("attempt", 0) == 0 else Verdict.PASS_AFTER_RETRY
        # 가드를 통과한 FAQ 단독 답변만 캐시(키 faq:{level}:{hash})
        key = state.get("cache_key")
        if key and not state.get("cached"):
            cache.faq_cache()[key] = AgentResult(
                agent=faq.NAME,
                content=state["body"],
                sources=list(state.get("sources") or []),
                evidence=list(state.get("evidence") or []),
                generated=True,
            )
        return {"verdict": verdict, "guard_history": [res_reasons]}
    if UNVERIFIED.intersection(res_reasons):
        # 검증 모델이 판정하지 못했다. 답변을 다시 써도 같으므로 재생성 없이 안전 답변으로 보낸다.
        return {"verdict": Verdict.LLM_UNAVAILABLE, "guard_history": [res_reasons]}
    return {"verdict": "", "retry_feedback": res_reasons, "guard_history": [res_reasons]}


async def retry_node(state: GraphState, config: RunnableConfig) -> dict[str, Any]:
    deps = _deps(config)
    await deps.emit("retry", "답변을 다시 다듬는 중")
    return {"attempt": state.get("attempt", 0) + 1}


async def safe_node(state: GraphState, config: RunnableConfig) -> dict[str, Any]:
    deps = _deps(config)
    verdict = (
        Verdict.LLM_UNAVAILABLE
        if state.get("verdict") == Verdict.LLM_UNAVAILABLE
        else Verdict.BLOCKED
    )
    answer = safe_answer(deps.settings.inquiry_channel)
    return {"answer": answer, "body": answer, "sources": [], "verdict": verdict}


# ---------- 라우팅 ----------
def route_preprocess(state: GraphState) -> str:
    """개인정보가 있으면 분류·검색(외부 호출) 없이 template으로."""
    return "template" if state.get("pii_kinds") else "orchestrate"


def route_intents(state: GraphState) -> list[str]:
    if state.get("needs_clarification"):
        return ["clarify"]
    intents = state.get("intents") or [Intent.OUT_OF_SCOPE]
    targets = [i for i in intents if i in _AGENTS]
    if targets:
        return targets
    return ["compose"] if Intent.GENERAL in intents else ["template"]


def route_sufficiency(state: GraphState) -> str:
    """부족하고 아직 재계획하지 않았으면 재계획. 계획이 규칙으로 대체된 경우(LLM 형식 실패)는 하지 않는다."""
    s = state.get("sufficiency") or {}
    if (
        s.get("sufficient", True)
        or state.get("replan_count", 0) >= MAX_REPLANS
        or state.get("intent_source") != "llm"
    ):
        return "compose"
    return "replan"


def route_replan(state: GraphState) -> list[str]:
    """추가 도구가 있으면 그 수집 노드만 다시, 없으면(방법이 없음) 모은 자료로 합성."""
    return [t for t in state.get("replan_targets") or [] if t in _AGENTS] or ["compose"]


def route_guard(state: GraphState) -> str:
    verdict = state.get("verdict")
    if verdict in (Verdict.PASS, Verdict.PASS_AFTER_RETRY):
        return "end"
    if verdict == Verdict.LLM_UNAVAILABLE:
        return "safe"
    return "retry" if state.get("attempt", 0) < MAX_RETRIES else "safe"


@lru_cache(maxsize=1)
def build_graph():
    g = StateGraph(GraphState)
    g.add_node("preprocess", preprocess_node)
    g.add_node("orchestrate", orchestrate_node)
    for name in _AGENTS:
        g.add_node(name, _agent_node(name))
    g.add_node("sufficiency", sufficiency_node)
    g.add_node("replan", replan_node)
    g.add_node("template", template_node)
    g.add_node("clarify", clarify_node)
    g.add_node("compose", compose_node)
    g.add_node("guard", guard_node)
    g.add_node("retry", retry_node)
    g.add_node("safe", safe_node)

    g.add_edge(START, "preprocess")
    g.add_conditional_edges(
        "preprocess", route_preprocess, {"template": "template", "orchestrate": "orchestrate"}
    )
    agent_targets = [*_AGENTS, "clarify", "compose", "template"]
    g.add_conditional_edges("orchestrate", route_intents, agent_targets)
    for name in _AGENTS:
        g.add_edge(name, "sufficiency")
    g.add_conditional_edges(
        "sufficiency", route_sufficiency, {"compose": "compose", "replan": "replan"}
    )
    g.add_conditional_edges("replan", route_replan, [*_AGENTS, "compose"])
    g.add_edge("template", END)
    g.add_edge("clarify", END)
    g.add_edge("compose", "guard")
    g.add_conditional_edges("guard", route_guard, {"end": END, "retry": "retry", "safe": "safe"})
    g.add_edge("retry", "compose")  # 재생성은 합성만 다시(자료는 이미 모았다)
    g.add_edge("safe", END)
    return g.compile()


async def run_graph(
    deps: AgentDeps,
    *,
    request_id: str,
    query: str,
    level: str | None = None,
    history: list[dict[str, Any]] | None = None,
    context_tickers: list[str] | None = None,
) -> GraphState:
    state: GraphState = {
        "request_id": request_id,
        "query": query,
        "level": level or Level.BEGINNER,
        "history": history or [],
        "context_tickers": context_tickers or [],
        "results": {},
        "agents_called": [],
        "guard_history": [],
        "model": deps.llm.model,
        "fallback_used": False,
    }
    # 에이전트는 응답 본문만 쓰므로, 폴백 사용 여부와 실제 답변 모델은 호출을 감싸서 모은다.
    usage = LLMUsage()
    deps = replace(deps, llm=TrackedLLM(deps.llm, usage))
    final: GraphState = await build_graph().ainvoke(state, config={"configurable": {"deps": deps}})
    final["fallback_used"] = usage.fallback_used
    if usage.answer_model and final.get("model") != "template":
        final["model"] = usage.answer_model
    return final
