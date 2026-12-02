"""질문 수 상한의 카운트.

- 하루 질문 상한(D13): 서비스 전체 질문 수를 한국 시간 날짜별로 센다. 익명 사용자는 누구나 새로
  받을 수 있어 사용자별이 아니라 서비스 전체로 센다.
- 사용자별 분당 상한: 한 사용자가 몰아서 물어 하루 상한을 혼자 다 쓰지 않게, 사용자마다 최근
  N초의 질문 시각을 센다(슬라이딩 창).

둘 다 DB에 두어 API 재시작·복제본 증가에도 같은 값을 본다.
"""

import math
import uuid
from datetime import UTC, date, datetime, timedelta, timezone

from sqlalchemy import func, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories.models import DailyQuestionCount

# 한국 시간은 서머타임이 없어 고정 오프셋으로 쓴다(컨테이너의 시간대 데이터에 기대지 않는다).
KST = timezone(timedelta(hours=9))


def kst_today(now: datetime | None = None) -> date:
    return (now or datetime.now(UTC)).astimezone(KST).date()


async def count_question(session: AsyncSession, *, day: date, limit: int) -> bool:
    """그날 질문 수를 1 올리고 True를 돌려준다. 이미 상한(limit)에 닿았으면 올리지 않고 False.

    한 문장(INSERT … ON CONFLICT DO UPDATE … WHERE count < limit)이라 동시 요청·여러 API
    인스턴스에서도 상한을 넘겨 세지 않는다.
    """
    stmt = (
        insert(DailyQuestionCount)
        .values(day=day, count=1)
        .on_conflict_do_update(
            index_elements=[DailyQuestionCount.day],
            set_={"count": DailyQuestionCount.count + 1, "updated_at": func.now()},
            where=DailyQuestionCount.count < limit,
        )
        .returning(DailyQuestionCount.count)
    )
    counted = (await session.execute(stmt)).scalar_one_or_none()
    await session.commit()
    return counted is not None


# 한 문장(INSERT … ON CONFLICT DO UPDATE … WHERE)이라 같은 사용자의 동시 요청도 행 잠금으로
# 차례로 처리되어 상한을 넘겨 세지 않는다. 창 밖 시각은 이때 함께 지운다(행 크기 ≤ 상한).
# 시각은 DB의 now()로 통일한다(복제본마다 시계가 조금 달라도 같은 기준).
_HIT_SQL = text(
    """
    INSERT INTO user_rate_windows AS w (user_id, hits) VALUES (:user_id, ARRAY[now()])
    ON CONFLICT (user_id) DO UPDATE SET hits = ARRAY(
        SELECT h FROM unnest(w.hits) AS h
        WHERE h > now() - make_interval(secs => :window) ORDER BY h
    ) || now()
    WHERE (
        SELECT count(*) FROM unnest(w.hits) AS h WHERE h > now() - make_interval(secs => :window)
    ) < :limit
    RETURNING 1
    """
)
_RETRY_SQL = text(
    """
    SELECT EXTRACT(EPOCH FROM min(h) + make_interval(secs => :window) - now())
    FROM user_rate_windows AS w, unnest(w.hits) AS h
    WHERE w.user_id = :user_id AND h > now() - make_interval(secs => :window)
    """
)


async def hit_user_window(
    session: AsyncSession, *, user_id: uuid.UUID, limit: int, window_seconds: int
) -> int | None:
    """사용자의 질문 1건을 창에 넣고 None을 돌려준다.

    최근 window_seconds초에 이미 limit건이 있으면 넣지 않고(거절은 세지 않는다) 다시 물을 수
    있을 때까지의 초(1 이상, 올림)를 돌려준다.
    """
    params = {"user_id": user_id, "limit": limit, "window": window_seconds}
    counted = (await session.execute(_HIT_SQL, params)).scalar_one_or_none()
    if counted is not None:
        await session.commit()
        return None
    remaining = (await session.execute(_RETRY_SQL, params)).scalar_one_or_none()
    await session.rollback()
    return max(1, math.ceil(float(remaining or 0)))
