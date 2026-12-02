"""사용자(토큰)별 분당 질문 상한과 익명 토큰 발급 IP별 상한. 외부 호출은 모두 fake."""

import asyncio
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy import delete, func, select, text
from starlette.requests import Request

from app.db import get_sessionmaker
from app.repositories import conversations as conv_repo
from app.repositories import usage as usage_repo
from app.repositories.models import DailyQuestionCount, Message, User, UserRateWindow
from app.routers.auth import ANON_RATE_MESSAGE
from app.services import chat as chat_service
from app.services.chat import CHAT_RATE_WINDOW_SECONDS, ERROR_MESSAGE
from app.services.rate_limit import SlidingWindowLimiter, client_ip
from app.settings import Settings
from tests.conftest import login
from tests.sse import parse_sse

WARMUP_QUESTIONS = 8  # infra/azure/README.md "11-30 발표 당일 절차"의 시연 질문 수
WARMUP_GAP_SECONDS = 8  # 같은 절차의 워밍업 명령에 둔 질문 사이 간격


@pytest.fixture(autouse=True)
async def _empty_windows() -> AsyncIterator[None]:
    async with get_sessionmaker()() as session:
        await session.execute(delete(UserRateWindow))
        await session.execute(delete(DailyQuestionCount))
        await session.commit()
    yield


def _set(app: FastAPI, **update: Any) -> None:
    c = app.state.container
    c.settings = c.settings.model_copy(update=update)


async def _post_chat(client: AsyncClient, headers: dict[str, str]) -> Any:
    return await client.post("/chat", json={"message": "ETF가 뭐야?"}, headers=headers)


async def _rows(model: type) -> int:
    async with get_sessionmaker()() as session:
        return await session.scalar(select(func.count()).select_from(model)) or 0


async def _daily_count() -> int:
    async with get_sessionmaker()() as session:
        return (
            await session.scalar(
                select(DailyQuestionCount.count).where(
                    DailyQuestionCount.day == usage_repo.kst_today()
                )
            )
            or 0
        )


async def _age_hits(seconds: int, user_id: uuid.UUID | None = None) -> None:
    """창 안의 질문 시각을 seconds초 앞으로 옮긴다(시간이 흐른 것처럼)."""
    sql = "UPDATE user_rate_windows SET hits = ARRAY(SELECT h - make_interval(secs => :s) FROM unnest(hits) AS h)"
    params: dict[str, Any] = {"s": seconds}
    if user_id is not None:
        sql += " WHERE user_id = :u"
        params["u"] = user_id
    async with get_sessionmaker()() as session:
        await session.execute(text(sql), params)
        await session.commit()


async def _new_user_id() -> uuid.UUID:
    async with get_sessionmaker()() as session:
        user = await conv_repo.create_anonymous_user(session)
        return user.id


async def _hit(user_id: uuid.UUID, limit: int) -> int | None:
    async with get_sessionmaker()() as session:
        return await usage_repo.hit_user_window(
            session, user_id=user_id, limit=limit, window_seconds=CHAT_RATE_WINDOW_SECONDS
        )


# ---------- 카운트(DB) ----------


async def test_window_counts_up_to_limit_and_not_rejections() -> None:
    uid = await _new_user_id()
    results = [await _hit(uid, 2) for _ in range(5)]
    assert results[:2] == [None, None]
    assert all(isinstance(r, int) and 1 <= r <= CHAT_RATE_WINDOW_SECONDS for r in results[2:])
    async with get_sessionmaker()() as session:
        hits = await session.scalar(
            select(UserRateWindow.hits).where(UserRateWindow.user_id == uid)
        )
    assert hits is not None and len(hits) == 2  # 거절한 3건은 넣지 않는다


async def test_window_is_atomic_under_concurrency() -> None:
    uid = await _new_user_id()
    results = await asyncio.gather(*(_hit(uid, 5) for _ in range(12)))
    assert sum(r is None for r in results) == 5


async def test_retry_after_counts_down_from_oldest_hit() -> None:
    uid = await _new_user_id()
    assert await _hit(uid, 1) is None
    await _age_hits(40, uid)
    retry = await _hit(uid, 1)
    assert retry is not None and 19 <= retry <= 21  # 60 - 40초


async def test_window_slides_after_60_seconds() -> None:
    uid = await _new_user_id()
    assert await _hit(uid, 2) is None
    await _age_hits(30, uid)
    assert await _hit(uid, 2) is None
    assert await _hit(uid, 2) is not None
    await _age_hits(31, uid)  # 첫 질문은 61초 전, 두 번째는 31초 전
    assert await _hit(uid, 2) is None  # 한 자리만 비었다
    assert await _hit(uid, 2) is not None


# ---------- /chat ----------


async def test_under_limit_is_answered(
    client: AsyncClient, app: FastAPI, user_headers: dict[str, str]
) -> None:
    _set(app, chat_rate_limit_per_minute=3)
    for _ in range(3):
        resp = await _post_chat(client, user_headers)
        assert resp.status_code == 200
        assert parse_sse(resp.text)[-1][0] == "done"


async def test_over_limit_is_429_without_llm_or_daily_count(
    client: AsyncClient,
    app: FastAPI,
    user_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set(app, chat_rate_limit_per_minute=2, daily_question_limit=100)
    for _ in range(2):
        assert (await _post_chat(client, user_headers)).status_code == 200
    daily, messages = await _daily_count(), await _rows(Message)
    assert daily == 2

    calls: list[str] = []

    async def _must_not_run(*args: Any, **kwargs: Any) -> None:
        calls.append("graph")
        raise AssertionError("분당 상한을 넘은 질문은 그래프(LLM·임베딩)를 부르면 안 된다")

    monkeypatch.setattr(chat_service, "run_graph", _must_not_run)
    c = app.state.container

    class _NoCalls:
        def __getattr__(self, name: str) -> Any:
            calls.append(name)
            raise AssertionError("분당 상한을 넘은 질문은 LLM·임베딩을 부르면 안 된다")

    monkeypatch.setattr(c, "llm", _NoCalls())
    monkeypatch.setattr(c, "embedder", _NoCalls())

    for _ in range(3):
        resp = await _post_chat(client, user_headers)
        assert resp.status_code == 429
        retry = int(resp.headers["retry-after"])
        assert 1 <= retry <= CHAT_RATE_WINDOW_SECONDS
        detail = resp.json()["detail"]
        assert f"{retry}초 뒤 다시 질문해 주세요" in detail
        assert "text/event-stream" not in resp.headers.get("content-type", "")

    assert calls == []
    assert await _daily_count() == daily  # 하루 상한에서 빼지 않는다
    assert await _rows(Message) == messages  # 질문도 저장하지 않는다


async def test_limit_recovers_after_60_seconds(
    client: AsyncClient, app: FastAPI, user_headers: dict[str, str]
) -> None:
    _set(app, chat_rate_limit_per_minute=1)
    assert (await _post_chat(client, user_headers)).status_code == 200
    assert (await _post_chat(client, user_headers)).status_code == 429
    await _age_hits(CHAT_RATE_WINDOW_SECONDS + 1)
    assert (await _post_chat(client, user_headers)).status_code == 200


async def test_users_are_limited_independently(client: AsyncClient, app: FastAPI) -> None:
    _set(app, chat_rate_limit_per_minute=1)
    a = await login(client, f"rate-a-{uuid.uuid4().hex[:6]}@local.test")
    b = await login(client, f"rate-b-{uuid.uuid4().hex[:6]}@local.test")
    assert (await _post_chat(client, a)).status_code == 200
    assert (await _post_chat(client, a)).status_code == 429
    assert (await _post_chat(client, b)).status_code == 200


async def test_deleting_history_does_not_reset_limit(
    client: AsyncClient, app: FastAPI, user_headers: dict[str, str]
) -> None:
    """대화 기록이 아니라 따로 둔 행으로 센다: 대화를 모두 지워도 상한은 그대로다."""
    _set(app, chat_rate_limit_per_minute=1)
    assert (await _post_chat(client, user_headers)).status_code == 200
    assert (await client.delete("/history", headers=user_headers)).status_code == 200
    assert (await _post_chat(client, user_headers)).status_code == 429


async def test_limit_survives_restart(
    client: AsyncClient, app: FastAPI, settings: Settings, user_headers: dict[str, str]
) -> None:
    """카운트는 DB에 있다. 새로 만든 앱(재시작·다른 복제본)도 같은 창을 본다."""
    _set(app, chat_rate_limit_per_minute=1)
    assert (await _post_chat(client, user_headers)).status_code == 200
    from app.main import create_app

    other = create_app(settings.model_copy(update={"chat_rate_limit_per_minute": 1}))
    async with AsyncClient(transport=ASGITransport(app=other), base_url="http://test") as c2:
        assert (await _post_chat(c2, user_headers)).status_code == 429


async def test_limit_off_when_zero(
    client: AsyncClient, app: FastAPI, user_headers: dict[str, str]
) -> None:
    _set(app, chat_rate_limit_per_minute=0)
    for _ in range(3):
        assert (await _post_chat(client, user_headers)).status_code == 200
    assert await _rows(UserRateWindow) == 0


async def test_check_failure_does_not_answer(
    client: AsyncClient,
    app: FastAPI,
    user_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """세지 못하면 답하지 않는다(상한 없이 LLM을 부르지 않게)."""

    async def _broken(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("db down")

    async def _must_not_run(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("세지 못한 질문은 그래프를 부르면 안 된다")

    monkeypatch.setattr(usage_repo, "hit_user_window", _broken)
    monkeypatch.setattr(chat_service, "run_graph", _must_not_run)
    resp = await _post_chat(client, user_headers)
    assert resp.status_code == 503 and resp.json()["detail"] == ERROR_MESSAGE


# ---------- 운영자·워밍업 ----------


async def test_warmup_passes_with_defaults(client: AsyncClient, app: FastAPI) -> None:
    """기본값(분당 10건)에서 워밍업 8개는 같은 익명 토큰으로 간격 없이 넣어도 막히지 않는다."""
    assert Settings.model_fields["chat_rate_limit_per_minute"].default == 10
    _set(app, anon_access_enabled=True)
    token = (await client.post("/auth/anonymous")).json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    for _ in range(WARMUP_QUESTIONS):
        assert (await _post_chat(client, headers)).status_code == 200


async def test_spaced_warmup_can_be_rerun_right_away() -> None:
    """8초 간격 워밍업을 끝나자마자 다시 돌려도(16건 연속) 어느 60초에도 10건을 넘지 않는다."""
    limit = Settings.model_fields["chat_rate_limit_per_minute"].default
    uid = await _new_user_id()
    for _ in range(WARMUP_QUESTIONS * 2):
        assert await _hit(uid, limit) is None
        await _age_hits(WARMUP_GAP_SECONDS, uid)


async def test_admin_is_limited_like_users_but_admin_api_is_not(
    client: AsyncClient, app: FastAPI, admin_headers: dict[str, str]
) -> None:
    """운영자도 채팅 상한은 같다(예외 경로를 두지 않는다). 운영 API는 상한과 상관없다."""
    _set(app, chat_rate_limit_per_minute=1)
    assert (await _post_chat(client, admin_headers)).status_code == 200
    assert (await _post_chat(client, admin_headers)).status_code == 429
    for _ in range(3):
        assert (await client.get("/admin/traces", headers=admin_headers)).status_code == 200


# ---------- 익명 발급 IP 상한 ----------


def _client_at(app: FastAPI, ip: str) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app, client=(ip, 40000)), base_url="http://test")


async def test_anonymous_issue_limited_per_ip(app: FastAPI) -> None:
    _set(app, anon_access_enabled=True, anon_issue_limit_per_hour=2)
    users = await _rows(User)
    async with _client_at(app, "203.0.113.10") as a, _client_at(app, "203.0.113.20") as b:
        for _ in range(2):
            assert (await a.post("/auth/anonymous")).status_code == 200
        resp = await a.post("/auth/anonymous")
        assert resp.status_code == 429
        assert resp.json()["detail"] == ANON_RATE_MESSAGE
        assert 1 <= int(resp.headers["retry-after"]) <= 3600
        assert (await b.post("/auth/anonymous")).status_code == 200  # 다른 IP는 따로 센다
    assert await _rows(User) == users + 3  # 거절한 요청은 사용자를 만들지 않는다


async def test_anonymous_issue_recovers_after_an_hour(app: FastAPI) -> None:
    now = [1000.0]
    app.state.container.anon_issue_limiter = SlidingWindowLimiter(
        window_seconds=3600, clock=lambda: now[0]
    )
    _set(app, anon_access_enabled=True, anon_issue_limit_per_hour=1)
    async with _client_at(app, "203.0.113.30") as a:
        assert (await a.post("/auth/anonymous")).status_code == 200
        now[0] += 1800
        resp = await a.post("/auth/anonymous")
        assert resp.status_code == 429 and resp.headers["retry-after"] == "1800"
        now[0] += 1801
        assert (await a.post("/auth/anonymous")).status_code == 200


async def test_forwarded_header_ignored_without_trusted_proxy(app: FastAPI) -> None:
    """기본값(TRUSTED_PROXIES 비움)에서는 X-Forwarded-For를 바꿔 보내도 같은 IP로 센다."""
    _set(app, anon_access_enabled=True, anon_issue_limit_per_hour=1)
    async with _client_at(app, "203.0.113.40") as a:
        assert (
            await a.post("/auth/anonymous", headers={"X-Forwarded-For": "198.51.100.1"})
        ).status_code == 200
        resp = await a.post("/auth/anonymous", headers={"X-Forwarded-For": "198.51.100.2"})
        assert resp.status_code == 429


async def test_forwarded_header_used_behind_trusted_proxy(app: FastAPI) -> None:
    _set(app, anon_access_enabled=True, anon_issue_limit_per_hour=1, trusted_proxies=["10.0.0.0/8"])
    async with _client_at(app, "10.1.2.3") as proxy:
        ok = await proxy.post("/auth/anonymous", headers={"X-Forwarded-For": "198.51.100.1"})
        assert ok.status_code == 200
        # 같은 프록시 뒤의 다른 클라이언트는 따로 센다
        other = await proxy.post("/auth/anonymous", headers={"X-Forwarded-For": "198.51.100.2"})
        assert other.status_code == 200
        # 왼쪽에 아무 값이나 붙여도(위조) 프록시가 적은 오른쪽 값으로 센다
        spoofed = await proxy.post(
            "/auth/anonymous", headers={"X-Forwarded-For": "192.0.2.99, 198.51.100.1"}
        )
        assert spoofed.status_code == 429


# ---------- 클라이언트 IP 판정 ----------


def _request(peer: str, forwarded: list[str] | None = None) -> Request:
    headers = [(b"x-forwarded-for", v.encode()) for v in forwarded or []]
    return Request({"type": "http", "headers": headers, "client": (peer, 1234)})


@pytest.mark.parametrize(
    ("peer", "forwarded", "trusted", "expected"),
    [
        # 믿는 프록시가 없으면 헤더를 무시한다
        ("203.0.113.1", ["198.51.100.1"], [], "203.0.113.1"),
        # 접속한 주소가 믿는 프록시가 아니면 헤더를 무시한다
        ("203.0.113.1", ["198.51.100.1"], ["10.0.0.0/8"], "203.0.113.1"),
        # 믿는 프록시 뒤: 오른쪽부터 믿지 않는 첫 주소
        ("10.0.0.1", ["192.0.2.9, 198.51.100.1"], ["10.0.0.0/8"], "198.51.100.1"),
        # 프록시 두 단(바깥 프록시도 믿음): 안쪽 프록시 주소를 건너뛴다
        ("10.0.0.1", ["198.51.100.1, 10.0.0.2"], ["10.0.0.0/8"], "198.51.100.1"),
        # 헤더가 여러 줄이어도 이어서 읽는다
        ("10.0.0.1", ["192.0.2.9", "198.51.100.1"], ["10.0.0.0/8"], "198.51.100.1"),
        # "*"는 직접 접속한 상대 1곳만 믿는다: 맨 오른쪽 값
        ("100.64.0.1", ["192.0.2.9, 198.51.100.1"], ["*"], "198.51.100.1"),
        # 믿는 프록시인데 헤더가 없으면 접속한 주소
        ("10.0.0.1", [], ["10.0.0.0/8"], "10.0.0.1"),
        # 프록시가 적은 칸이 IP가 아니면 접속한 주소로 센다
        ("10.0.0.1", ["198.51.100.1, not-an-ip"], ["10.0.0.0/8"], "10.0.0.1"),
        # 모두 믿는 프록시면 가장 바깥 주소
        ("10.0.0.1", ["10.0.0.3, 10.0.0.2"], ["10.0.0.0/8"], "10.0.0.3"),
        # IPv6
        ("fd00::1", ["2001:db8::7"], ["fd00::/8"], "2001:db8::7"),
    ],
)
def test_client_ip(peer: str, forwarded: list[str], trusted: list[str], expected: str) -> None:
    assert client_ip(_request(peer, forwarded), trusted) == expected


def test_limiter_prunes_idle_keys() -> None:
    now = [0.0]
    limiter = SlidingWindowLimiter(window_seconds=10, clock=lambda: now[0])
    limiter.PRUNE_AT = 3  # type: ignore[misc]
    for key in ("a", "b", "c"):
        assert limiter.hit(key, 1) is None
    now[0] = 11
    assert limiter.hit("d", 1) is None
    assert set(limiter._hits) == {"d"}


# ---------- 설정 ----------

DB_URL = "postgresql+asyncpg://u:p@localhost:5432/db"


def test_rate_limit_settings(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("DATABASE_URL", DB_URL)
    s = Settings(_env_file=None)  # type: ignore[call-arg]
    assert (s.chat_rate_limit_per_minute, s.anon_issue_limit_per_hour) == (10, 30)
    assert s.trusted_proxies == []
    clean_env.setenv("CHAT_RATE_LIMIT_PER_MINUTE", "0")
    clean_env.setenv("ANON_ISSUE_LIMIT_PER_HOUR", "5")
    clean_env.setenv("TRUSTED_PROXIES", "10.0.0.0/8, 192.168.1.1,*")
    s = Settings(_env_file=None)  # type: ignore[call-arg]
    assert (s.chat_rate_limit_per_minute, s.anon_issue_limit_per_hour) == (0, 5)
    assert s.trusted_proxies == ["10.0.0.0/8", "192.168.1.1", "*"]
    clean_env.setenv("TRUSTED_PROXIES", "not-a-network")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)  # type: ignore[call-arg]
    clean_env.setenv("TRUSTED_PROXIES", "")
    clean_env.setenv("CHAT_RATE_LIMIT_PER_MINUTE", "-1")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)  # type: ignore[call-arg]
