import re

from src.agents.state import PRState, FixProposal, CodeIssue
from src.core.logging import get_logger

logger = get_logger(__name__)

FIX_TEMPLATES = {
    "hardcoded_password": {
        "original": 'password = "admin123"',
        "fixed": 'password = os.environ.get("APP_PASSWORD")',
        "explanation": "Moved password to environment variable using os.environ.get()",
    },
    "hardcoded_api_key": {
        "original": 'api_key = "sk-..."',
        "fixed": 'api_key = os.environ.get("API_KEY")',
        "explanation": "Moved API key to environment variable",
    },
    "eval_usage": {
        "original": "result = eval(data)",
        "fixed": "result = ast.literal_eval(data)  # Safe alternative to eval()",
        "explanation": "Replaced dangerous eval() with safe ast.literal_eval()",
    },
    "shell_injection": {
        "original": 'subprocess.run(cmd, shell=True)',
        "fixed": 'subprocess.run(cmd.split(), shell=False)',
        "explanation": "Disabled shell=True to prevent shell injection attacks",
    },
    "bare_except": {
        "original": "except:",
        "fixed": "except Exception as e:",
        "explanation": "Replaced bare except with specific exception handler",
    },
    "mutable_default_arg": {
        "original": "def process_data(data=[], config={}):",
        "fixed": "def process_data(data=None, config=None):\n    data = data or []\n    config = config or {}",
        "explanation": "Replaced mutable default arguments with None and initialized inside function",
    },
    "weak_hash": {
        "original": "hashlib.md5(pwd.encode()).hexdigest()",
        "fixed": "hashlib.sha256(pwd.encode()).hexdigest()",
        "explanation": "Replaced weak MD5 with SHA-256",
    },
    "insecure_random": {
        "original": "random.randint(100000, 999999)",
        "fixed": "secrets.randbelow(900000) + 100000",
        "explanation": "Replaced insecure random with cryptographically secure secrets module",
    },
    "insecure_deserialization": {
        "original": "pickle.load(f)",
        "fixed": "json.load(f)  # Use JSON instead of pickle",
        "explanation": "Replaced insecure pickle with safe JSON deserialization",
    },
    "ssl_verification_disabled": {
        "original": "requests.get(url, verify=False)",
        "fixed": "requests.get(url, verify=True)",
        "explanation": "Enabled SSL verification to prevent MITM attacks",
    },
    "debug_mode": {
        "original": "DEBUG = True",
        "fixed": 'DEBUG = os.environ.get("DEBUG", "False").lower() == "true"',
        "explanation": "Moved DEBUG flag to environment variable",
    },
}


MAX_PROPOSALS = 5

# The templates above are canned examples. A proposal used to show them as the "Before" and
# "After" of the reviewed file, so a user whose code said `password = "hunter2"` was shown
# `password = "admin123"` as their own code. Now the real flagged line is rewritten where that
# can be done mechanically, and a proposal that has to fall back to the template says so.
GENERIC_NOTE = " (Generic example: the code shown is not taken from your file.)"

_IMPORT_NOTES = {
    "hardcoded_password": " (needs `import os`)",
    "hardcoded_api_key": " (needs `import os`)",
    "eval_usage": " (needs `import ast`)",
    "insecure_random": " (needs `import secrets`)",
    "insecure_deserialization": " (needs `import json`)",
    "debug_mode": " (needs `import os`)",
}


def _rewrite_secret(line: str) -> str:
    def repl(m):
        return f'{m.group(1)}{m.group(2)}{m.group(3)}os.environ.get("{m.group(2).upper()}")'
    return re.sub(r"""^(\s*)([A-Za-z_]\w*)(\s*=\s*)(['"]).*?\4""", repl, line, count=1)


def _rewrite_random(line: str) -> str:
    def randint(m):
        low, high = int(m.group(1)), int(m.group(2))
        return f"secrets.randbelow({high - low + 1}) + {low}" if high >= low else m.group(0)
    line = re.sub(r"\brandom\.randint\(\s*(\d+)\s*,\s*(\d+)\s*\)", randint, line)
    return re.sub(r"\brandom\.choice\(", "secrets.choice(", line)


def _rewrite_mutable_default(line: str) -> str:
    if not line.lstrip().startswith(("def ", "async def ")):
        return line
    return re.sub(r"=\s*(\[\]|\{\}|set\(\)|dict\(\)|list\(\))", "=None", line)


# Each rewrite returns the line unchanged when it does not recognise it.
_REWRITES = {
    "hardcoded_password": _rewrite_secret,
    "hardcoded_api_key": _rewrite_secret,
    "eval_usage": lambda line: re.sub(r"(?<![\w.])eval\s*\(", "ast.literal_eval(", line),
    "shell_injection": lambda line: re.sub(r"shell\s*=\s*True", "shell=False", line),
    "bare_except": lambda line: re.sub(r"^(\s*)except\s*:", r"\1except Exception:", line),
    "mutable_default_arg": _rewrite_mutable_default,
    "weak_hash": lambda line: re.sub(r"\b(?:md5|sha1)\s*\(", "sha256(", line),
    "insecure_random": _rewrite_random,
    "insecure_deserialization": lambda line: re.sub(r"\bpickle\.(loads?)\s*\(", r"json.\1(", line),
    "ssl_verification_disabled": lambda line: re.sub(r"verify\s*=\s*False", "verify=True", line),
    "debug_mode": lambda line: re.sub(
        r"^(\s*)(\w*DEBUG\w*)(\s*=\s*)True\b",
        r'\1\2\3os.environ.get("\2", "False").lower() == "true"', line),
}


def _proposal_for(issue: CodeIssue, code_lines: list[str]) -> FixProposal:
    template = FIX_TEMPLATES[issue.issue_type]
    rewrite = _REWRITES.get(issue.issue_type)
    n = issue.line_number
    if rewrite and isinstance(n, int) and 1 <= n <= len(code_lines):
        original = code_lines[n - 1]
        fixed = rewrite(original)
        # Unchanged means the flagged line is not what the template expects (for example the
        # model gave the wrong line number), so showing it as "fixed" would be wrong.
        if fixed != original:
            return FixProposal(
                issue_title=issue.title,
                original_code=original.strip(),
                fixed_code=fixed.strip(),
                explanation=template["explanation"] + _IMPORT_NOTES.get(issue.issue_type, ""),
            )
    return FixProposal(
        issue_title=issue.title,
        original_code=template["original"],
        fixed_code=template["fixed"],
        explanation=template["explanation"] + GENERIC_NOTE,
    )


async def fix_proposal_agent(state: PRState) -> dict:
    """Agent 3: Fix Proposal Generator — zero API cost using templates."""
    logger.info("fix_proposal_agent_started", job_id=state["job_id"])
    proposals: list[FixProposal] = []

    # The cap applies to proposals, not to the issues looked at. It used to cut the issue list to
    # the first five critical/high issues before skipping duplicates and types without a template,
    # so five findings of one kind (or five without a template) hid every proposal after them.
    code_lines = (state.get("code") or "").splitlines()
    seen_types = set()
    for issue in state["issues"]:
        if len(proposals) >= MAX_PROPOSALS:
            break
        if issue.severity not in ("critical", "high"):
            continue
        if issue.issue_type in FIX_TEMPLATES and issue.issue_type not in seen_types:
            proposals.append(_proposal_for(issue, code_lines))
            seen_types.add(issue.issue_type)

    logger.info("fix_proposal_agent_done", job_id=state["job_id"], proposals=len(proposals))
    return {"fix_proposals": proposals, "total_cost_usd": state["total_cost_usd"]}