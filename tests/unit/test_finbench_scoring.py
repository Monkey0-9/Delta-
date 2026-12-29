import pytest

from finance_model.finbench import BenchCase, FINBench


def test_missing_keyword_criteria_requires_exact_answer():
    benchmark = FINBench([BenchCase("arithmetic", "quant", "What is 2+2?", "4")])
    assert benchmark.run(lambda _: " 4 ")[0].passed
    for answer in ("unrelated", "", "5"):
        score = benchmark.run(lambda _, a=answer: a)[0]
        assert not score.passed
        assert score.evidence_score == 0


@pytest.mark.parametrize("terms", [("",), ("  ",), (None,)])
def test_empty_keyword_cannot_award_automatic_pass(terms):
    with pytest.raises(ValueError, match="required terms"):
        FINBench([BenchCase("bad", "quant", "Question", "Answer", required_terms=terms)])


def test_empty_reference_answer_rejected():
    with pytest.raises(ValueError, match="expected answers"):
        FINBench([BenchCase("bad", "quant", "Question", " ")])
