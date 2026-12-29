import re
import json
from openai import AsyncOpenAI

from src.agents.state import PRState, CodeIssue
from src.agents.chunking import split_for_llm, unreviewed_tail
from src.agents.llm_output import parse_llm_issues
from src.core.config import get_settings
from src.core.logging import get_logger

# Three backticks, built in code so this file never contains a markdown fence.
FENCE = "`" * 3


def calculate_llm_cost(prompt_tokens: int, completion_tokens: int) -> float:
    """Cost in USD using the configured per-million-token prices (defaults: gpt-4o-mini)."""
    s = get_settings()
    return (
        prompt_tokens * s.llm_input_price_per_million
        + completion_tokens * s.llm_output_price_per_million
    ) / 1_000_000


def strip_json_fence(raw: str) -> str:
    """Strip a markdown code fence (json-tagged or plain) from an LLM response, if present."""
    if FENCE + "json" in raw:
        return raw.split(FENCE + "json")[1].split(FENCE)[0].strip()
    elif FENCE in raw:
        return raw.split(FENCE)[1].split(FENCE)[0].strip()
    return raw


settings = get_settings()
logger = get_logger(__name__)

_client: AsyncOpenAI | None = None


def _get_client() -> AsyncOpenAI:
    """Lazily construct the OpenAI client on first use, not at import time.
    This lets the module (and anything that imports its pure functions,
    like calculate_llm_cost or strip_json_fence) be imported safely even
    when no API key is configured yet, e.g. in tests or tooling that
    only needs the non-LLM helpers."""
    global _client
    if _client is None:
        # AGENT_TIMEOUT_SECONDS (default 60) was declared in the settings and .env.example but never
        # used, so every call ran with the SDK defaults: a 10 minute read timeout and 2 retries. A
        # provider that accepted the connection and then stalled left the review "running" for
        # hours. A timed-out piece is reported as a warning (see the except below), not lost silently.
        _client = AsyncOpenAI(
            api_key=settings.openrouter_api_key,
            base_url="https://openrouter.ai/api/v1",
            timeout=float(settings.agent_timeout_seconds),
            max_retries=1,
        )
    return _client


# Pattern-based security checks (free, no API)
SECURITY_PATTERNS = [
    {
        "pattern": r"password\s*=\s*['\"][^'\"]+['\"]",
        "type": "hardcoded_password",
        "severity": "critical",
        "title": "Hardcoded Password",
        "description": "Password is hardcoded in source code",
        "suggestion": "Use environment variables or a secrets manager",
    },
    {
        "pattern": r"(api_key|apikey|api_secret)\s*=\s*['\"][^'\"]+['\"]",
        "type": "hardcoded_api_key",
        "severity": "critical",
        "title": "Hardcoded API Key",
        "description": "API key is hardcoded in source code",
        "suggestion": "Store secrets in environment variables, never in code",
    },
    {
        # Not preceded by a name character or a dot, so ast.literal_eval(...) (the fix this very
        # check recommends), model.eval(), retrieval(...) and df.eval(...) are not reported as the
        # builtin. builtins.eval(...) is the builtin and stays covered.
        "pattern": r"(?<![\w.])eval\s*\(|\bbuiltins\.eval\s*\(",
        "type": "eval_usage",
        "severity": "high",
        "title": "Dangerous eval() Usage",
        "description": "eval() can execute arbitrary code and is a security risk",
        "suggestion": "Use safer alternatives like ast.literal_eval() for data parsing",
    },
    {
        # Same rule as eval: asyncio.create_subprocess_exec(...) (the safe, no-shell variant) and
        # other names that merely end in "exec" are not the builtin exec().
        "pattern": r"(?<![\w.])exec\s*\(|\bbuiltins\.exec\s*\(",
        "type": "exec_usage",
        "severity": "high",
        "title": "Dangerous exec() Usage",
        "description": "exec() can execute arbitrary code",
        "suggestion": "Avoid exec(); restructure code to avoid dynamic execution",
    },
    {
        "pattern": r"shell\s*=\s*True",
        "type": "shell_injection",
        "severity": "high",
        "title": "Shell Injection Risk",
        "description": "shell=True in subprocess calls can lead to shell injection",
        "suggestion": "Use shell=False and pass arguments as a list",
    },
    {
        "pattern": r"pickle\.loads?\s*\(",
        "type": "insecure_deserialization",
        "severity": "high",
        "title": "Insecure Deserialization",
        "description": "pickle.load() can execute arbitrary code when loading untrusted data",
        "suggestion": "Use JSON or other safe serialization formats",
    },
    {
        "pattern": r"md5\s*\(",
        "type": "weak_hash",
        "severity": "medium",
        "title": "Weak Hash Algorithm (MD5)",
        "description": "MD5 is cryptographically broken",
        "suggestion": "Use SHA-256 or bcrypt for security-sensitive hashing",
    },
    {
        "pattern": r"sha1\s*\(",
        "type": "weak_hash",
        "severity": "medium",
        "title": "Weak Hash Algorithm (SHA1)",
        "description": "SHA1 is no longer considered secure",
        "suggestion": "Use SHA-256 or stronger",
    },
    {
        "pattern": r"random\.(random|randint|choice)\s*\(",
        "type": "insecure_random",
        "severity": "medium",
        "title": "Insecure Random Number Generator",
        "description": "random module is not cryptographically secure",
        "suggestion": "Use secrets module for security-sensitive randomness",
    },
    {
        "pattern": r"verify\s*=\s*False",
        "type": "ssl_verification_disabled",
        "severity": "high",
        "title": "SSL Verification Disabled",
        "description": "Disabling SSL verification exposes the app to MITM attacks",
        "suggestion": "Always keep SSL verification enabled in production",
    },
    {
        "pattern": r"DEBUG\s*=\s*True",
        "type": "debug_mode",
        "severity": "medium",
        "title": "Debug Mode Enabled",
        "description": "Debug mode should never be enabled in production",
        "suggestion": "Use environment variables to control debug mode",
    },
    {
        "pattern": r"SELECT\s+\*\s+FROM.*%s|SELECT\s+\*\s+FROM.*format\(",
        "type": "sql_injection",
        "severity": "critical",
        "title": "Potential SQL Injection",
        "description": "String formatting in SQL queries can lead to SQL injection",
        "suggestion": "Use parameterized queries or an ORM",
    },
]


def _pattern_scan(code: str) -> list[CodeIssue]:
    """Scan code with regex patterns: fast, no API cost."""
    issues = []
    lines = code.split("\n")
    for i, line in enumerate(lines, 1):
        for check in SECURITY_PATTERNS:
            if re.search(check["pattern"], line, re.IGNORECASE):
                issues.append(CodeIssue(
                    agent="security",
                    issue_type=check["type"],
                    severity=check["severity"],
                    line_number=i,
                    title=check["title"],
                    description=check["description"],
                    suggestion=check["suggestion"],
                ))
    return issues


async def security_agent(state: PRState) -> dict:
    """
    Agent 2: Security Scanner
    - Pattern-based scan (OWASP Top 10 patterns)
    - LLM deep security analysis (only when LLM_ENABLED=true)
    - Identifies hardcoded secrets, injection risks, insecure patterns
    """
    logger.info("security_agent_started", job_id=state["job_id"])
    issues: list[CodeIssue] = []
    warnings: list[str] = []
    cost = 0.0

    # 1. Pattern scan (free)
    pattern_issues = _pattern_scan(state["code"])
    issues.extend(pattern_issues)

    # 2. LLM deep security analysis (skipped when LLM_ENABLED=false)
    if not settings.llm_enabled:
        logger.info("security_llm_skipped", job_id=state["job_id"])
        return {"issues": issues, "total_cost_usd": state["total_cost_usd"]}

    # The model sees the whole accepted input, a piece at a time, instead of only the
    # first 3000 characters. One failing piece does not lose the others' findings.
    chunks = split_for_llm(state["code"])
    tail = unreviewed_tail(state["code"], chunks)
    if tail:
        # Bounded cost per review is intended, but the result has to say what was not reviewed.
        warnings.append(
            f"security: the file is too long for one review; the last {tail[0]} characters "
            f"(from line {tail[1]}) were not analysed by the LLM"
        )
    for offset, chunk in chunks:
        try:
            prompt = f"""Perform a security audit of this {state['language']} code.

File: {state['filename']}
{FENCE}
{chunk}
{FENCE}

Check for:
- Injection vulnerabilities (SQL, command, LDAP)
- Authentication and authorization flaws
- Sensitive data exposure
- Security misconfiguration
- Insecure direct object references
- Cross-site scripting (if applicable)
- Insecure dependencies usage
- Input validation issues

Respond ONLY with valid JSON array:
[
  {{
    "issue_type": "string",
    "severity": "critical|high|medium|low|info",
    "line_number": null or integer,
    "title": "short title",
    "description": "clear description of the vulnerability",
    "suggestion": "how to fix securely"
  }}
]

Return [] if no additional security issues found beyond obvious ones."""

            response = await _get_client().chat.completions.create(
                model=settings.llm_model,
                messages=[
                    {"role": "system", "content": "You are an expert security engineer specializing in code security audits. Respond only with valid JSON."},
                    {"role": "user", "content": prompt},
                ],
                max_tokens=1000,
                temperature=0.0,
                extra_headers={"HTTP-Referer": "https://github.com/multi-agent-code-review", "X-Title": "Code Review"},
            )

            raw = response.choices[0].message.content or "[]"
            raw = strip_json_fence(raw)

            # The tokens were spent even if the reply turns out to be unusable.
            if response.usage:
                cost += calculate_llm_cost(response.usage.prompt_tokens, response.usage.completion_tokens)

            found, skipped = parse_llm_issues(
                json.loads(raw),
                agent="security",
                default_type="security",
                default_severity="high",
                default_title="Security Issue",
                offset=offset,
            )
            issues.extend(found)
            if skipped:
                logger.warning("security_agent_llm_entries_skipped", skipped=skipped, chunk_start_line=offset + 1)

        except Exception as e:
            logger.error("security_agent_llm_failed", error=str(e), chunk_start_line=offset + 1)
            # Not the error text itself: it can carry provider details.
            warnings.append(
                f"security: LLM analysis failed for the part of the file starting at line {offset + 1}; "
                "findings for that part are missing"
            )

    logger.info("security_agent_done", job_id=state["job_id"], issues_found=len(issues), cost=cost)
    return {"issues": issues, "total_cost_usd": state["total_cost_usd"] + cost, "warnings": warnings}
