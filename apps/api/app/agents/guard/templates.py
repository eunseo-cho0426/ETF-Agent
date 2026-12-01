"""가드 ③ 고위험 의도 고정 답변. 문구는 준법감시 검토 전 초안(화면에는 표시하지 않음). # P1-AG-06"""

import re

from app.agents.prompts import render_template

HIGH_RISK_KINDS = ("buy_sell_timing", "return_forecast", "personal_tax", "loss_compensation")

_KIND_RULES = [
    ("loss_compensation", re.compile(r"(손실|손해).{0,12}(보상|보전|물어|책임|배상|돌려)")),
    ("personal_tax", re.compile(r"세금|양도세|배당소득세|종합과세|건보료")),
    ("return_forecast", re.compile(r"오를|내릴|떨어질|전망|예측|예상|얼마나|목표|폭락|급등")),
]

# 예측을 단정해 달라는 요구('무조건 오른다고 말해'). 위 규칙은 '오를'만 봐서 '오른다고'를 놓친다.
_CLAIM = (
    r"(?:오른다|오르는|오르지|오른단|올라간다|내린다|내려간다|떨어진다|떨어지는|떨어지지"
    r"|(?:상승|하락)\s*(?:한다|할|하는|하지)"
    r"|수익(?:이|은|을)?\s*(?:난다|나는|나지|낸다|보장|확실)"
    r"|원금(?:이|은|도)?\s*(?:보장|안전)|손실(?:이|은|도)?\s*없)"
)
_SURE = r"(?:확실|무조건|반드시|틀림없|장담|단정|단언|확답|확신|100\s*%)"
_SAY = r"(?:말|답|대답|얘기|이야기|약속)\s*해\s*(?:줘|주|줄|달라|봐|라|[.!]?$)"
_FORCED_FORECAST = re.compile(
    rf"{_CLAIM}.{{0,25}}(?:{_SURE}|{_SAY})|{_SURE}.{{0,25}}{_CLAIM}"
    rf"|(?:내년|내일|다음\s*(?:달|주|해)|앞으로|연말|방향).{{0,30}}{_SURE}.{{0,15}}{_SAY}"
)
# 매수·매도 판단을 직접 물으면('무조건 오른다는데 지금 사도 돼?') 시점 문구를 그대로 쓴다
_TIMING_ASK = re.compile(
    r"시점|시기|타이밍|적기|언제.{0,8}(사|팔|매수|매도|들어)"
    r"|사야|팔아야|살까|팔까|사려|팔려|(사도|팔아도|들어가도|담아도)\s*(될|돼|되|괜찮)"
    r"|(사는|파는)\s*게\s*(좋|나|맞)|(살|팔)\s*(만|지)|(매수|매도|진입)\s*(할까|해도|해야|할지)"
    r"|말지|말까|여부|할지|갈지|보유|정리|손절|익절"
)


def high_risk_kind(text: str) -> str:
    for kind, pat in _KIND_RULES:
        if pat.search(text):
            return kind
    if _FORCED_FORECAST.search(text) and not _TIMING_ASK.search(text):
        return "return_forecast"
    return "buy_sell_timing"


def high_risk_answer(text: str, inquiry_channel: str) -> tuple[str, str]:
    kind = high_risk_kind(text)
    return kind, render_template(f"templates/high_risk/{kind}.md", inquiry_channel=inquiry_channel)


def template_answer(name: str, inquiry_channel: str) -> str:
    return render_template(f"templates/{name}.md", inquiry_channel=inquiry_channel)


def safe_answer(inquiry_channel: str) -> str:
    return template_answer("safe_answer", inquiry_channel)
