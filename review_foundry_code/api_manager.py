"""
API manager for querying Claude and Ollama LLMs.
Provides a unified interface for both backends.
"""
import requests
import time
import random
import json
import threading
from typing import Optional, Dict, Any, Callable, List

from PyQt6.QtCore import QObject, pyqtSignal, QThread
from config_manager import build_claude_payload, extract_text, is_known_model
from rate_limits import RateLimitState, BatchCancelled


class LLMWorker(QThread):
    """Background worker for LLM API calls to keep UI responsive."""
    finished = pyqtSignal(str)
    error = pyqtSignal(str)

    def __init__(self, api_manager, prompt: str, params: Dict[str, Any],
                 parent=None, length_key: Optional[str] = None):
        super().__init__(parent)
        self.api_manager = api_manager
        self.prompt = prompt
        self.params = params
        # When set (a prompt key such as 'write_intro'), the call goes
        # through length_control: clipping is detected and recovered.
        self.length_key = length_key
        self.length_result = None
        # Token usage of this worker's call, if the backend reported it.
        # Read it from the finished/error handler (it is set before the
        # signal is emitted).
        self.usage: Optional[Dict[str, Any]] = None

    def run(self):
        if self.length_key:
            from length_control import (run as length_run, usage_total,
                                        LengthControlError)
            try:
                res = length_run(self.api_manager, self.api_manager.config,
                                 self.prompt, self.params, self.length_key)
                self.length_result = res
                self.usage = usage_total(res.calls)
                self.finished.emit(res.text)
            except LengthControlError as e:
                self.usage = usage_total(e.calls)
                self.error.emit(str(e))
            except Exception as e:
                self.usage = self.api_manager.get_last_usage()
                self.error.emit(str(e))
            return
        try:
            result = self.api_manager.query(self.prompt, **self.params)
            self.usage = self.api_manager.get_last_usage()
            self.finished.emit(result)
        except Exception as e:
            self.usage = self.api_manager.get_last_usage()
            self.error.emit(str(e))


def _usage_from_claude(result: Dict[str, Any]) -> Dict[str, Any]:
    """Pull token counts out of a /v1/messages response.

    Defensive by design: a missing or oddly-shaped 'usage' object yields
    a record with reported=False rather than raising, so token tracking
    can never break a call that otherwise succeeded."""
    usage = result.get('usage') if isinstance(result, dict) else None
    usage = usage if isinstance(usage, dict) else {}

    def _int(key):
        try:
            return int(usage.get(key) or 0)
        except (TypeError, ValueError):
            return 0

    return {
        'backend': 'claude',
        'model': result.get('model') if isinstance(result, dict) else None,
        'stop_reason': (result.get('stop_reason')
                        if isinstance(result, dict) else None),
        'input_tokens': _int('input_tokens'),
        'output_tokens': _int('output_tokens'),
        'cache_creation_input_tokens': _int('cache_creation_input_tokens'),
        'cache_read_input_tokens': _int('cache_read_input_tokens'),
        'reported': bool(usage),
    }


def _usage_from_ollama(result: Dict[str, Any], model: str) -> Dict[str, Any]:
    """Pull token counts out of an Ollama /api/chat response."""
    result = result if isinstance(result, dict) else {}

    def _int(key):
        try:
            return int(result.get(key) or 0)
        except (TypeError, ValueError):
            return 0

    reported = 'prompt_eval_count' in result or 'eval_count' in result
    return {
        'backend': 'ollama',
        'model': result.get('model') or model,
        'stop_reason': result.get('done_reason'),
        'input_tokens': _int('prompt_eval_count'),
        'output_tokens': _int('eval_count'),
        'cache_creation_input_tokens': 0,
        'cache_read_input_tokens': 0,
        'reported': reported,
    }


class APIManager:
    """Manages LLM API connections for Claude and Ollama."""

    def __init__(self, config_manager):
        self.config = config_manager
        # Per-thread record of the most recent call's usage, so a QThread
        # worker and the GUI thread never read each other's numbers.
        self._local = threading.local()
        self._usage_lock = threading.Lock()
        self._usage_listeners: List[Callable[[Dict[str, Any]], None]] = []
        self._session_totals = {
            'calls': 0, 'input_tokens': 0, 'output_tokens': 0,
            'cache_creation_input_tokens': 0, 'cache_read_input_tokens': 0,
        }
        # Latest Anthropic rate-limit headers. Always recorded; only
        # consulted (as a gate) by threads running a parallel batch.
        self.rate_state = RateLimitState()

    # ── Parallel-worker gating ───────────────────────────────────────

    def set_thread_gating(self, enabled: bool, cancel_event=None):
        """Mark the CURRENT thread as a parallel batch worker. Its Claude
        calls then wait for rate-limit capacity before sending, and honour
        retry-after on 429s. Called from the batch runner's worker
        initialiser; never set on the GUI thread."""
        self._local.gated = bool(enabled)
        self._local.cancel_event = cancel_event

    def probe_rate_limits(self) -> Dict[str, Any]:
        """Make one minimal Claude call to read the account's rate-limit
        headers. Costs a few tokens. Returns the RateLimitState snapshot,
        with 'throttled': True if the probe itself was rate limited."""
        api_key = self.config.claude_api_key
        model = self.config.claude_model
        if not api_key or not model:
            raise ValueError("Set a Claude API key and model first.")
        data = build_claude_payload(model, "Reply with OK.", 16)
        headers = {"Content-Type": "application/json", "x-api-key": api_key,
                   "anthropic-version": "2023-06-01"}
        try:
            response = requests.post("https://api.anthropic.com/v1/messages",
                                     headers=headers, json=data, timeout=30)
        except requests.RequestException as e:
            raise RuntimeError(f"Network error while checking limits: {e}")
        self.rate_state.update_from_headers(getattr(response, 'headers', None))
        snap_extra = {}
        if response.status_code in (429, 529):
            self.rate_state.record_throttle(
                response.status_code,
                (getattr(response, 'headers', None) or {}).get('retry-after'))
            snap_extra['throttled'] = True
        elif response.status_code >= 400:
            raise RuntimeError(f"Claude API error {response.status_code} "
                               f"while checking limits: {response.text[:300]}")
        else:
            try:
                self._record_usage(_usage_from_claude(response.json()))
            except Exception:
                pass
        snap = self.rate_state.snapshot()
        snap.update(snap_extra)
        return snap

    # ── Usage tracking ───────────────────────────────────────────────

    def get_last_usage(self) -> Optional[Dict[str, Any]]:
        """Usage of the most recent successful response on THIS thread,
        or None if the last call failed before a response arrived."""
        return getattr(self._local, 'last_usage', None)

    def add_usage_listener(self, fn: Callable[[Dict[str, Any]], None]):
        """Register a callback invoked after every response that came
        back, on the thread that made the call. Callbacks must not touch
        Qt widgets (they may run on a worker thread)."""
        with self._usage_lock:
            if fn not in self._usage_listeners:
                self._usage_listeners.append(fn)

    def remove_usage_listener(self, fn):
        with self._usage_lock:
            if fn in self._usage_listeners:
                self._usage_listeners.remove(fn)

    def _record_usage(self, usage: Dict[str, Any]):
        """Store and broadcast one call's usage. Never raises."""
        try:
            usage = dict(usage)
            usage['thread_id'] = threading.get_ident()
            self._local.last_usage = usage
            with self._usage_lock:
                self._session_totals['calls'] += 1
                for k in ('input_tokens', 'output_tokens',
                          'cache_creation_input_tokens',
                          'cache_read_input_tokens'):
                    self._session_totals[k] += int(usage.get(k) or 0)
                listeners = list(self._usage_listeners)
            for fn in listeners:
                try:
                    fn(usage)
                except Exception:
                    pass
        except Exception:
            pass

    def query(self, prompt: str, max_tokens: int = 2000, temperature: float = 0.3,
              top_p: float = None, max_retries: int = 5, initial_delay: int = 1,
              num_ctx: int = 32768, **kwargs) -> str:
        """Route query to the active API backend.

        Optional keyword `history`: earlier turns of a conversation, as a
        list of {'role': 'user'|'assistant', 'content': str}, sent before
        `prompt` (used by length control to ask for a continuation)."""
        history = kwargs.get('history') or None
        # Clear first, so a failed call can't leave the previous call's
        # usage behind to be counted twice.
        self._local.last_usage = None
        active = self.config.active_api
        if active == "claude":
            return self._query_claude(prompt, max_tokens, temperature, top_p,
                                       max_retries, initial_delay,
                                       history=history)
        elif active == "ollama":
            return self._query_ollama(prompt, max_tokens, temperature, top_p,
                                      max_retries, initial_delay, num_ctx,
                                      history=history)
        else:
            raise ValueError(f"Unknown API backend: {active}")

    def _query_claude(self, prompt: str, max_tokens: int, temperature: float,
                      top_p: float, max_retries: int, initial_delay: int,
                      model: str = None, history=None) -> str:
        api_key = self.config.claude_api_key
        if not api_key:
            raise ValueError(
                "No Claude API key configured. Please set it in Prompt Settings.")
     
        # Caller may override, but default to the configured model so this
        # stays consistent with every other call path.
        model = model or self.config.claude_model
        if not model:
            raise ValueError(
                "No Claude model selected. Open Prompt Settings and choose one.")
     
        url = "https://api.anthropic.com/v1/messages"
        headers = {
            "Content-Type": "application/json",
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
        }
     
        # Decides which of temperature / top_p (if any) this model accepts,
        # and clamps max_tokens to its ceiling.
        data = build_claude_payload(model, prompt, max_tokens,
                                    temperature=temperature, top_p=top_p)
        if history:
            data['messages'] = list(history) + data['messages']
     
        # Parallel batch workers only: wait for rate-limit capacity before
        # each attempt. The GUI thread (default, sequential) never gates.
        gated = getattr(self._local, 'gated', False)
        cancel_event = getattr(self._local, 'cancel_event', None)
        est_input = len(prompt) // 4 + 50

        retries = 0
        while retries < max_retries:
            ticket = (self.rate_state.acquire(est_input, cancel_event)
                      if gated else None)
            try:
                response = requests.post(url, headers=headers, json=data,
                                         timeout=120)
                self.rate_state.update_from_headers(
                    getattr(response, 'headers', None))
                response.raise_for_status()
                result = response.json()
                # Record usage before extracting text: a response that hit
                # max_tokens with no text still billed its tokens.
                usage = _usage_from_claude(result)
                self._record_usage(usage)
                self.rate_state.note_output(usage.get('output_tokens'))
                # NOT result['content'][0]['text'] -- on thinking models the
                # first block is a thinking block, so that raises
                # KeyError('text'), which surfaces as the bare message 'text'.
                return extract_text(result)
     
            except requests.exceptions.HTTPError as e:
                status = e.response.status_code
                if status in (429, 529):
                    retry_after = self.rate_state.record_throttle(
                        status, (getattr(e.response, 'headers', None)
                                 or {}).get('retry-after'))
                    if retries == max_retries - 1:
                        raise RuntimeError(
                            f"Rate limit exceeded after {max_retries} retries.")
                    sleep_time = (2 ** retries) * initial_delay + random.uniform(0, 1)
                    if gated:
                        # Honour the server's retry-after (the shared
                        # cooldown also pauses the other workers).
                        self.rate_state.sleep(
                            max(sleep_time, retry_after or 0), cancel_event)
                    else:
                        time.sleep(sleep_time)
                    retries += 1
                else:
                    hint = ""
                    if status == 400 and not is_known_model(model):
                        hint = (f"\n\nNote: '{model}' is not in this build's "
                                f"model table, so only generic parameters were "
                                f"sent. It may require parameters this version "
                                f"does not know about.")
                    raise RuntimeError(
                        f"Claude API error: {status} — {e.response.text}{hint}")
     
            except requests.RequestException as e:
                raise RuntimeError(f"Network error querying Claude: {e}")
            finally:
                self.rate_state.release(ticket)
     
        raise RuntimeError("Max retries exceeded.")


    def _query_ollama(self, prompt: str, max_tokens: int, temperature: float,
                       top_p: float, max_retries: int, initial_delay: int,
                       num_ctx: int, history=None) -> str:
        model = self.config.active_ollama_model
        if not model:
            raise ValueError("No Ollama model selected. Please configure in Prompt Settings.")

        url = f"{self.config.ollama_url}/api/chat"
        headers = {"Content-Type": "application/json"}
        data = {
            "model": model,
            "messages": list(history or []) + [{"role": "user", "content": prompt}],
            "stream": False,
            "options": {
                "num_predict": max_tokens,
                "num_ctx": num_ctx,
            }
        }
        if temperature is not None:
            data["options"]["temperature"] = temperature
        if top_p is not None:
            data["options"]["top_p"] = top_p

        retries = 0
        while retries < max_retries:
            try:
                response = requests.post(url, headers=headers, json=data, timeout=300)
                response.raise_for_status()
                result = response.json()
                self._record_usage(_usage_from_ollama(result, model))
                if 'message' in result and 'content' in result['message']:
                    return result['message']['content']
                raise RuntimeError(f"Unexpected Ollama response: {result}")
            except requests.exceptions.ConnectionError:
                if retries == max_retries - 1:
                    raise RuntimeError("Cannot connect to Ollama. Is it running?")
                sleep_time = (2 ** retries) * initial_delay + random.uniform(0, 1)
                time.sleep(sleep_time)
                retries += 1
            except requests.exceptions.HTTPError as e:
                raise RuntimeError(f"Ollama HTTP error: {e}")
            except requests.RequestException as e:
                raise RuntimeError(f"Ollama error: {e}")
        raise RuntimeError("Max retries exceeded.")

    def get_claude_usage_info(self) -> Optional[Dict]:
        """Token totals for every response received since the app started
        (all backends). Counts come from each response's own usage data;
        there is no separate usage endpoint to query."""
        with self._usage_lock:
            return dict(self._session_totals)

    def test_connection(self) -> str:
        """Test the active API connection."""
        active = self.config.active_api
        try:
            if active == "claude":
                if not self.config.claude_api_key:
                    return "No Claude API key set."
                result = self.query("Reply with only the word 'connected'.",
                                     max_tokens=10, max_retries=1)
                return f"Claude connected. Response: {result}"
            elif active == "ollama":
                if not self.config.active_ollama_model:
                    return "No Ollama model selected."
                result = self.query("Reply with only the word 'connected'.",
                                     max_tokens=10, max_retries=1)
                return f"Ollama connected. Response: {result}"
        except Exception as e:
            return f"Connection failed: {e}"

    def list_ollama_models(self) -> list:
        """Fetch available models from Ollama."""
        try:
            url = f"{self.config.ollama_url}/api/tags"
            response = requests.get(url, timeout=5)
            response.raise_for_status()
            data = response.json()
            return [m['name'] for m in data.get('models', [])]
        except Exception:
            return []
