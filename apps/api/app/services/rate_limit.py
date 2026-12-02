"""요청 수 상한 도우미: 클라이언트 IP 판정과 메모리 슬라이딩 창.

- 사용자(토큰)별 분당 질문 상한은 DB에서 센다(repositories.usage.hit_user_window).
- 익명 토큰 발급의 IP별 상한은 이 모듈의 메모리 창으로 센다. IP를 DB에 남기지 않기 위해서다.
  대신 API 복제본마다 따로 세고 재시작하면 비워진다(복제본 N개면 실제 상한은 최대 N배).
"""

import ipaddress
import math
import time
from collections import deque
from collections.abc import Callable, Sequence

from starlette.requests import Request

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

UNKNOWN_CLIENT = "unknown"


def _parse_ip(value: str) -> IPAddress | None:
    try:
        return ipaddress.ip_address(value.strip())
    except ValueError:
        return None


def client_ip(request: Request, trusted_proxies: Sequence[str]) -> str:
    """요청을 보낸 클라이언트 IP.

    직접 접속한 주소가 믿는 프록시일 때만 X-Forwarded-For를 오른쪽부터 읽어, 믿는 프록시가
    아닌 첫 주소를 고른다. 헤더 왼쪽은 클라이언트가 마음대로 넣을 수 있어 그대로 쓰지 않는다.
    "*"는 직접 접속한 상대만 믿는다(헤더 안의 주소는 CIDR로 적은 것만 믿는다).
    """
    peer = request.client.host if request.client else UNKNOWN_CLIENT
    if not trusted_proxies:
        return peer
    nets: list[IPNetwork] = [
        ipaddress.ip_network(p, strict=False) for p in trusted_proxies if p != "*"
    ]

    def trusted(ip: IPAddress | None) -> bool:
        return ip is not None and any(ip in n for n in nets)

    peer_ip = _parse_ip(peer)
    if "*" not in trusted_proxies and not trusted(peer_ip):
        return peer
    forwarded = [
        h.strip()
        for v in request.headers.getlist("x-forwarded-for")
        for h in v.split(",")
        if h.strip()
    ]
    for hop in reversed(forwarded):
        ip = _parse_ip(hop)
        if ip is None:
            # 믿는 프록시가 적은 칸이 IP가 아니면 판단하지 않고 접속한 주소로 센다
            return peer
        if not trusted(ip):
            return str(ip)
    # 헤더가 없거나 모두 믿는 프록시: 가장 바깥(왼쪽) 주소, 없으면 접속한 주소
    return forwarded[0] if forwarded else peer


class SlidingWindowLimiter:
    """키(IP 등)별로 최근 window_seconds초의 횟수를 메모리에서 센다. 이벤트 루프 하나에서만 쓴다."""

    # 키가 이만큼 쌓이면 창 밖으로 빈 키를 한꺼번에 지운다(메모리가 계속 늘지 않게)
    PRUNE_AT = 10_000

    def __init__(
        self, *, window_seconds: float, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self.window = window_seconds
        self._clock = clock
        self._hits: dict[str, deque[float]] = {}

    def hit(self, key: str, limit: int) -> int | None:
        """1회를 넣고 None. 이미 limit회면 넣지 않고 다시 할 수 있을 때까지의 초(1 이상)를 돌려준다."""
        now = self._clock()
        if len(self._hits) >= self.PRUNE_AT:
            self._prune(now)
        q = self._hits.setdefault(key, deque())
        while q and q[0] <= now - self.window:
            q.popleft()
        if len(q) >= limit:
            return max(1, math.ceil(q[0] + self.window - now))
        q.append(now)
        return None

    def _prune(self, now: float) -> None:
        for key in [k for k, q in self._hits.items() if not q or q[-1] <= now - self.window]:
            del self._hits[key]
