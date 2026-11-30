"""
Length control for section writing and source summaries.

max_tokens is a hard cut-off that the model never sees, so an answer that
runs long is simply chopped mid-sentence. This module makes those calls
"clip-proof" in three layers:

1. Target. Each prompt is given a word limit ({word_limit}) derived from
   that prompt's Max Tokens setting: budget words = max_tokens ÷ (output
   tokens per word), and the first attempt asks for FIRST_PCT of that
   (default 85%, adjustable) to leave headroom for estimation error.
   Tokens per word differs by model (tokenizer, thinking tokens, citations
   and numbers), so it starts from a per-model default and is then
   calibrated from this computer's own un-clipped responses.

2. Detection. Every response reports why it stopped; 'max_tokens'
   (Claude) or 'length' (Ollama) means it was cut off. A clipped answer
   is never accepted silently.

3. Recovery.
   * Paper sections -> CONDENSE: the original prompt is sent again with
     the clipped draft and an instruction to write the complete text in
     at most CONDENSE_PCT of the budget (default 70%).
   * Summaries -> CONTINUE: the model is asked to carry on from the last
     complete line, up to MAX_CONTINUATIONS more calls; the pieces are
     joined. Completeness matters more than length for a summary (the
     end of a paper holds its limitations).
   If the text is still cut off after recovery, it is trimmed back to the
   last complete sentence/line and flagged.

Nothing here touches Qt; it is safe to call from worker threads.
"""
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

# Prompt key -> recovery strategy
LENGTH_CONTROLLED = {
    'write_intro': 'condense',
    'write_methods': 'condense',
    'write_results_section': 'condense',
    'write_discussion': 'condense',
    'write_conclusion': 'condense',
    'write_abstract': 'condense',
    'summarize_source': 'continue',
}

CLIP_REASONS = ('max_tokens', 'length')

# Preferred section lengths (the word counts the default prompts used
# before this feature). The word limit sent is the SMALLER of this and
# what the token budget allows; 0 = no preference (use the budget).
# Editable per prompt in Prompt Settings ("Preferred length").
DEFAULT_PREFERRED_WORDS = {
    'write_abstract': 250,
    'write_intro': 400,
    'write_methods': 350,
    'write_results_section': 450,   # ~45 words per source at top-10 context
    'write_discussion': 1000,       # interpretation, limitations, implications
    'write_conclusion': 250,
    'summarize_source': 650,        # detailed, but keeps up to 101 summaries
                                    # in one results-topics prompt affordable
}


def preferred_words(prompt_key: str, params: Optional[Dict[str, Any]]) -> int:
    v = (params or {}).get('target_words')
    if v is None:
        v = DEFAULT_PREFERRED_WORDS.get(prompt_key, 0)
    try:
        return max(0, int(v))
    except (TypeError, ValueError):
        return 0


def word_limits(config, prompt_key: str, params: Dict[str, Any]):
    """-> (first_attempt_words, condense_words, Targets, preferred)."""
    t = word_targets(config, int((params or {}).get('max_tokens') or 2000))
    pref = preferred_words(prompt_key, params)
    first = min(pref, t.first) if pref else t.first
    return first, min(t.condense, first), t, pref

# Default output tokens per visible word, used until calibrated.
# ~0.75 words/token for English prose on older Claude tokenizers; Claude
# 4.7 and later produce ~30% more tokens for the same text (Anthropic
# pricing docs); models that think by default also spend output tokens
# on thinking, so their visible text gets less of the budget.
_BASE_RATIO = 1.35
_NEW_TOKENIZER = ('claude-opus-4-7', 'claude-opus-4-8', 'claude-opus-5',
                  'claude-sonnet-5', 'claude-haiku-5', 'claude-fable',
                  'claude-mythos')
_THINKS_BY_DEFAULT = ('claude-opus-5', 'claude-fable', 'claude-mythos')
_OLLAMA_RATIO = 1.4
# Responses shorter than this are too noisy to calibrate from.
_MIN_WORDS_FOR_CALIBRATION = 80


def strategy_for(prompt_key: str) -> Optional[str]:
    return LENGTH_CONTROLLED.get(prompt_key)


def model_key(config) -> str:
    """Calibration key for the active model."""
    if getattr(config, 'active_api', '') == 'ollama':
        return f"ollama:{config.active_ollama_model or ''}"
    return config.claude_model or ''


def default_ratio(mkey: str) -> float:
    if mkey.startswith('ollama:'):
        return _OLLAMA_RATIO
    r = _BASE_RATIO
    if mkey.startswith(_NEW_TOKENIZER):
        r *= 1.3
    if mkey.startswith(_THINKS_BY_DEFAULT):
        r *= 1.3
    return round(r, 3)


def tokens_per_word(config, mkey: Optional[str] = None) -> Tuple[float, str, int]:
    """(ratio, description, samples) for a model."""
    mkey = mkey if mkey is not None else model_key(config)
    cal = None
    try:
        cal = config.get_length_calibration(mkey)
    except Exception:
        pass
    if cal and cal.get('n'):
        n = int(cal['n'])
        return float(cal['ratio']), f"calibrated from {n} response{'s' if n != 1 else ''}", n
    return default_ratio(mkey), "default estimate until calibrated", 0


@dataclass
class Targets:
    budget_words: int
    first: int
    condense: int
    ratio: float
    ratio_source: str
    model: str


def _round10(x: float) -> int:
    return max(10, int(round(x / 10.0)) * 10)


def word_targets(config, max_tokens: int, mkey: Optional[str] = None) -> Targets:
    mkey = mkey if mkey is not None else model_key(config)
    ratio, src, _n = tokens_per_word(config, mkey)
    budget = max(1.0, float(max_tokens) / ratio)
    first_pct = getattr(config, 'length_first_pct', 85)
    cond_pct = getattr(config, 'length_condense_pct', 70)
    return Targets(
        budget_words=int(budget),
        first=_round10(budget * first_pct / 100.0),
        condense=_round10(budget * cond_pct / 100.0),
        ratio=ratio, ratio_source=src, model=mkey)


def describe_targets(config, max_tokens: int, prompt_key: str,
                     preferred: Optional[int] = None) -> str:
    """Text for Prompt Settings."""
    strat = strategy_for(prompt_key)
    if not strat:
        return ""
    params = {'max_tokens': max_tokens}
    if preferred is not None:
        params['target_words'] = preferred
    first, cond, t, pref = word_limits(config, prompt_key, params)
    model = t.model or "(no model selected)"
    budget_first = t.first
    why = (f"your preferred length; the budget would allow ≈{budget_first}"
           if pref and pref <= budget_first else
           f"{config.length_first_pct}% of the ≈{t.budget_words}-word budget"
           + (f"; preferred {pref} does not fit" if pref else ""))
    fallback = (f"If cut off: rewritten to ≤{cond} words." if strat == 'condense'
                else f"If cut off: continued (up to "
                     f"{config.length_max_continuations} more calls).")
    on = "" if config.length_control_enabled else \
        "\nLength control is OFF (Master Parameters): no recovery."
    return (f"Word limit sent for {model}: {first} words ({why}).\n"
            f"{fallback} Estimate: {t.ratio:.2f} output tokens per word, "
            f"{t.ratio_source}.{on}")


# ── prompt helpers ───────────────────────────────────────────────────

_SECTION_INSTRUCTION = (
    "\n\nLength: write no more than {word_limit} words, and make sure the "
    "text ends with a complete sentence.")
_SUMMARY_INSTRUCTION = (
    "\n\nLength: keep the summary to no more than {word_limit} words.")


def template_with_limit(template: str, prompt_key: str) -> str:
    """Ensure a length-controlled template contains {word_limit}; custom
    templates written before this feature get a one-line instruction
    appended (visible in the prompt approval dialog)."""
    strat = strategy_for(prompt_key)
    if not strat or '{word_limit}' in template:
        return template
    return template + (_SUMMARY_INSTRUCTION if strat == 'continue'
                       else _SECTION_INSTRUCTION)


def condense_prompt(original_prompt: str, draft: str, words: int) -> str:
    out = (original_prompt +
           "\n\n---\nIMPORTANT: An earlier draft of this text was cut off "
           "because it was longer than the length limit. Write the complete "
           f"text again from the beginning in no more than {words} words, "
           "so that it ends properly. Keep citation numbers in the same [n] "
           "format, use only the information provided above, and reply "
           "with only the text itself.")
    if draft and draft.strip():
        out += "\n\nEarlier draft (incomplete, for reference):\n" + draft.strip()
    return out


CONTINUE_MESSAGE = (
    "Your previous reply was cut off by the length limit. Continue from "
    "exactly where it stopped: start with the next line, do not repeat "
    "anything you already wrote, and do not add any introduction or "
    "closing remark.")


# ── text helpers ─────────────────────────────────────────────────────

_SENT_END = re.compile(r'[.!?][\"\'\)\]]*(?=\s|$)')


def trim_to_complete(text: str) -> Tuple[str, bool]:
    """Cut back to the last complete sentence or line. Returns
    (text, changed)."""
    t = (text or "").rstrip()
    if not t:
        return t, False
    ends = [m.end() for m in _SENT_END.finditer(t)]
    nl = t.rfind('\n')
    cut = max(ends[-1] if ends else -1, nl)
    if cut <= 0 or cut >= len(t):
        return t, False
    return t[:cut].rstrip(), True


def trim_to_line(text: str) -> str:
    """For bullet-style summaries: cut back to the last complete line
    (falls back to the last complete sentence)."""
    t = (text or "").rstrip()
    nl = t.rfind('\n')
    if nl > 0:
        return t[:nl].rstrip()
    return trim_to_complete(t)[0]


def join_continuation(prev: str, cont: str) -> str:
    cont = (cont or "").strip('\n')
    if not prev:
        return cont
    if not cont:
        return prev
    return prev.rstrip() + "\n" + cont.lstrip()


# ── the controlled call ──────────────────────────────────────────────

class LengthControlError(RuntimeError):
    """A call failed; .calls holds (usage, seconds) of calls made so far."""
    def __init__(self, message, calls):
        super().__init__(message)
        self.calls = calls


@dataclass
class LengthResult:
    text: str
    target_words: Optional[int] = None
    first_clipped: bool = False
    recovery: str = ""          # '', 'condensed', 'continued'
    extra_calls: int = 0
    trimmed: bool = False       # still too long after recovery: trimmed
    calls: List[Tuple[Optional[Dict[str, Any]], float]] = field(default_factory=list)

    @property
    def flagged(self) -> bool:
        return self.trimmed

    def note(self) -> str:
        if not self.first_clipped:
            return ""
        if self.trimmed:
            return ("The text was still cut off after recovery and was "
                    "trimmed to its last complete sentence — please check "
                    "it.")
        if self.recovery == 'condensed':
            return ("The first draft was cut off at the token limit and was "
                    "rewritten to fit.")
        if self.recovery == 'continued':
            return (f"The text was cut off at the token limit and was "
                    f"continued in {self.extra_calls} more call(s).")
        return "The text was cut off at the token limit."


def _clipped(usage) -> bool:
    return bool(usage) and usage.get('stop_reason') in CLIP_REASONS


def default_call(api) -> Callable:
    """call(prompt, history, params) -> (raw_text, usage, seconds)."""
    def call(prompt, history, params):
        t = time.monotonic()
        try:
            raw = api.query(prompt, history=history, **params)
        except Exception as e:
            e._usage = api.get_last_usage()
            e._secs = time.monotonic() - t
            raise
        return raw, api.get_last_usage(), time.monotonic() - t
    return call


def run(api, config, prompt: str, params: Dict[str, Any], prompt_key: str,
        call: Optional[Callable] = None,
        target: Optional[int] = None) -> LengthResult:
    """Send a length-controlled prompt (already containing its word
    limit) and recover from clipping. Returns a LengthResult; raises
    LengthControlError on an unrecoverable failure."""
    call = call or default_call(api)
    strat = strategy_for(prompt_key) or 'condense'
    enabled = getattr(config, 'length_control_enabled', True)
    params = dict(params or {})
    first_words, condense_words, targets, _pref = word_limits(
        config, prompt_key, params)
    params.pop('target_words', None)      # not an API parameter
    mkey = targets.model
    res = LengthResult(text="", target_words=target or first_words)

    def attempt(p, history=None):
        """-> (text, clipped). Text may be '' when a thinking model spent
        the whole budget before writing."""
        try:
            raw, usage, secs = call(p, history, params)
        except Exception as e:
            usage = getattr(e, '_usage', None)
            secs = getattr(e, '_secs', 0.0)
            calls_attr = getattr(e, 'calls', None)
            if calls_attr:
                res.calls.extend(calls_attr)
                usage = calls_attr[-1][0]
            else:
                res.calls.append((usage, secs))
            if _clipped(usage):
                return "", True      # budget used up before any text
            raise LengthControlError(str(e), list(res.calls))
        res.calls.append((usage, secs))
        return raw or "", _clipped(usage)

    def calibrate(text, usage):
        try:
            words = len(text.split())
            out = int((usage or {}).get('output_tokens') or 0)
            if words >= _MIN_WORDS_FOR_CALIBRATION and out > 0:
                config.update_length_calibration(mkey, out / words)
        except Exception:
            pass

    text, clipped = attempt(prompt)
    if not clipped:
        calibrate(text, res.calls[-1][0])
        res.text = text
        return res
    res.first_clipped = True

    if not enabled:
        res.text, res.trimmed = trim_to_complete(text)
        return res

    if strat == 'condense' or not text.strip():
        # Sections, or a summary with no text at all: rewrite shorter.
        cprompt = condense_prompt(prompt, text, condense_words)
        text2, clipped2 = attempt(cprompt)
        res.extra_calls += 1
        res.recovery = 'condensed'
        if not clipped2:
            res.text = text2
            return res
        best = text2 if text2.strip() else text
        res.text, _ = trim_to_complete(best)
        res.trimmed = True
        if not res.text:
            raise LengthControlError(
                "The response was cut off at the token limit twice with no "
                "usable text. Raise Max Tokens for this prompt.",
                list(res.calls))
        return res

    # Summaries: continue from the last complete line.
    acc = trim_to_line(text)
    res.recovery = 'continued'
    for _ in range(getattr(config, 'length_max_continuations', 2)):
        history = [{'role': 'user', 'content': prompt},
                   {'role': 'assistant', 'content': acc}]
        cont, clipped_c = attempt(CONTINUE_MESSAGE, history)
        res.extra_calls += 1
        if not clipped_c:
            res.text = join_continuation(acc, cont)
            return res
        acc = join_continuation(acc, trim_to_line(cont)) if cont.strip() else acc
    res.text = acc
    res.trimmed = True
    return res


def usage_total(calls) -> Dict[str, Any]:
    """Sum (usage, secs) pairs into one usage dict (for progress counts)."""
    tot = {'input_tokens': 0, 'output_tokens': 0,
           'cache_creation_input_tokens': 0, 'cache_read_input_tokens': 0,
           'reported': False, 'backend': None, 'model': None}
    for u, _s in calls:
        if not u:
            continue
        for k in ('input_tokens', 'output_tokens',
                  'cache_creation_input_tokens', 'cache_read_input_tokens'):
            tot[k] += int(u.get(k) or 0)
        tot['reported'] = tot['reported'] or bool(u.get('reported'))
        tot['backend'] = u.get('backend') or tot['backend']
        tot['model'] = u.get('model') or tot['model']
    return tot


def prepare(config, prompt_key: str, template: str,
            variables: Dict[str, Any], params: Dict[str, Any]):
    """-> (template, variables) ready to format: the template is
    guaranteed to contain {word_limit} (when length control is on) and
    variables carry the computed limit."""
    tpl = template
    if getattr(config, 'length_control_enabled', True):
        tpl = template_with_limit(template, prompt_key)
    first, _c, _t, _p = word_limits(config, prompt_key, params)
    v = dict(variables)
    v['word_limit'] = first
    return tpl, v
