"""async functions, keyword-only parameters and the fix-proposal cap."""
import pytest

from src.agents.fix_proposal import FIX_TEMPLATES, MAX_PROPOSALS, fix_proposal_agent
from src.agents.state import CodeIssue
from src.agents.static_analysis import _analyze_python_ast


def kinds(code):
    return [i["type"] for i in _analyze_python_ast(code)]


def find(code, kind):
    return [i for i in _analyze_python_ast(code) if i["type"] == kind]


# ── async def ─────────────────────────────────────────────────────────────────────

def test_async_function_with_too_many_args_is_flagged():
    assert "too_many_args" in kinds("async def h(a, b, c, d, e, f, g, h):\n    pass\n")


def test_async_function_with_mutable_default_is_flagged():
    assert "mutable_default_arg" in kinds("async def h(items=[]):\n    pass\n")


def test_async_function_with_normal_args_is_clean():
    assert kinds("async def h(a, b, c=None):\n    return a\n") == []


def test_methods_in_async_classes_are_covered_too():
    code = "class A:\n    async def m(self, a, b, c, d, e, f, g):\n        pass\n"
    assert "too_many_args" in kinds(code)


# ── argument counting ────────────────────────────────────────────────────────────

def test_keyword_only_arguments_count():
    code = "def f(a, b, c, d, *, e, f, g, h):\n    pass\n"
    (issue,) = find(code, "too_many_args")
    assert "8 arguments" in issue["msg"]


def test_positional_only_arguments_count():
    code = "def f(a, b, c, d, /, e, f, g, h, i):\n    pass\n"
    (issue,) = find(code, "too_many_args")
    assert "9 arguments" in issue["msg"]


def test_exactly_seven_arguments_is_fine():
    assert "too_many_args" not in kinds("def f(a, b, c, d, *, e, f, g):\n    pass\n")


# ── mutable defaults ─────────────────────────────────────────────────────────────

def test_keyword_only_mutable_default_is_flagged():
    (issue,) = find("def f(*, opts={}):\n    pass\n", "mutable_default_arg")
    assert "opts" in issue["msg"]


def test_keyword_only_without_default_is_not_confused_with_a_default():
    assert kinds("def f(*, a, b=None):\n    pass\n") == []


def test_positional_only_mutable_default_is_flagged():
    assert "mutable_default_arg" in kinds("def f(a=[], /):\n    pass\n")


def test_factory_call_defaults_are_flagged():
    (issue,) = find("def f(a=list(), b=dict(), c=set(), d=1):\n    pass\n", "mutable_default_arg")
    assert all(name in issue["msg"] for name in "abc") and "d" not in issue["msg"].split(":")[-1]


def test_comprehension_defaults_are_flagged():
    assert "mutable_default_arg" in kinds("def f(a=[i for i in range(3)]):\n    pass\n")


def test_immutable_defaults_are_not_flagged():
    code = "def f(a=None, b=(), c='x', d=1, e=frozenset(), f=tuple()):\n    pass\n"
    assert "mutable_default_arg" not in kinds(code)


def test_only_the_mutable_parameter_among_several_defaults_is_named():
    (issue,) = find("def f(a=1, b=[], c=None):\n    pass\n", "mutable_default_arg")
    assert issue["msg"].endswith(": b")


def test_several_mutable_defaults_are_one_finding_naming_all_of_them():
    found = find("def process_data(data=[], config={}):\n    pass\n", "mutable_default_arg")
    assert len(found) == 1
    assert "data" in found[0]["msg"] and "config" in found[0]["msg"]


def test_nested_functions_are_each_checked():
    code = "def outer():\n    def inner(x=[]):\n        pass\n    return inner\n"
    (issue,) = find(code, "mutable_default_arg")
    assert "inner" in issue["msg"] and issue["line"] == 2


# ── fix proposals: the cap is on proposals, not on issues examined ───────────────

def make_issue(issue_type, severity="critical", title=None):
    return CodeIssue(
        agent="security", issue_type=issue_type, severity=severity, line_number=1,
        title=title or issue_type, description="d",
    )


def make_state(issues):
    return {"job_id": "j", "filename": "a.py", "language": "python", "code": "", "issues": issues,
            "fix_proposals": [], "total_cost_usd": 0.0, "review_summary": "", "severity_counts": {},
            "completed": False}


@pytest.mark.asyncio
async def test_repeated_findings_of_one_kind_do_not_hide_later_kinds():
    issues = [make_issue("hardcoded_password", title=f"pw {i}") for i in range(5)]
    issues.append(make_issue("eval_usage", "high"))
    result = await fix_proposal_agent(make_state(issues))
    assert [p.issue_title for p in result["fix_proposals"]] == ["pw 0", "eval_usage"]


@pytest.mark.asyncio
async def test_findings_without_a_template_do_not_use_up_the_cap():
    issues = [make_issue("exec_usage", "high", title=f"exec {i}") for i in range(6)]
    issues.append(make_issue("shell_injection", "high"))
    result = await fix_proposal_agent(make_state(issues))
    assert [p.issue_title for p in result["fix_proposals"]] == ["shell_injection"]


@pytest.mark.asyncio
async def test_low_severity_findings_do_not_use_up_the_cap():
    issues = [make_issue("weak_hash", "medium", title=f"m{i}") for i in range(6)]
    issues.append(make_issue("eval_usage", "high"))
    result = await fix_proposal_agent(make_state(issues))
    assert len(result["fix_proposals"]) == 1


@pytest.mark.asyncio
async def test_the_cap_still_limits_proposals():
    types = list(FIX_TEMPLATES)[:MAX_PROPOSALS + 3]
    result = await fix_proposal_agent(make_state([make_issue(t) for t in types]))
    assert len(result["fix_proposals"]) == MAX_PROPOSALS
    assert [p.issue_title for p in result["fix_proposals"]] == types[:MAX_PROPOSALS]
