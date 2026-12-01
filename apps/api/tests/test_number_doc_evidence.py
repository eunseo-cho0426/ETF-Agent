"""숫자 대조의 문서 근거: 개념 예시 숫자는 검색된 문서에 있으면 통과, ETF 상품 수치는 DB 값으로만 대조."""

import json

import pytest

from app.agents import faq
from app.agents.graph import run_graph
from app.agents.guard.rules import DocEvidence, split_prior, ungrounded_numbers
from app.agents.prompts import load_text
from app.agents.state import AgentDeps
from app.llm.fake import FakeLLM
from app.rag.retriever import RetrievedChunk

# 누가 봐도 가짜인 테스트용 문서 조각
DOC = (
    "[샘플] 괴리율 계산 예시. 예를 들어 NAV가 10,000원이고 시장가격이 10,070원이면 괴리율은 0.7%입니다. "
    "지수가 3% 오르면 배수형은 약 6% 오르도록 설계됩니다. "
    "보수율이 연 0.77%인 펀드를 가정합니다. 2031-03-05부터 제도가 바뀝니다."
)
PRODUCTS = ("900010", "샘플코스피200")
TABLE = (
    "| 항목 | 샘플 코스피200 |\n| --- | --- |\n| 총보수 | 연 0.0450% |\n"
    "| 순자산 | 178,500,000,000원 |\n기준일: 2026-11-11"
)


def check(
    answer: str,
    *,
    question: str = "괴리율 계산을 예시로 보여줘",
    evidence: tuple[str, ...] = (),
    scope: bool = False,
    doc: str = DOC,
) -> list[str]:
    docs = DocEvidence([doc], PRODUCTS, product_scope=scope)
    return ungrounded_numbers(answer, list(evidence), question, docs)


@pytest.fixture
def example_doc(monkeypatch: pytest.MonkeyPatch) -> None:
    async def search(*args, **kwargs) -> list[RetrievedChunk]:
        return [RetrievedChunk(1, 1, "[샘플] 예시 문서", "예시", DOC, 1.0, 1.0, 1.0)]

    monkeypatch.setattr(faq, "hybrid_search", search)


# ---------- 그래프 전체(fake LLM) ----------
async def test_example_number_in_document_passes(
    deps: AgentDeps, fake_llm: FakeLLM, example_doc: None
) -> None:
    """(a) 문서에 있는 예시 숫자."""
    fake_llm.push("classify", json.dumps({"intents": ["faq"]}))
    fake_llm.push(
        "answer", "NAV가 10,000원인데 시장가격이 10,070원이라면 괴리율은 0.7%가 돼요. [1]"
    )
    st = await run_graph(deps, request_id="t", query="괴리율 계산을 예시로 보여줘")
    assert st["intents"] == ["faq"]
    assert st["verdict"] == "pass"
    assert "10,070원" in st["answer"]


async def test_invented_example_number_is_blocked(
    deps: AgentDeps, fake_llm: FakeLLM, example_doc: None
) -> None:
    """(b) 문서에 없는, LLM이 지어낸 예시 숫자."""
    bad = "NAV가 20,000원인데 시장가격이 20,500원이라면 괴리율은 2.5%가 돼요. [1]"
    fake_llm.push("classify", json.dumps({"intents": ["faq"]}))
    fake_llm.push("answer", bad, bad)
    st = await run_graph(deps, request_id="t", query="괴리율 계산을 예시로 보여줘")
    assert st["verdict"] == "blocked"
    assert "ungrounded_number:20500원" in st["guard_history"][0]
    assert "20,500원" not in st["answer"]


async def test_example_is_rewritten_without_numbers(
    deps: AgentDeps, fake_llm: FakeLLM, example_doc: None
) -> None:
    fake_llm.push("classify", json.dumps({"intents": ["faq"]}))
    fake_llm.push(
        "answer",
        "시장가격이 20,500원이라면 괴리율은 2.5%예요. [1]",
        "시장가격이 NAV보다 높으면 괴리율은 양수예요. [1]",
    )
    st = await run_graph(deps, request_id="t", query="괴리율 계산을 예시로 보여줘")
    assert st["verdict"] == "pass_after_retry"


@pytest.mark.parametrize("intents", [["etf_info", "faq"], ["faq"]])
@pytest.mark.parametrize(
    "bad",
    [
        "샘플 코스피200의 총보수는 연 0.77%입니다. [1]",
        "총보수는 연 0.77%입니다. [1]",  # 주어를 뺀 문장
    ],
)
async def test_product_number_from_document_is_blocked(
    deps: AgentDeps, fake_llm: FakeLLM, example_doc: None, intents: list[str], bad: str
) -> None:
    """(c) 상품 수치가 DB와 다르면 문서에 같은 숫자가 있어도 막는다(문서만 검색한 질문도 같다)."""
    fake_llm.push("classify", json.dumps({"intents": intents}))
    fake_llm.push("answer", bad, bad)
    st = await run_graph(deps, request_id="t", query="샘플 코스피200 총보수와 보수의 뜻을 알려줘")
    assert st["intents"] == intents
    assert "0.77%" in DOC
    assert st["verdict"] == "blocked"
    assert "ungrounded_number:0.77%" in st["guard_history"][0]


async def test_document_number_does_not_become_product_number_next_turn(
    deps: AgentDeps, fake_llm: FakeLLM, example_doc: None
) -> None:
    """개념 답변에 나온 문서 숫자를 다음 턴에 상품 수치로 쓰면 막는다(앞선 답변도 근거로 쓰인다)."""
    history = [
        {"role": "user", "content": "보수의 뜻을 예시로 알려줘"},
        {"role": "assistant", "content": "보수율이 연 0.77%인 펀드를 생각해요.", "intent": "faq"},
    ]
    bad = "샘플 코스피200의 총보수는 연 0.77%입니다."
    fake_llm.push("classify", json.dumps({"intents": ["etf_info"]}))
    fake_llm.push("answer", bad)
    st = await run_graph(
        deps, request_id="t", query="샘플 코스피200 총보수 알려줘", history=history
    )
    assert "ungrounded_number:0.77%" in st["guard_history"][0]
    assert "0.77%" not in st["answer"]


async def test_followup_about_previous_product_is_blocked(
    deps: AgentDeps, fake_llm: FakeLLM, example_doc: None
) -> None:
    """상품명 없이 직전 상품을 잇는 후속 질문은, 문서만 검색했어도 상품 질문으로 본다."""
    history = [
        {"role": "user", "content": "샘플 코스피200 알려줘"},
        {"role": "assistant", "content": TABLE, "intent": "etf_info"},
    ]
    bad = "연 0.77%입니다. [1]"
    fake_llm.push("classify", json.dumps({"intents": ["faq"]}))
    fake_llm.push("answer", bad, bad)
    st = await run_graph(
        deps,
        request_id="t",
        query="그건 왜 그래?",
        history=history,
        context_tickers=["900010"],
    )
    assert st["intents"] == ["faq"] and st["number_evidence"].docs  # 문서를 근거로 쓴 경로
    assert st["verdict"] == "blocked"
    assert "ungrounded_number:0.77%" in st["guard_history"][0]


# ---------- 구분 규칙 ----------
def test_document_values_use_same_rounding_and_unit_rules() -> None:
    doc = "예를 들어 순자산이 178,500,000,000원이고 비용이 0.0099%인 펀드를 가정합니다."
    assert check("순자산이 1,785억 원이라면 비용 0.01%는 얼마일까요?", doc=doc) == []
    assert check("순자산이 1,875억 원이라면?", doc=doc) == ["1875억"]
    assert check("비용이 0.01%라면?", doc="비용이 0.0062%인 펀드") == ["0.01%"]


@pytest.mark.parametrize(
    "answer",
    [
        "샘플 코스피200의 총보수는 0.77%입니다.",
        "900010의 총보수는 0.77%입니다.",
        "KODEX 가짜상품의 총보수는 0.77%입니다.",  # DB에 없는 상품도 브랜드로 안다
        "샘플 코스피200은 대표 상품입니다. 총보수는 0.77%입니다.",
        "샘플 코스피200의 총보수는 다음과 같습니다.\n- 연 0.77%",
        "샘플 코스피200입니다. 예를 들어 총보수가 0.77%라면 낮은 편입니다.",
        "샘플 코스피200입니다. 예를 들어 이 상품은 0.77% 정도입니다.",
        "예를 들어 샘플 코스피200은 0.77%입니다.",
        "샘플 코스피200과 비교하면 0.77%입니다.",  # '비교하면'은 가정이 아니다
    ],
)
def test_product_claims_ignore_document_numbers(answer: str) -> None:
    assert check(answer, evidence=(TABLE,)) == ["0.77%"]


def test_product_values_in_db_still_pass() -> None:
    answer = "샘플 코스피200의 총보수는 연 0.045%, 순자산은 1,785억 원입니다."
    assert check(answer, evidence=(TABLE,), scope=True) == []


def test_general_example_passes_in_product_question() -> None:
    answer = "총보수는 연 0.045%입니다. 지수가 3% 오르면 배수형은 약 6% 오릅니다."
    assert check(answer, evidence=(TABLE,), scope=True) == []
    # 문서에 없는 예시 숫자는 예시 문장이어도 막는다
    assert check("지수가 4% 오르면 약 8% 오릅니다.", scope=True) == ["4%", "8%"]


def test_per_unit_wording_passes_in_product_question() -> None:
    assert check("NAV는 1좌당 순자산가치입니다.", scope=True, doc="1좌당 순자산가치") == []
    assert check("NAV는 1좌당 10,070원입니다.", scope=True, doc=f"1좌당 {DOC}") == ["10070원"]


def test_document_dates() -> None:
    # 제도·전환 시점 같은 설명의 날짜는 상품 질문에서도 문서를 근거로 인정한다
    assert check("샘플 코스피200은 2031-03-05부터 분배형으로 바뀝니다.", scope=True) == []
    assert check("2031-03-06부터 바뀝니다.") == ["2031-03-06"]
    # 상품 수치의 기준일·상장일은 DB 날짜만 인정한다
    for answer in (
        "총보수는 2031-03-05 기준입니다.",
        "기준일은 2031-03-05입니다.",
        "상장일은 2031-03-05입니다.",
    ):
        assert check(answer, evidence=(TABLE,), scope=True) == ["2031-03-05"]
    assert check("분배금 지급기준일은 2031-03-05입니다.", scope=True) == []


def test_position_is_kept_after_citation_and_ticker() -> None:
    # 인용 번호·종목코드를 지워도 수치가 속한 문장이 밀리지 않는다
    example = "지수가 3% 오르면 약 6% 오릅니다. [1]"
    claim = "샘플 코스피200(900010)은 6% 상품입니다."
    assert check(f"{example} {claim}") == ["6%"]
    assert check(f"샘플 코스피200(900010)입니다. [1][1] {example}") == []


def test_split_prior_keeps_db_values_only_as_product_evidence() -> None:
    concept = ("보수율이 연 0.77%인 펀드를 생각해요.", False)
    product = (
        "샘플 코스피200의 총보수는 연 0.045%입니다. 지수가 3% 오르면 약 6% 오릅니다.\n"
        "2031-03-05부터 분배형입니다.\n기준일: 2026-11-11",
        False,
    )
    table = ("| 괴리율 | 0.23% | 2026-11-10 |", True)
    db, docs = split_prior([concept, product, table], PRODUCTS)
    joined = " ".join(db)
    assert all(v in joined for v in ("0.045%", "2026-11-11", "0.23%", "2026-11-10"))
    assert not any(v in joined for v in ("0.77%", "3%입", "6%", "2031-03-05"))
    assert docs == [concept[0], product[0], table[0]]


def test_prompt_limits_example_numbers_to_documents() -> None:
    rules = load_text("system/answer_rules.md")
    assert "예시·비유에 쓰는 숫자" in rules and "숫자 없이 말로 설명한다" in rules
