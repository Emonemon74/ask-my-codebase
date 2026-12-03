"""The retrieval gate's pass/fail rule (the measurement itself runs in the eval workflow)."""

import ci_gate

BASE = {"single_questions": 27, "single_top5": 18, "single_top1": 4, "multi_pieces": 14, "multi_pieces_top8": 9}


def check(**now) -> bool:
    return ci_gate.compare({**BASE, **now}, BASE, allowed=1)[0]


def test_unchanged_and_gains_pass():
    assert check() and check(single_top5=20, multi_pieces_top8=12)


def test_one_question_worse_is_tolerated_two_is_not():
    assert check(single_top5=17) and not check(single_top5=16)
    assert check(multi_pieces_top8=8) and not check(multi_pieces_top8=7)
    assert not check(single_top1=2)  # first place is gated too (a real break once hid there)


def test_report_marks_each_row():
    ok, rows = ci_gate.compare({**BASE, "single_top5": 15, "single_top1": 6}, BASE, allowed=1)
    assert not ok and rows[0].startswith("| ❌") and rows[1].startswith("| ⬆️") and rows[2].startswith("| ✅")
