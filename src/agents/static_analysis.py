import ast
import json
from openai import AsyncOpenAI

from src.agents.state import PRState, CodeIssue
from src.agents.chunking import split_for_llm, unreviewed_tail
from src.agents.llm_output import parse_llm_issues
from src.core.config import get_settings
from src.core.logging import get_logger
from src.agents.security import calculate_llm_cost, strip_json_fence, FENCE

settings = get_settings()
logger = get_logger(__name__)

_client: AsyncOpenAI | None = None


def _get_client() -> AsyncOpenAI:
    """Lazily construct the OpenAI client on first use, not at import time
    (see src/agents/security.py for the same pattern and rationale)."""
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


_FUNCTION_NODES = (ast.FunctionDef, ast.AsyncFunctionDef)
_MUTABLE_LITERALS = (ast.List, ast.Dict, ast.Set, ast.ListComp, ast.DictComp, ast.SetComp)
_MUTABLE_FACTORIES = {"list", "dict", "set", "bytearray"}


def _is_mutable_default(node) -> bool:
    if isinstance(node, _MUTABLE_LITERALS):
        return True
    # list(), dict(), set() as a default are shared between calls just like [] and {}
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in _MUTABLE_FACTORIES
    )


def _mutable_default_names(args: ast.arguments) -> list[str]:
    """Names of parameters whose default value is a mutable object.

    Covers positional-only, regular and keyword-only parameters; the old check looked at
    args.defaults only, so `def f(*, opts={})` was never reported.
    """
    positional = [*args.posonlyargs, *args.args]
    names = [
        arg.arg
        for arg, default in zip(positional[len(positional) - len(args.defaults):], args.defaults)
        if _is_mutable_default(default)
    ]
    names += [
        arg.arg
        for arg, default in zip(args.kwonlyargs, args.kw_defaults)
        if default is not None and _is_mutable_default(default)
    ]
    return names


def _analyze_python_ast(code: str) -> list[dict]:
    """Pure static analysis using Python's AST. No API calls needed."""
    issues = []
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        return [{"type": "syntax_error", "line": e.lineno, "msg": str(e)}]

    for node in ast.walk(tree):
        # Functions with too many arguments. async def is checked too (FastAPI handlers are
        # async), and positional-only and keyword-only parameters count as arguments.
        if isinstance(node, _FUNCTION_NODES):
            n_args = len(node.args.posonlyargs) + len(node.args.args) + len(node.args.kwonlyargs)
            if n_args > 7:
                issues.append({
                    "type": "too_many_args",
                    "line": node.lineno,
                    "msg": f"Function '{node.name}' has {n_args} arguments (max recommended: 7)",
                })

        # Bare except clauses
        if isinstance(node, ast.ExceptHandler) and node.type is None:
            issues.append({
                "type": "bare_except",
                "line": node.lineno,
                "msg": "Bare 'except:' clause catches all exceptions including KeyboardInterrupt",
            })

        # Mutable default arguments: one finding per function, naming the parameters (separate
        # findings for the same function and line were merged into one by the deduplicator,
        # which lost all but the first).
        if isinstance(node, _FUNCTION_NODES):
            mutable = _mutable_default_names(node.args)
            if mutable:
                issues.append({
                    "type": "mutable_default_arg",
                    "line": node.lineno,
                    "msg": f"Function '{node.name}' uses mutable default argument(s): {', '.join(mutable)}",
                })

        # Global variables
        if isinstance(node, ast.Global):
            issues.append({
                "type": "global_variable",
                "line": node.lineno,
                "msg": f"Use of global variables: {', '.join(node.names)}",
            })

        # Long lines via AST col_offset approximation
        if isinstance(node, ast.Expr) and hasattr(node, "col_offset"):
            if node.col_offset > 100:
                issues.append({
                    "type": "long_line",
                    "line": node.lineno,
                    "msg": "Line may exceed 100 characters",
                })

    # Check line length directly
    for i, line in enumerate(code.split("\n"), 1):
        if len(line) > 100:
            issues.append({
                "type": "long_line",
                "line": i,
                "msg": f"Line {i} is {len(line)} characters (max: 100)",
            })

    return issues


async def static_analysis_agent(state: PRState) -> dict:
    """
    Agent 1: Static Analysis
    - Runs AST-based checks (no API cost)
    - Uses LLM for deeper code quality analysis (only when LLM_ENABLED=true)
    - Checks complexity, naming, structure
    """
    logger.info("static_analysis_agent_started", job_id=state["job_id"])
    issues: list[CodeIssue] = []
    warnings: list[str] = []
    cost = 0.0

    # 1. AST analysis (free)
    if state["language"] == "python":
        ast_issues = _analyze_python_ast(state["code"])
        for issue in ast_issues:
            issues.append(CodeIssue(
                agent="static_analysis",
                issue_type=issue["type"],
                severity="medium",
                line_number=issue.get("line"),
                title=issue["type"].replace("_", " ").title(),
                description=issue["msg"],
                suggestion="Refactor to follow Python best practices",
            ))

    # 2. LLM code quality analysis (skipped when LLM_ENABLED=false)
    if not settings.llm_enabled:
        logger.info("static_llm_skipped", job_id=state["job_id"])
        return {"issues": issues, "total_cost_usd": state["total_cost_usd"]}

    # The model sees the whole accepted input, a piece at a time, instead of only the
    # first 3000 characters. One failing piece does not lose the others' findings.
    chunks = split_for_llm(state["code"])
    tail = unreviewed_tail(state["code"], chunks)
    if tail:
        # Bounded cost per review is intended, but the result has to say what was not reviewed.
        warnings.append(
            f"static_analysis: the file is too long for one review; the last {tail[0]} characters "
            f"(from line {tail[1]}) were not analysed by the LLM"
        )
    for offset, chunk in chunks:
        try:
            prompt = f"""Analyze this {state['language']} code for quality issues.

Code from file: {state['filename']}
{FENCE}
{chunk}
{FENCE}

Find issues with:
- Code complexity and readability
- Naming conventions
- Function/class design
- Missing docstrings
- Dead code or unused variables
- Performance concerns

Respond ONLY with valid JSON array:
[
  {{
    "issue_type": "string",
    "severity": "critical|high|medium|low|info",
    "line_number": null or integer,
    "title": "short title",
    "description": "clear description",
    "suggestion": "how to fix"
  }}
]

Return empty array [] if no issues found."""

            response = await _get_client().chat.completions.create(
                model=settings.llm_model,
                messages=[
                    {"role": "system", "content": "You are an expert code reviewer. Respond only with valid JSON."},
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
                agent="static_analysis",
                default_type="code_quality",
                default_severity="medium",
                default_title="Code Quality Issue",
                offset=offset,
            )
            issues.extend(found)
            if skipped:
                logger.warning("static_analysis_llm_entries_skipped", skipped=skipped, chunk_start_line=offset + 1)

        except Exception as e:
            logger.error("static_analysis_llm_failed", error=str(e), chunk_start_line=offset + 1)
            # Not the error text itself: it can carry provider details.
            warnings.append(
                f"static_analysis: LLM analysis failed for the part of the file starting at line {offset + 1}; "
                "findings for that part are missing"
            )

    logger.info("static_analysis_agent_done", job_id=state["job_id"], issues_found=len(issues), cost=cost)
    return {"issues": issues, "total_cost_usd": state["total_cost_usd"] + cost, "warnings": warnings}
