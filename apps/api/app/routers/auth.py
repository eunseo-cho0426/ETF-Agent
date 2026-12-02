"""인증: AUTH_PROVIDER=local의 개발용 로그인(APP_ENV=local에서만), 익명 발급(ANON_ACCESS_ENABLED),
내 프로필 조회·수정. # P1-API-01

프로필의 level(설명 수준)은 처음 로그인할 때 고르고(NULL이면 웹이 온보딩을 띄운다),
채팅 요청에 level이 없으면 이 값으로 답한다. 익명 사용자는 웹이 채팅 요청마다 level을 보낸다.
"""

from datetime import timedelta

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, Field

from app.agents.state import Level
from app.auth import Principal
from app.deps import ContainerDep, PrincipalDep
from app.logging import get_logger
from app.repositories import conversations as conv_repo
from app.repositories.models import User
from app.services.rate_limit import client_ip
from app.settings import AppEnv, AuthProvider

router = APIRouter(prefix="/auth", tags=["auth"])
log = get_logger(__name__)

ANON_RATE_MESSAGE = "접속 요청이 너무 많습니다. 잠시 뒤 다시 시도해 주세요."

_EMAIL = r"^[^@\s]+@[^@\s]+\.[^@\s]+$"


class DevLoginRequest(BaseModel):
    email: str = Field(pattern=_EMAIL, max_length=200)


class UserOut(BaseModel):
    id: str
    email: str
    role: str
    level: Level | None = None


class ProfileUpdate(BaseModel):
    level: Level


def _out(user: User) -> UserOut:
    return UserOut(
        id=str(user.id),
        email=user.email,
        role=user.role,
        level=Level(user.level) if user.level else None,
    )


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"  # noqa: S105 (OAuth 토큰 종류)
    user: UserOut


@router.post("/dev-login", response_model=TokenResponse)
async def dev_login(body: DevLoginRequest, c: ContainerDep) -> TokenResponse:
    s = c.settings
    if s.app_env is not AppEnv.LOCAL or s.auth_provider is not AuthProvider.LOCAL:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not Found")
    email = body.email.strip().lower()
    role = "admin" if email in {e.lower() for e in s.admin_emails} else "user"
    async with c.maker() as session:
        user = await conv_repo.upsert_user(session, email, role)
    token = c.auth.issue(Principal(user_id=user.id, email=user.email, role=user.role))
    return TokenResponse(access_token=token, user=_out(user))


@router.post("/anonymous", response_model=TokenResponse)
async def anonymous(request: Request, c: ContainerDep) -> TokenResponse:
    """로그인 없는 접근: 브라우저마다 새 익명 사용자와 토큰(30일)을 준다. 기본은 꺼져 있다(404).

    하는 일이 '새 사용자 만들기'뿐이라 요청 본문이 없다. 반복 발급은 IP별로 1시간에
    ANON_ISSUE_LIMIT_PER_HOUR개까지다(API 메모리에서 세고 IP는 저장하지 않는다).
    """
    s = c.settings
    if not s.anon_access_enabled or s.auth_provider is not AuthProvider.LOCAL:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not Found")
    if s.anon_issue_limit_per_hour:
        ip = client_ip(request, s.trusted_proxies)
        retry_after = c.anon_issue_limiter.hit(ip, s.anon_issue_limit_per_hour)
        if retry_after is not None:
            log.info("anon_issue_rate_limited", retry_after=retry_after)  # IP는 남기지 않는다
            raise HTTPException(
                status.HTTP_429_TOO_MANY_REQUESTS,
                ANON_RATE_MESSAGE,
                headers={"Retry-After": str(retry_after)},
            )
    async with c.maker() as session:
        user = await conv_repo.create_anonymous_user(session)
    token = c.auth.issue(
        Principal(user_id=user.id, email=user.email, role=user.role),
        ttl=timedelta(minutes=s.anon_jwt_ttl_minutes),
    )
    return TokenResponse(access_token=token, user=_out(user))


@router.get("/me", response_model=UserOut)
async def me(principal: PrincipalDep, c: ContainerDep) -> UserOut:
    async with c.maker() as session:
        user = await conv_repo.get_user(session, principal.user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "사용자를 찾을 수 없습니다")
    return _out(user)


@router.patch("/me", response_model=UserOut)
async def update_me(body: ProfileUpdate, principal: PrincipalDep, c: ContainerDep) -> UserOut:
    async with c.maker() as session:
        user = await conv_repo.set_user_level(session, principal.user_id, body.level.value)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "사용자를 찾을 수 없습니다")
    return _out(user)
