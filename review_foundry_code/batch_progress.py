"""
Shared progress dialog for batch LLM operations.

Every batch loop in ReviewFoundry runs on the GUI thread, one call after
another. BatchProgress wraps such a loop in a window-modal
QProgressDialog that:

  * shows which item is being processed ("Item 3 of 40: Source [12]"),
  * shows the tokens spent so far in this batch, taken from the usage
    data each API response carries (Claude: input/output tokens; Ollama:
    prompt_eval_count/eval_count),
  * offers a Cancel button that the loop checks between items.

The dialog is window-modal, so the rest of the window cannot be edited
while a batch is running -- the same as before, when the loop simply
blocked the UI -- but it now repaints between calls.

Token counting is passive: BatchProgress registers a listener on the
APIManager and counts only calls made on the thread that created it, so
a background "Write All" worker can't leak tokens into another batch's
count. Calls run through LLMWorker threads report through add_usage().
If a response carries no usage data, the dialog says so instead of
showing zeros, and nothing here can raise into the loop.
"""
import threading
import time
from typing import Optional, Dict, Any

from PyQt6.QtWidgets import QProgressDialog, QApplication
from PyQt6.QtCore import Qt


class BatchProgress:
    def __init__(self, parent, title: str, total: int, api=None,
                 cancellable: bool = True, modal: bool = True):
        self.title = title
        self.total = max(0, int(total))
        self.api = api
        self._thread_ids = {threading.get_ident()}
        self._extra = ""
        self._lock = threading.Lock()
        self._t0 = time.monotonic()
        self._cancelled = False
        self._closed = False

        self.calls = 0              # responses received
        self.calls_unreported = 0   # responses with no usage data
        self.input_tokens = 0
        self.output_tokens = 0
        self.cache_write_tokens = 0
        self.cache_read_tokens = 0
        self.backend = None
        self.errors = 0
        self._current = ""
        self.notes = []             # extra lines for summary()

        self.dlg = QProgressDialog(
            "", "Cancel" if cancellable else None, 0, max(1, self.total),
            parent)
        self.dlg.setWindowTitle(title)
        if modal:
            self.dlg.setWindowModality(Qt.WindowModality.WindowModal)
        self.dlg.setMinimumDuration(0)
        self.dlg.setAutoClose(False)
        self.dlg.setAutoReset(False)
        self.dlg.setMinimumWidth(460)
        if not cancellable:
            self.dlg.setCancelButton(None)
        self.dlg.canceled.connect(self._on_cancel)
        self.dlg.setValue(0)
        self._refresh_label()
        self.dlg.show()
        self._pump()

        if api is not None:
            try:
                api.add_usage_listener(self._on_usage)
            except Exception:
                pass

    # ── usage accounting ─────────────────────────────────────────────

    def _on_usage(self, usage: Dict[str, Any]):
        # Called by APIManager on whichever thread made the call.
        if usage.get('thread_id') not in self._thread_ids:
            return
        self.add_usage(usage)

    def allow_thread(self, thread_id: int):
        """Also count calls made on this thread (parallel workers)."""
        with self._lock:
            self._thread_ids = self._thread_ids | {thread_id}

    def set_extra(self, text: str):
        """An extra status line (e.g. parallel / rate-limit status)."""
        self._extra = text or ""

    def add_usage(self, usage: Optional[Dict[str, Any]]):
        """Count one call's usage (safe to call with None)."""
        if not usage:
            return
        try:
            with self._lock:
                self.calls += 1
                self.backend = usage.get('backend') or self.backend
                if not usage.get('reported'):
                    self.calls_unreported += 1
                self.input_tokens += int(usage.get('input_tokens') or 0)
                self.output_tokens += int(usage.get('output_tokens') or 0)
                self.cache_write_tokens += int(
                    usage.get('cache_creation_input_tokens') or 0)
                self.cache_read_tokens += int(
                    usage.get('cache_read_input_tokens') or 0)
        except Exception:
            pass

    def token_line(self) -> str:
        with self._lock:
            calls, unrep = self.calls, self.calls_unreported
            tin, tout = self.input_tokens, self.output_tokens
            cw, cr = self.cache_write_tokens, self.cache_read_tokens
            backend = self.backend
        if calls == 0:
            return "Tokens this batch: none yet"
        if unrep == calls:
            return (f"Tokens this batch: not reported by the API "
                    f"({calls} call{'s' if calls != 1 else ''})")
        line = (f"Tokens this batch: {tin:,} in / {tout:,} out "
                f"({calls} call{'s' if calls != 1 else ''})")
        if cw or cr:
            line += f"  · cache write {cw:,} / read {cr:,}"
        if unrep:
            line += f"  · {unrep} call(s) did not report usage"
        if backend == 'ollama':
            line += "  · local model"
        return line

    def elapsed_seconds(self) -> float:
        return time.monotonic() - self._t0

    # ── loop interface ───────────────────────────────────────────────

    def step(self, index: int, description: str = ""):
        """Call at the start of item `index` (0-based)."""
        if self._closed:
            return
        self._current = description
        try:
            self.dlg.setValue(min(index, max(1, self.total)))
        except Exception:
            pass
        self._refresh_label(index)
        self._pump()

    def note_error(self):
        self.errors += 1

    def was_cancelled(self) -> bool:
        self._pump()
        # The Cancel button emits canceled(); Escape and cancel() only set
        # wasCanceled(). Check both.
        if not self._closed and not self._cancelled:
            try:
                if self.dlg.wasCanceled():
                    self._on_cancel()
            except Exception:
                pass
        return self._cancelled

    def finish(self):
        """Close the dialog and stop counting. Safe to call twice."""
        if self._closed:
            return
        self._closed = True
        if self.api is not None:
            try:
                self.api.remove_usage_listener(self._on_usage)
            except Exception:
                pass
        try:
            # QProgressDialog emits canceled() when closed; disconnect
            # first so finishing normally is not reported as a cancel.
            self.dlg.canceled.disconnect(self._on_cancel)
        except Exception:
            pass
        try:
            self.dlg.setValue(max(1, self.total))
            self.dlg.close()
        except Exception:
            pass

    def summary(self) -> str:
        """One-paragraph summary suitable for a completion message."""
        mins, secs = divmod(int(self.elapsed_seconds()), 60)
        parts = [self.token_line().replace("Tokens this batch: ",
                                           "Tokens: "),
                 f"Elapsed: {mins}m {secs:02d}s"]
        if self.errors:
            parts.append(f"Errors: {self.errors}")
        parts.extend(self.notes)
        if self._cancelled:
            parts.append("Cancelled before completion")
        return "\n".join(parts)

    # ── internals ────────────────────────────────────────────────────

    def _on_cancel(self):
        if self._closed:
            return
        self._cancelled = True
        try:
            self.dlg.setLabelText(
                f"{self.title}\nCancelling after the current call…\n"
                f"{self.token_line()}")
        except Exception:
            pass

    def _refresh_label(self, index: Optional[int] = None):
        if self._cancelled:
            return
        lines = [self.title]
        if index is not None and self.total:
            item = f"Item {min(index + 1, self.total)} of {self.total}"
            if self._current:
                item += f": {self._current}"
            lines.append(item)
        lines.append(self.token_line())
        if self._extra:
            lines.append(self._extra)
        if self.errors:
            lines.append(f"Errors so far: {self.errors}")
        try:
            self.dlg.setLabelText("\n".join(lines))
        except Exception:
            pass

    @staticmethod
    def _pump():
        try:
            QApplication.processEvents()
        except Exception:
            pass
