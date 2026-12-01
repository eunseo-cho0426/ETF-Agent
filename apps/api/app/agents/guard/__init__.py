"""컴플라이언스 가드 v1: ① 룰 → ② 검증 모델 → ③ 고위험 템플릿(그래프에서 분기). # P1-AG-06"""

from app.agents.guard.judge import judge
from app.agents.guard.rules import DocEvidence, check_rules, split_prior
from app.agents.state import AgentDeps, GuardResult, NumberEvidence


async def run_guard(
    deps: AgentDeps,
    *,
    body: str,
    intents: list[str],
    included_disclaimers: list[str],
    required_disclaimers: list[str],
    evidence: list[str],
    number_evidence: NumberEvidence,
    products: tuple[str, ...] = (),
    product_scope: bool = False,
    generated: bool,
    question: str = "",
    grounded: bool = True,
) -> GuardResult:
    """evidence는 검증 모델용 전체 근거, number_evidence는 숫자 대조용(DB·문서·앞선 답변 구분).

    products는 DB에 있는 ETF의 이름·별칭(compact)·종목코드, product_scope는 특정 ETF를 묻는 질문인지다.
    """
    prior_db, prior_docs = split_prior(number_evidence.prior, products)
    reasons = check_rules(
        body,
        included_disclaimers=included_disclaimers,
        required_disclaimers=required_disclaimers,
        evidence=number_evidence.db + prior_db,
        docs=DocEvidence(number_evidence.docs + prior_docs, products, product_scope),
        # 질문에 나온 수치·날짜는 근거로 본다(숫자 대조)
        question=question,
        # 근거 없는 일반 대화 답변은 대조할 근거가 없어 수치 검사를 하지 않는다.
        check_numbers=grounded,
    )
    if reasons:  # 룰에서 걸리면 검증 모델을 부르지 않는다(지연·비용 절감)
        return GuardResult(passed=False, reasons=reasons)
    if not grounded:  # 검증 모델은 '근거 대비' 판정이라 일반 대화에는 쓰지 않는다
        return GuardResult(passed=True, reasons=["note:judge_skipped_ungrounded"])
    if not generated:  # DB 표·목록만으로 된 답변은 검증 모델 대상이 아니다
        return GuardResult(passed=True, reasons=["note:judge_skipped_deterministic"])
    judge_reasons, verdict = await judge(
        deps.llm,
        model=deps.settings.judge_model_name,
        answer=body,
        evidence=evidence,
        intent="+".join(str(i) for i in intents) or None,
    )
    failed = [r for r in judge_reasons if not r.startswith("note:")]
    return GuardResult(passed=not failed, reasons=judge_reasons, judge=verdict)


__all__ = ["run_guard"]
