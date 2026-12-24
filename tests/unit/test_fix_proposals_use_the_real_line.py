"""A fix proposal shows the user's own flagged line, not a canned template."""
import pytest

from src.agents.fix_proposal import FIX_TEMPLATES, GENERIC_NOTE, fix_proposal_agent
from src.agents.state import CodeIssue


def issue(issue_type, line, severity="critical", title="T"):
    return CodeIssue(agent="security", issue_type=issue_type, severity=severity,
                     line_number=line, title=title, description="d")


async def propose(code, *issues):
    state = {"job_id": "j", "filename": "a.py", "language": "python", "code": code,
             "issues": list(issues), "fix_proposals": [], "total_cost_usd": 0.0,
             "review_summary": "", "severity_counts": {}, "completed": False, "warnings": []}
    return (await fix_proposal_agent(state))["fix_proposals"]


CASES = [
    ("hardcoded_password", 'password = "hunter2"  # prod', 'password = os.environ.get("PASSWORD")  # prod'),
    ("hardcoded_password", "    DB_PASSWORD = 'x'", 'DB_PASSWORD = os.environ.get("DB_PASSWORD")'),
    ("hardcoded_api_key", "api_key = 'sk-live-123'", 'api_key = os.environ.get("API_KEY")'),
    ("eval_usage", "result = eval(user_input)", "result = ast.literal_eval(user_input)"),
    ("shell_injection", "subprocess.run(cmd, shell=True, capture_output=True)",
     "subprocess.run(cmd, shell=False, capture_output=True)"),
    ("bare_except", "    except:", "except Exception:"),
    ("mutable_default_arg", "def process(data=[], config={}):", "def process(data=None, config=None):"),
    ("weak_hash", "return hashlib.md5(pwd.encode()).hexdigest()", "return hashlib.sha256(pwd.encode()).hexdigest()"),
    ("weak_hash", "h = hashlib.sha1(data)", "h = hashlib.sha256(data)"),
    ("insecure_random", "token = random.randint(100000, 999999)", "token = secrets.randbelow(900000) + 100000"),
    ("insecure_random", "pick = random.choice(items)", "pick = secrets.choice(items)"),
    ("insecure_deserialization", "return pickle.load(f)", "return json.load(f)"),
    ("insecure_deserialization", "obj = pickle.loads(blob)", "obj = json.loads(blob)"),
    ("ssl_verification_disabled", "requests.get(url, verify=False)", "requests.get(url, verify=True)"),
    ("debug_mode", "DEBUG = True", 'DEBUG = os.environ.get("DEBUG", "False").lower() == "true"'),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("issue_type,line,expected_fixed", CASES)
async def test_the_proposal_rewrites_the_users_own_line(issue_type, line, expected_fixed):
    code = f"import x\n\n{line}\nprint('after')\n"
    [p] = await propose(code, issue(issue_type, 3))
    assert p.original_code == line.strip()
    assert p.fixed_code == expected_fixed
    assert GENERIC_NOTE not in p.explanation


@pytest.mark.asyncio
async def test_secret_proposal_does_not_show_the_template_credentials():
    [p] = await propose('password = "hunter2"\n', issue("hardcoded_password", 1))
    assert "admin123" not in p.original_code + p.fixed_code
    assert "hunter2" in p.original_code


@pytest.mark.asyncio
async def test_import_the_fix_needs_is_mentioned():
    [p] = await propose("x = eval(s)\n", issue("eval_usage", 1, severity="high"))
    assert "import ast" in p.explanation


@pytest.mark.asyncio
@pytest.mark.parametrize("code,line", [
    ("", 1),                                   # no code in the state
    ("x = 1\n", 5),                            # line outside the file
    ("x = 1\n", None),                         # the model gave no line
    ("x = 1\ny = 2\n", 1),                    # the line is not what the template expects
    ("a = random.random()\n", 1),              # recognised type, no mechanical rewrite
])
async def test_without_a_rewritable_line_the_template_is_used_and_labelled(code, line):
    issue_type = "insecure_random" if "random" in code else "eval_usage"
    [p] = await propose(code, issue(issue_type, line, severity="high"))
    template = FIX_TEMPLATES[issue_type]
    assert (p.original_code, p.fixed_code) == (template["original"], template["fixed"])
    assert p.explanation == template["explanation"] + GENERIC_NOTE


@pytest.mark.asyncio
async def test_a_misplaced_line_number_does_not_pick_up_an_unrelated_line():
    code = "def ok():\n    return 1\n\nresult = eval(data)\n"
    [p] = await propose(code, issue("eval_usage", 2, severity="high"))   # model said line 2
    assert "return 1" not in p.original_code
    assert p.explanation.endswith(GENERIC_NOTE)


@pytest.mark.asyncio
async def test_one_proposal_per_type_and_the_cap_still_apply():
    code = "a = eval(x)\nb = eval(y)\n"
    proposals = await propose(code, issue("eval_usage", 1, "high"), issue("eval_usage", 2, "high"))
    assert len(proposals) == 1 and proposals[0].original_code == "a = eval(x)"
