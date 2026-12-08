"""채팅 SSE 서비스. # P1-API-01

이벤트 순서: status(요청 즉시) → status(accepted, conversation_id) → status… → token… → sources → done
- 준비 단계(대화·질문 저장)나 답변 작업이 실패하면 error 이벤트로 끝낸다(done 없음).
- 답변 작성·저장·트레이스는 응답 스트림과 분리된 작업으로 돌린다. 토큰 전송은 그 뒤에 한다.
- 클라이언트가 중간에 끊으면 답변 작성(LLM 호출)은 멈추고, '중단됨' 답변과 트레이스만 남긴다.
  이력에 답 없는 질문만 남지 않고, 끊긴 요청이 비용·DB 연결을 계속 쓰지도 않는다.
- 답변 작성에는 상한 시간이 있고, 서버 종료 때는 진행 중인 작업의 저장을 기다린다(drain).
- 토큰은 가드를 통과한 최종 답변을 잘게 나눠 보낸다(검증 전 문장이 화면에 노출되지 않도록).
- 질의 원문은 메모리에서만 쓰고, DB에는 mask_pii() 값만, 트레이스·로그에는 남기지 않는다.
  개인정보 때문에 차단될 질문은 mask_pii()가 못 가리는 꼴(구분자 없는 카드번호 등)이 있어,
  messages·대화 제목에 원문 대신 PII_BLOCKED_MESSAGE를 저장한다.
"""

import asyncio
import json
import re
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

from fastapi import HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.graph import run_graph
from app.agents.guard.templates import safe_answer, template_answer
from app.agents.state import AgentDeps, GraphState, Intent, Level
from app.auth import Principal
from app.container import Container
from app.logging import get_logger
from app.observability import TraceRecord
from app.observability.metrics import observe_chat
from app.observability.stages import StageTimer
from app.privacy import find_pii_to_block
from app.repositories import conversations as conv_repo
from app.repositories import usage as usage_repo

log = get_logger(__name__)

_TOKEN_RE = re.compile(r"\S+\s*|\s+")
ERROR_MESSAGE = "요청을 처리하지 못했습니다. 잠시 후 다시 시도해 주세요."
CANCELLED_ANSWER = "답변을 받기 전에 연결이 끊겨 작성을 멈췄습니다. 같은 질문을 다시 보내 주세요."
CANCELLED_VERDICT = "cancelled"
# 개인정보 때문에 차단된 질문을 저장할 때 원문 대신 쓰는 문구(그래프 전처리와 같은 검사)
PII_BLOCKED_MESSAGE = "[개인정보 포함 질문 — 차단됨]"
# 하루 질문 상한(D13)을 넘었을 때의 고정 안내 문구. LLM을 부르지 않고 대화에도 저장하지 않는다.
DAILY_LIMIT_MESSAGE = (
    "오늘 받을 수 있는 질문 수를 모두 채웠습니다. 내일(한국 시간 0시 이후) 다시 이용해 주세요."
)
DAILY_LIMIT_VERDICT = "daily_limit"
# 사용자(토큰)별 분당 상한의 창. 상한 건수는 settings.chat_rate_limit_per_minute
CHAT_RATE_WINDOW_SECONDS = 60
# 답변 한 건의 상한 시간은 settings.answer_timeout_seconds(ANSWER_TIMEOUT_SECONDS).
# 넘으면 LLM 생성 없이 고정 문구(prompts/templates/timeout.md)로 끝낸다.
TIMEOUT_TEMPLATE = "timeout"
TIMEOUT_VERDICT = "timeout"
# 응답 스트림과 분리된 답변 작업. 이벤트 루프는 약한 참조만 가지므로 여기서 붙잡아 둔다.
_running: set[asyncio.Task[Any]] = set()


async def drain(wait_seconds: float = 15.0) -> None:
    """서버 종료 때: 진행 중인 답변 작업이 저장을 마칠 때까지 기다린다(DB 엔진을 닫기 전)."""
    if _running:
        await asyncio.wait(set(_running), timeout=wait_seconds)


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    conversation_id: uuid.UUID | None = None
    # 없으면 사용자 프로필의 설명 수준, 프로필도 비어 있으면 입문 # P1-API-01
    level: Level | None = None


def sse(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"


def split_tokens(text: str) -> list[str]:
    return _TOKEN_RE.findall(text)


# 사유 뒤쪽이 고정된 식별자인 종류(룰 id·판정 코드). 그 밖의 종류는 뒤에 답변의 수치·문구가
# 붙을 수 있어(ungrounded_number:9.99%) 종류만 보낸다.
_CODE_KINDS = frozenset({"banned", "judge", "pii", "missing_disclaimer", "note", "error"})


def _public_reasons(reasons: list[str]) -> list[str]:
    """done 이벤트에는 사유 코드만 보낸다(수치·문구 원문 제외)."""
    out = set()
    for r in reasons:
        kind, _, detail = r.partition(":")
        out.add(f"{kind}:{detail}" if detail and kind in _CODE_KINDS else kind)
    return sorted(out)


async def _profile_level(session: AsyncSession, principal: Principal) -> Level:
    user = await conv_repo.get_user(session, principal.user_id)
    return Level(user.level) if user is not None and user.level else Level.BEGINNER


def rate_limit_message(retry_after: int) -> str:
    return f"질문을 너무 자주 보냈습니다. {retry_after}초 뒤 다시 질문해 주세요."


async def check_user_rate(c: Container, principal: Principal) -> None:
    """사용자(토큰)별 분당 상한. 응답 스트림(200)을 열기 전에 확인해 넘으면 429로 끝낸다.

    하루 상한 카운트·대화 저장·그래프(LLM·임베딩)보다 먼저라, 거절된 요청은 그 어느 것도 쓰지
    않는다. 세지 못하면 하루 상한처럼 답하지 않는다(503).
    """
    limit = c.settings.chat_rate_limit_per_minute
    if not limit:
        return
    try:
        async with c.maker() as session:
            retry_after = await usage_repo.hit_user_window(
                session,
                user_id=principal.user_id,
                limit=limit,
                window_seconds=CHAT_RATE_WINDOW_SECONDS,
            )
    except Exception as e:
        log.exception("chat_rate_check_failed")
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, ERROR_MESSAGE) from e
    if retry_after is not None:
        log.info("chat_rate_limited", retry_after=retry_after)
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            rate_limit_message(retry_after),
            headers={"Retry-After": str(retry_after)},
        )


async def stream_chat(c: Container, principal: Principal, req: ChatRequest) -> AsyncIterator[str]:
    request_id = uuid.uuid4().hex
    started = time.perf_counter()
    # 하루 질문 상한(D13): 그래프·대화 저장 전에 센다. 서비스 전체의 하루(한국 시간) 질문 수이며
    # 차단·거절될 질문도 1건으로 센다. 세지 못하면 답하지 않는다(상한 없이 LLM을 부르지 않게).
    limit = c.settings.daily_question_limit
    if limit:
        try:
            async with c.maker() as session:
                allowed = await usage_repo.count_question(
                    session, day=usage_repo.kst_today(), limit=limit
                )
        except Exception:
            log.exception("daily_limit_check_failed", request_id=request_id)
            yield sse("error", {"request_id": request_id, "message": ERROR_MESSAGE})
            return
        if not allowed:
            log.info("chat_daily_limit", request_id=request_id)
            for piece in split_tokens(DAILY_LIMIT_MESSAGE):
                yield sse("token", {"text": piece})
            yield sse("sources", {"sources": []})
            yield sse(
                "done",
                {
                    "request_id": request_id,
                    # 대화를 만들거나 저장하지 않는다. 이어 묻던 대화가 있으면 그 id를 돌려준다.
                    "conversation_id": str(req.conversation_id) if req.conversation_id else None,
                    "message_id": None,
                    "intents": [],
                    "guard": {"verdict": DAILY_LIMIT_VERDICT, "reasons": []},
                    "latency_ms": int((time.perf_counter() - started) * 1000),
                },
            )
            return
    # 요청 즉시 첫 status (DB·LLM 작업 전)
    yield sse("status", {"stage": "preprocess", "message": "질문을 이해하는 중"})

    queue: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue()

    # 단계별 소요 시간(트레이스용). 그래프가 단계를 알릴 때마다 앞 단계를 닫는다.
    timer = StageTimer(started)

    async def emit(stage: str, message: str) -> None:
        timer.mark(stage)
        await queue.put(("status", {"stage": stage, "message": message}))

    # 그래프 전처리가 차단할 질문은 원문 대신 고정 문구로 저장한다(대화 제목 포함).
    stored = PII_BLOCKED_MESSAGE if find_pii_to_block(req.message) else req.message
    try:
        async with c.maker() as session:
            conv = await conv_repo.get_or_create_conversation(
                session, principal.user_id, req.conversation_id, stored
            )
            history_rows = await conv_repo.recent_messages(
                session, conv.id, c.settings.history_turns
            )
            level = req.level or await _profile_level(session, principal)
            await conv_repo.add_message(
                session, conversation_id=conv.id, role="user", content=stored,
                request_id=request_id, meta={"level": level.value},
            )  # fmt: skip
            await session.commit()
    except Exception:
        # 응답은 이미 200으로 시작했다. 조용히 끊지 않고 실패를 알린다(질의 원문은 남기지 않는다).
        log.exception("chat_prepare_failed", request_id=request_id)
        yield sse("error", {"request_id": request_id, "message": ERROR_MESSAGE})
        return
    # 대화 id를 바로 알린다. 이후 오류·끊김으로 done을 받지 못해도 클라이언트가 같은 대화에
    # 이어서 물을 수 있다(모르면 다음 질문이 또 다른 대화로 만들어진다).
    # 여기서 직접 yield하지 않고 큐에 넣는다: 질문을 저장한 뒤 답변 작업을 만들기 전에 스트림이
    # 닫히면 답 없는 질문만 남는다.
    queue.put_nowait(
        (
            "status",
            {"stage": "accepted", "message": "질문을 이해하는 중", "conversation_id": str(conv.id)},
        )
    )
    history = [{"role": m.role, "content": m.content, "intent": m.intent} for m in history_rows]
    answers = [m for m in history_rows if m.role == "assistant"]
    if answers and answers[-1].intent == Intent.CLARIFY:
        # 직전 답변이 되묻기면 그 질문에서 찾은 ETF만 잇는다. 더 앞의 ETF를 이으면 되묻기에 대한
        # 답('해외 주식이요')에 상관없는 상품 표가 붙는다.
        answers = answers[-1:]
    context_tickers: list[str] = next(
        (list(m.meta["tickers"]) for m in reversed(answers) if m.meta.get("tickers")), []
    )

    deps = AgentDeps(settings=c.settings, llm=c.llm, embedder=c.embedder, maker=c.maker, emit=emit)
    saving = asyncio.Event()  # 답변 작성(그래프)이 끝나고 저장 단계로 넘어가면 켜진다
    task = asyncio.create_task(
        _answer(
            c,
            principal,
            deps,
            request_id=request_id,
            conversation_id=conv.id,
            query=req.message,
            level=level,
            history=history,
            context_tickers=context_tickers,
            started=started,
            saving=saving,
            timer=timer,
        )
    )
    _running.add(task)
    task.add_done_callback(_running.discard)
    try:
        while not task.done() or not queue.empty():
            getter = asyncio.ensure_future(queue.get())
            try:
                done, _ = await asyncio.wait({task, getter}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                if not getter.done():
                    getter.cancel()
            if getter in done:
                event, data = getter.result()
                yield sse(event, data)
    finally:
        # 클라이언트가 끊겨 이 제너레이터가 닫혔다. 답변 작성을 멈춘다(작업이 '중단됨'을 기록한다).
        # 이미 저장 단계면 건드리지 않는다: 그때 취소하면 답변도 트레이스도 남지 않는다.
        if not task.done() and not saving.is_set():
            task.cancel()
    try:
        result = task.result()
    except Exception:
        log.exception("chat_answer_failed", request_id=request_id)
        yield sse("error", {"request_id": request_id, "message": ERROR_MESSAGE})
        return

    delay = c.settings.stream_token_delay_ms / 1000
    for piece in split_tokens(result["answer"]):
        yield sse("token", {"text": piece})
        await asyncio.sleep(delay)
    yield sse("sources", {"sources": result["sources"]})
    yield sse("done", result["done"])


async def _answer(
    c: Container,
    principal: Principal,
    deps: AgentDeps,
    *,
    request_id: str,
    conversation_id: uuid.UUID,
    query: str,
    level: Level,
    history: list[dict[str, Any]],
    context_tickers: list[str],
    started: float,
    saving: asyncio.Event,
    timer: StageTimer,
) -> dict[str, Any]:
    """그래프 실행 → 답변 저장 → 트레이스. 실패·중단·시간 초과에도 답변을 저장하고 결과를 돌려준다."""
    state: GraphState | None = None
    cancelled = timed_out = False
    deadline = asyncio.timeout(c.settings.answer_timeout_seconds)
    try:
        async with deadline:
            state = await run_graph(
                deps,
                request_id=request_id,
                query=query,
                level=level.value,
                history=history,
                context_tickers=context_tickers,
            )
    except asyncio.CancelledError:
        # 클라이언트가 끊었다(또는 서버 종료). 여기서 멈추고 아래에서 중단 기록만 남긴다.
        cancelled = True
    except Exception:
        if deadline.expired():
            # 답변 전체 상한을 넘었다(LLM 지연·장애 등). 아래에서 "지금 답변이 어려워요" 문구로 끝낸다
            timed_out = True
            log.warning(
                "chat_answer_timeout",
                request_id=request_id,
                seconds=c.settings.answer_timeout_seconds,
            )
        else:
            # 질의 원문 없이 예외 종류만 남긴다
            log.exception("chat_graph_failed", request_id=request_id)
    stage_timings = timer.stop()  # 그래프가 끝난 때까지(실패·중단·시간 초과 포함). 저장 시간은 뺀다
    saving.set()  # 여기부터는 취소하지 않는다(호출 측이 이 표시를 보고 판단한다)

    if cancelled:
        answer, verdict, intents, sources = CANCELLED_ANSWER, CANCELLED_VERDICT, [], []
        reasons, agents, retrieved, model = ["note:client_disconnected"], [], [], c.llm.model
        entities: list[str] = []
        fallback = False
    elif timed_out:
        answer = template_answer(TIMEOUT_TEMPLATE, c.settings.inquiry_channel)
        verdict, intents, sources = TIMEOUT_VERDICT, [], []
        reasons, agents, retrieved, model = ["error:answer_timeout"], [], [], c.llm.model
        entities = []
        fallback = False
    elif state is None:
        answer, verdict, intents, sources = safe_answer(c.settings.inquiry_channel), "error", [], []
        reasons, agents, retrieved, model = ["error:graph_exception"], [], [], c.llm.model
        entities = []
        fallback = False
    else:
        answer = state.get("answer") or safe_answer(c.settings.inquiry_channel)
        verdict = str(state.get("verdict") or "error")
        intents = [str(i) for i in state.get("intents") or []]
        sources = [s.to_dict() for s in state.get("sources") or []]
        reasons = [r for rs in state.get("guard_history") or [] for r in rs]
        agents = list(dict.fromkeys(state.get("agents_called") or []))
        retrieved = list(
            dict.fromkeys(
                rid for r in (state.get("results") or {}).values() for rid in r.retrieved_ids
            )
        )
        model = state.get("model") or c.llm.model
        entities = [e.ticker for e in state.get("entities") or []]
        fallback = bool(state.get("fallback_used"))

    latency_ms = int((time.perf_counter() - started) * 1000)
    message_id = None
    try:
        async with c.maker() as session:
            msg = await conv_repo.add_message(
                session,
                conversation_id=conversation_id,
                role="assistant",
                content=answer,
                request_id=request_id,
                intent="+".join(intents) or None,
                guard_verdict=verdict,
                sources=sources,
                meta={"tickers": entities, "level": level.value},
            )
            await conv_repo.touch_conversation(session, conversation_id)
            await session.commit()
            message_id = str(msg.id)
    except Exception:
        log.exception("chat_persist_failed", request_id=request_id)

    try:
        await c.tracer.record(
            TraceRecord(
                request_id=request_id,
                user_id=principal.user_id,
                intent="+".join(intents) or None,
                agents=agents,
                retrieved_doc_ids=retrieved,
                guard_verdict=verdict,
                guard_reasons=reasons,
                latency_ms=latency_ms,
                model=model,
                fallback_used=fallback,
                stage_timings=stage_timings,
            )
        )
    except Exception:
        log.exception("trace_record_failed", request_id=request_id)
    observe_chat(intents, verdict, latency_ms / 1000)
    log.info(
        "chat_done",
        request_id=request_id,
        intents=intents,
        verdict=verdict,
        latency_ms=latency_ms,
    )
    return {
        "answer": answer,
        "sources": sources,
        "done": {
            "request_id": request_id,
            "conversation_id": str(conversation_id),
            "message_id": message_id,
            "intents": intents,
            "guard": {"verdict": verdict, "reasons": _public_reasons(reasons)},
            "latency_ms": latency_ms,
        },
    }
