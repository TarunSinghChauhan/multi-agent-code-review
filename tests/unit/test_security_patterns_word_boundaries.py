"""eval/exec checks flag the builtins, not every name that happens to end in eval or exec."""
import pytest

from src.agents.security import SECURITY_PATTERNS, _pattern_scan


def types_for(code: str) -> list[str]:
    return [i.issue_type for i in _pattern_scan(code)]


@pytest.mark.parametrize("code", [
    "x = eval(user_input)",
    "y = eval (user_input)",
    "if ok: eval(s)",
    "z = builtins.eval(s)",
    "result = [eval(s) for s in rows]",
])
def test_the_eval_builtin_is_still_reported(code):
    assert "eval_usage" in types_for(code)


@pytest.mark.parametrize("code", [
    "exec(code)",
    "exec (code, globals())",
    "builtins.exec(code)",
    "if ok: exec(src)",
])
def test_the_exec_builtin_is_still_reported(code):
    assert "exec_usage" in types_for(code)


@pytest.mark.parametrize("code", [
    "data = ast.literal_eval(text)",
    "data = literal_eval(text)",
    "model.eval()",
    "docs = retrieval(query)",
    "df.eval('a + b')",
    "def evaluate(x): return x",
])
def test_names_that_only_end_in_eval_are_not_the_builtin(code):
    assert "eval_usage" not in types_for(code)


@pytest.mark.parametrize("code", [
    "proc = await asyncio.create_subprocess_exec('ls', '-l')",
    "cur.execute(sql)",
    "pool.apply_exec(job)",
])
def test_names_that_only_end_in_exec_are_not_the_builtin(code):
    assert "exec_usage" not in types_for(code)


def test_the_fix_the_check_recommends_is_not_itself_reported():
    eval_check = next(c for c in SECURITY_PATTERNS if c["type"] == "eval_usage")
    assert "literal_eval" in eval_check["suggestion"]
    assert _pattern_scan("result = ast.literal_eval(user_input)") == []


def test_the_reported_line_number_is_still_the_line_with_the_call():
    code = "import ast\nok = ast.literal_eval(a)\nbad = eval(b)\n"
    issues = [i for i in _pattern_scan(code) if i.issue_type == "eval_usage"]
    assert [i.line_number for i in issues] == [3]
