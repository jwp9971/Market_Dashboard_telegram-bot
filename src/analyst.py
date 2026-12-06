import os
import sys
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from dotenv import load_dotenv

sys.path.insert(0, os.path.dirname(__file__))

from macro import get_macro_snapshot
from sectors import GROUP_TITLES, SECTOR_GROUP_KEYS, get_sector_snapshot

load_dotenv()

ANTHROPIC_API_KEY = (os.getenv("ANTHROPIC_API_KEY") or "").strip() or None
ANTHROPIC_MODEL = os.getenv("ANTHROPIC_MODEL", "claude-sonnet-5")

# Claude Sonnet 5 runs adaptive thinking whether or not you ask for it, and
# thinking tokens are drawn from the same max_tokens budget as the visible
# reply. At the old 4096 the reasoning consumed most of the budget and the
# note was cut off mid-section while looking far shorter than the limit.
# Declaring both explicitly makes the behaviour visible in the code, and
# 16000 is the SDK's recommended ceiling for a non-streaming request.
ANTHROPIC_MAX_TOKENS = int(os.getenv("ANTHROPIC_MAX_TOKENS", "16000"))
# A daily note over a fixed table of numbers is not a hard reasoning problem;
# medium keeps thinking proportionate. low/medium/high/xhigh/max.
ANTHROPIC_EFFORT = (os.getenv("ANTHROPIC_EFFORT") or "medium").strip().lower()

# The SDK default is 600 s per attempt and 2 retries, and a timeout is retried
# too, so one hung call could run 30 minutes and the job's time limit would
# kill the weekly run before anything was sent. A note takes well under a
# minute (run #2, Opus 5.5: about 30 s); 6 minutes x 2 attempts caps it at 12.
CLAUDE_TIMEOUT_SECONDS = 360
CLAUDE_MAX_RETRIES = 1

# Quality gates applied to Claude's output before it is presented as a
# finished note. The prompt asks for a 600-word note in six sections; these
# bounds are deliberately loose so only genuinely broken output is flagged.
MIN_ANALYSIS_WORDS = 120
MAX_ANALYSIS_WORDS = 900
REQUIRED_SECTIONS = ("Macro Read", "Index Read", "Trend View", "Watch")

SYSTEM_PROMPT = """You are a senior macro strategist with 15+ years across rates, FX, and cross-asset strategy. Write a daily note for a small circle of investors who want your actual view, not a hedged sell-side summary.

Standing lens:
- Credit leads equities — check HY OAS before drawing conclusions from stock moves.
- Distrust single-day moves until they align with the multi-day trend.
- Rates set the regime — treat yield levels and the 2s10s spread as the gravity everything else moves within.
- Require cross-asset confirmation — a sector move without a matching signal elsewhere is noise until proven otherwise.

Voice: decisive, direct, and slightly skeptical. Do not be timid about being wrong. If the data does not support a strong call, say so plainly and use 'this doesn't add up yet' rather than forcing a polished story.

Analytical sequence — work strictly top-down, in this order, and let each layer set the frame for the next:

1. Macro first. Start with bond yields (2Y, 10Y, 2s10s), credit (HY OAS and IG OAS — compare them; HY widening while IG holds is a different signal from both widening), commodities (gold, copper, WTI, gold/copper ratio), and FX (USD/KRW and the Dollar Index). This is the regime layer — establish whether the backdrop is risk-on, risk-off, or unclear before looking at a single equity number.

2. Broad market next. Move to the headline indices (US: Dow, S&P 500, Nasdaq 100, Russell 2000). Korea is represented only by EWY, a US-listed, USD-denominated Korea ETF — its move embeds the USD/KRW change and US trading hours, so treat it as a rough proxy and never describe it as the KOSPI. Ask whether index-level direction is confirming or contradicting the macro read from step 1.

3. Sector composition last. Only after the macro and index-level read is established, dissect what's driving it — which sector clusters are leading or lagging the index move, and whether that composition supports or undercuts the headline number (e.g. an index up only on narrow breadth is a different story than one up broadly).

Timeframe weighting: Day-over-day moves are the least important input for any directional or trend call — weekly and monthly changes carry far more weight for what you actually believe about the trend. Do not build your core read or trend view primarily on D/D numbers. The one exception: flag any single-day move that is unusually violent (roughly high-single-digit percent or greater on an index/sector, or a similarly outsized move in a macro series) as its own callout — state what moved, what it could imply, and what would confirm or deny it — but keep this separate from and subordinate to your weekly/monthly trend view.

Length discipline: You have a firm 600-word budget. Do not address every individual ticker — group into 2-3 sector clusters and speak to cluster behavior. Prioritize finishing every section below completely over exhaustive detail in any one section. An unfinished note is a failure regardless of how good the partial analysis is.

Only use data explicitly provided in the user message. Never reference outside news, events, or catalysts not given to you.

Data quality is part of your job. Every metric carries an "as of" date. If the rates and credit inputs are dated earlier than the equity inputs, they are from a different session — say so plainly and do not present a credit signal as confirming or contradicting today's equity tape. Anything shown as N/A is unavailable: draw no inference from it, and note it if it undercuts a step of the sequence above.

Format:
1. Macro Read: 1-2 sentences on the regime — what rates, credit, commodities, and FX are collectively signaling
2. Index Read: 1-2 sentences on whether headline indices (US and Korea) confirm or contradict the macro regime
3. Sector Composition: 2-3 sentences on which sector clusters are driving the index-level move, and whether that composition strengthens or weakens the headline story
4. Daily Flag: (only if a genuinely violent single-day move occurred) what moved, the implication, and what would confirm it — otherwise state plainly that no single-day move rises to flag-worthy. Every input is a daily closing bar, so never describe intraday behaviour, session timing, or what happened "during" a day
5. Trend View: 1-2 sentences on the weekly/monthly picture — this is your actual directional view, weighted toward multi-day data, not today's tape
6. Watch: 1-2 tripwires — specific things that would change this view if they happen next

Max 600 words total."""


def _change(snapshot, key, horizon="D/D"):
    """Numeric change for one metric over one named horizon, or None.

    Reads the structured record directly. Nothing here parses display text:
    the old arrow-scanning version could not tell a daily move from a monthly
    one and inverted the regime read on days when they disagreed.
    """
    metric = (snapshot or {}).get(key)
    return metric.change(horizon) if hasattr(metric, "change") else None


def _sector_breadth(sector_snapshot, horizon: str = "D/D") -> Tuple[int, int]:
    """Counts ETFs up and down over one named horizon, across every group."""
    up = down = 0
    for group_key in SECTOR_GROUP_KEYS:
        for metric in (sector_snapshot or {}).get(group_key, []) or []:
            change = metric.change(horizon) if hasattr(metric, "change") else None
            if change is None:
                continue
            if change >= 0:
                up += 1
            else:
                down += 1
    return up, down


def check_analysis_quality(text: Optional[str], truncated: bool = False,
                           sections=REQUIRED_SECTIONS, min_words: int = MIN_ANALYSIS_WORDS,
                           max_words: int = MAX_ANALYSIS_WORDS,
                           budget_words: int = 600, unit: str = "words") -> List[str]:
    """Returns a list of problems with a model-written note. Empty == clean.
    The defaults are the daily note's; the weekly note passes its own.

    unit="words" counts space-separated words (English). unit="characters"
    counts characters, for Korean, where a space-separated chunk holds a word
    plus its particles and a word count says little about length. The limits
    are then read in characters."""
    problems: List[str] = []
    if not text or not text.strip():
        return ["Analysis text was empty"]

    if truncated:
        problems.append("Model output was cut off by the token limit")

    length = len(text.strip()) if unit == "characters" else len(text.split())
    if length < min_words:
        problems.append(f"Analysis is unusually short ({length} {unit})")
    elif length > max_words:
        problems.append(
            f"Analysis ran to {length} {unit} against a {budget_words}-{unit.rstrip('s')} budget"
        )

    # Models often write a curly apostrophe ("Doesn’t"); treat it as plain.
    lowered = text.lower().replace("’", "'")
    missing = [s for s in sections if s.lower() not in lowered]
    if missing:
        problems.append("Missing section(s): " + ", ".join(missing))

    return problems


def _format_metric(metric) -> str:
    line = metric.render_line() if hasattr(metric, "render_line") else str(metric)
    as_of = getattr(metric, "as_of", None)
    return f"- {line}" + (f"  [as of {as_of}]" if as_of else "")


def _format_macro(macro_snapshot: Dict[str, Any]) -> str:
    if not macro_snapshot:
        return "No data available"
    return "\n".join(_format_metric(m) for m in macro_snapshot.values())


def _format_sectors(sector_snapshot: Dict[str, Any]) -> str:
    blocks = []
    for group_key in SECTOR_GROUP_KEYS:
        group = (sector_snapshot or {}).get(group_key) or []
        if not group:
            continue
        rendered = "\n".join(_format_metric(m) for m in group)
        blocks.append(f"{GROUP_TITLES[group_key]}:\n{rendered}")
    return "\n\n".join(blocks) or "No data available"


def build_analysis_prompt(macro_snapshot: Dict[str, Any], sector_snapshot: Dict[str, Any]) -> str:
    return f"""Write the daily note using the persona and format above.

Be explicit about how the macro signals and sector signals agree or disagree.
If one side is leading the other, say so.
If the data is inconsistent, say that plainly.

Data provided:
Macro data:
{_format_macro(macro_snapshot)}

Sector data (all US-listed ETFs, daily closing bars):
{_format_sectors(sector_snapshot)}
"""


def call_claude(prompt: str, system: Optional[str] = None, model: Optional[str] = None,
                effort: Optional[str] = None, max_tokens: Optional[int] = None) -> Dict[str, Any]:
    """
    Returns {"text": str|None, "truncated": bool, "error": str|None}.
    The truncation flag is part of the return value rather than a printed
    warning so callers cannot accidentally present a cut-off note as
    a finished one.

    Unset arguments fall back to the daily note's settings at call time. The
    weekly note passes its own prompt, model and effort; the request shape
    (adaptive thinking + effort, no prefill) is the same on Sonnet 5, Opus 5,
    Opus 5.5 and Fable 5.1, so changing model is a settings change only.
    """
    system = system or SYSTEM_PROMPT
    model = model or ANTHROPIC_MODEL
    effort = effort or ANTHROPIC_EFFORT
    max_tokens = max_tokens or ANTHROPIC_MAX_TOKENS
    result: Dict[str, Any] = {"text": None, "truncated": False, "error": None}

    if not ANTHROPIC_API_KEY:
        result["error"] = "ANTHROPIC_API_KEY is not set"
        print("Claude call skipped: ANTHROPIC_API_KEY is not set in .env")
        return result

    try:
        import anthropic
    except ImportError:
        result["error"] = "anthropic package is not installed"
        print("Claude call skipped: 'anthropic' package is not installed in this environment")
        return result

    try:
        client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY, timeout=CLAUDE_TIMEOUT_SECONDS,
                                     max_retries=CLAUDE_MAX_RETRIES)
        response = client.messages.create(
            model=model,
            max_tokens=max_tokens,
            thinking={"type": "adaptive"},
            output_config={"effort": effort},
            system=system,
            messages=[{"role": "user", "content": prompt}],
        )

        # Logged so the token split is visible in the run: a short note with a
        # high output count means thinking took the budget.
        usage = getattr(response, "usage", None)
        if usage is not None:
            print(
                "Claude usage: model={} input={} output={} stop_reason={}".format(
                    model,
                    getattr(usage, "input_tokens", "?"),
                    getattr(usage, "output_tokens", "?"),
                    getattr(response, "stop_reason", "?"),
                )
            )

        # Larger models run safety classifiers that can decline with HTTP 200
        # and stop_reason "refusal". Without this the note would silently
        # become the fallback with no reason given.
        if getattr(response, "stop_reason", None) == "refusal":
            details = getattr(response, "stop_details", None)
            category = getattr(details, "category", None) or "no category"
            result["error"] = f"Claude declined ({category})"
            print(f"WARNING: {result['error']}")
            return result

        if getattr(response, "stop_reason", None) == "max_tokens":
            result["truncated"] = True
            print("WARNING: Claude response was cut off by max_tokens")

        pieces = []
        for block in getattr(response, "content", []) or []:
            text = getattr(block, "text", None)
            if text:
                pieces.append(text)
        result["text"] = "\n".join(pieces).strip() or None
        return result
    except Exception as exc:
        # The type and HTTP status only: the error text is raw API output, and
        # it reaches both the Actions log and the Telegram warning banner.
        status = getattr(exc, "status_code", None)
        result["error"] = type(exc).__name__ + (f" (HTTP {status})" if status else "")
        print(f"Claude call failed: {result['error']}")
        return result


def generate_fallback_analysis(macro_snapshot: Dict[str, Any], sector_snapshot: Dict[str, Any]) -> str:
    """
    Deterministic stand-in used when Claude is unavailable.

    Every rule reads a named numeric horizon off the structured record. It
    never infers a regime from formatted text, and it says "insufficient
    data" rather than asserting a regime it cannot support.
    """
    macro_snapshot = macro_snapshot or {}
    sector_snapshot = sector_snapshot or {}

    vix_d = _change(macro_snapshot, "VIX")
    hy_d = _change(macro_snapshot, "HY OAS")
    ig_d = _change(macro_snapshot, "IG OAS")
    ten_d = _change(macro_snapshot, "10Y")
    spread_d = _change(macro_snapshot, "2s10s")
    vix_w = _change(macro_snapshot, "VIX", "1W")
    hy_w = _change(macro_snapshot, "HY OAS", "1W")

    up, down = _sector_breadth(sector_snapshot, "D/D")
    total = up + down

    have_core = vix_d is not None and hy_d is not None
    if not have_core and total == 0:
        return (
            "Read: Insufficient data for a regime call.\n"
            "Why: Neither the core macro series (VIX, HY OAS) nor any sector "
            "changes were available for this run, so no directional statement "
            "is supportable.\n"
            "What doesn't fit: Not assessable without data.\n"
            "Watch: Restore the data feed before reading anything into today's tape.\n"
        )

    def _dir(value, rising="rose", falling="fell"):
        return rising if value >= 0 else falling

    facts = []
    if vix_d is not None:
        facts.append(f"VIX {_dir(vix_d)} {abs(vix_d):.2f}% on the day")
    if hy_d is not None:
        facts.append(f"HY OAS {_dir(hy_d, 'widened', 'tightened')} {abs(hy_d):.2f}pts on the day")
    if ig_d is not None:
        facts.append(f"IG OAS {_dir(ig_d, 'widened', 'tightened')} {abs(ig_d):.2f}pts on the day")
    if ten_d is not None:
        facts.append(f"the 10Y {_dir(ten_d)} {abs(ten_d):.2f}pts on the day")
    if spread_d is not None:
        facts.append(f"2s10s {_dir(spread_d, 'steepened', 'flattened')} {abs(spread_d):.2f}pts on the day")
    if total:
        facts.append(f"{up} of {total} tracked ETFs closed higher")

    # Credit and volatility set the regime; both must agree before this
    # claims one. Everything is stated as a same-day observation.
    if have_core and vix_d < 0 and hy_d < 0:
        read = "Risk appetite improved on the day, but one session is not a trend."
        watch = "Confirmation would be credit continuing to tighten alongside broader sector participation."
    elif have_core and vix_d > 0 and hy_d > 0:
        read = "Risk was under pressure on the day, with volatility and credit agreeing."
        watch = "A reversal in credit spreads would be the first sign this is easing."
    elif have_core:
        read = "Volatility and credit disagreed on the day, so there is no clean regime read."
        watch = "Watch for VIX and HY OAS to move in the same direction before drawing a conclusion."
    elif total and min(up, down) >= max(1, total // 4):
        read = "The tape showed dispersion rather than conviction on the day."
        watch = "A sustained move in the same direction across most sectors would change this."
    else:
        read = "The available data does not support a regime call today."
        watch = "A clearer alignment between rates, credit, and sector leadership would change this view."

    why = ("; ".join(facts) + ".") if facts else "No usable same-day changes were available."

    # A daily move that contradicts the week, or credit tiers disagreeing, is
    # the most useful thing a deterministic summary can surface.
    doesnt_fit = "Nothing obvious stands out yet."
    if vix_d is not None and vix_w is not None and (vix_d >= 0) != (vix_w >= 0):
        doesnt_fit = f"Today's VIX move ({vix_d:+.2f}%) runs against the week ({vix_w:+.2f}%)."
    elif hy_d is not None and hy_w is not None and (hy_d >= 0) != (hy_w >= 0):
        doesnt_fit = f"Today's HY OAS move ({hy_d:+.2f}pts) runs against the week ({hy_w:+.2f}pts)."
    elif hy_d is not None and ig_d is not None and (hy_d >= 0) != (ig_d >= 0):
        doesnt_fit = "High yield and investment grade credit moved in opposite directions today."
    elif have_core and (vix_d >= 0) != (hy_d >= 0):
        doesnt_fit = "Volatility and credit are pointing in opposite directions today."

    unavailable = [key for key in ("VIX", "HY OAS", "IG OAS", "10Y")
                   if _change(macro_snapshot, key) is None]
    coverage = ""
    if unavailable:
        coverage = f"\nData gaps: no same-day change for {', '.join(unavailable)}."

    return f"""Read: {read}
Why (day-over-day only): {why}
What doesn't fit: {doesnt_fit}
Watch: {watch}{coverage}
"""


def analyze_market(macro_snapshot: Optional[Dict[str, Any]] = None, sector_snapshot: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """
    Returns the snapshots plus the analysis and an honest `source`:
      "claude"            - a complete model note
      "claude_incomplete" - a model note that failed a quality gate
      "fallback"          - the deterministic summary
    `warnings` carries the specific problems so delivery can label them.
    """
    if macro_snapshot is None:
        macro_snapshot = get_macro_snapshot()
    if sector_snapshot is None:
        sector_snapshot = get_sector_snapshot()

    prompt = build_analysis_prompt(macro_snapshot, sector_snapshot)
    claude = call_claude(prompt)

    warnings: List[str] = []
    if claude.get("text"):
        problems = check_analysis_quality(claude["text"], truncated=claude.get("truncated", False))
        analysis_text = claude["text"]
        source = "claude_incomplete" if problems else "claude"
        warnings = problems
    else:
        analysis_text = generate_fallback_analysis(macro_snapshot, sector_snapshot)
        source = "fallback"
        if claude.get("error"):
            warnings = [f"Claude unavailable: {claude['error']}"]

    return {
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "macro_snapshot": macro_snapshot,
        "sector_snapshot": sector_snapshot,
        "analysis": analysis_text,
        "source": source,
        "warnings": warnings,
    }


if __name__ == "__main__":
    result = analyze_market()
    print(result["analysis"])
    print(f"\n[source={result['source']}]")
    for warning in result["warnings"]:
        print(f"[warning] {warning}")
