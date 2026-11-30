"""
Main Review Tab — the primary text editing workspace.
Contains piecemeal section editors for abstract, intro, methods, results, 
discussion, conclusion, and citations. Supports AI writing, context 
configuration, citation validation, and text improvement.
"""
import re
import ast
from functools import partial

from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QScrollArea, QTextEdit, QLabel,
    QPushButton, QGroupBox, QMenu, QComboBox, QCheckBox, QLineEdit,
    QMessageBox, QInputDialog, QFrame, QSplitter, QToolBar, QSizePolicy,
    QDoubleSpinBox, QFormLayout, QDialog
)
from PyQt6.QtCore import Qt, pyqtSignal, QTimer
from PyQt6.QtGui import (
    QAction, QTextCursor, QTextCharFormat, QColor, QFont, QSyntaxHighlighter
)

from dialogs import (
    PromptApprovalDialog, OutputApprovalDialog, ContextConfigDialog
)
from citation_manager import (
    get_preceding_text, semantic_claim_key, semantic_status_map,
    SEMANTIC_APPROVED, SEMANTIC_DISAPPROVED,
)
from batch_progress import BatchProgress
from batch_runner import Job, run_jobs


CITATION_RE = re.compile(r'\[(\d+(?:\s*,\s*\d+)*)\]')

AI_VALIDATION_MODES = [
    ("AI Validates Source",
     "AI checks whether the text before each citation comes from the "
     "cited source (attribution only).\nAn approved citation is "
     "coloured green. This is the original behaviour."),
    ("AI Validates Source Semantics",
     "AI checks whether each claim is a faithful interpretation of its "
     "cited source: not overstated, not reversed, no misreported numbers, "
     "same population, no dropped qualifiers.\nIt does not judge whether "
     "the claim is scientifically true. Claims that pass are coloured "
     "blue; failures stay red.\nThis check has not been evaluated; every "
     "claim still needs human review."),
]


def _now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def format_semantic_record(rec: dict) -> str:
    """Plain-text description of one semantic verdict (copyable)."""
    num = rec.get('number')
    verdict = rec.get('ai_verdict')
    lines = [f"Citation: [{num}]"]
    if rec.get('cited_with'):
        lines.append("Cited together with: "
                     + ", ".join(f"[{n}]" for n in rec['cited_with']))
    if verdict is True:
        lines.append("AI verdict: Supported")
    elif verdict is False:
        lines.append("AI verdict: Not supported / questionable")
    else:
        lines.append("AI verdict: not checked")
    if verdict is False:
        lines.append(f"Error tag: {rec.get('error_tag') or 'unspecified'}")
    if rec.get('explanation'):
        lines.append(f"Explanation: {rec['explanation']}")
    if rec.get('ai_error'):
        lines.append(f"Last error: {rec['ai_error']}")
    lines.append("")
    lines.append(f"Claim: {rec.get('claim', '')}")
    lines.append("")
    status = rec.get('status')
    if status == SEMANTIC_APPROVED:
        lines.append("Current status: semantics approved (blue)")
    elif status == SEMANTIC_DISAPPROVED:
        lines.append("Current status: semantic concern (red)")
    if rec.get('decided_by'):
        lines.append(f"Decided by: {rec['decided_by']}")
    if rec.get('evidence_mode'):
        ev = rec['evidence_mode']
        if rec.get('evidence_truncated'):
            ev += " (truncated for length)"
        lines.append(f"Checked against: {ev}")
    if rec.get('model'):
        lines.append(f"Model: {rec['model']}")
    if rec.get('checked_at'):
        lines.append(f"Checked at (UTC): {rec['checked_at']}")
    return "\n".join(lines)


class _SemanticResultDialog(QDialog):
    """Non-modal window showing one semantic verdict in a copyable text
    box, with buttons to act on it (when `actionable`)."""

    def __init__(self, parent, item, actionable, on_choice=None):
        super().__init__(parent)
        self._item = item
        self._actionable = actionable
        self._on_choice = on_choice
        self._handled = False
        self.setWindowTitle(
            f"Semantic Check: Citation [{item.get('number')}]")
        self.setModal(False)
        layout = QVBoxLayout(self)

        self.text = QTextEdit()
        self.text.setReadOnly(True)
        self.text.setPlainText(format_semantic_record(item))
        layout.addWidget(self.text)

        note = QLabel(
            "<i>An AI aid that has not been evaluated. Please read the "
            "source passage before deciding.</i>")
        note.setWordWrap(True)
        layout.addWidget(note)

        row = QHBoxLayout()
        copy_btn = QPushButton("Copy")
        copy_btn.clicked.connect(self._copy)
        row.addWidget(copy_btn)
        if actionable:
            take = QPushButton("🔍 Take Me There")
            take.setToolTip("Open the source at the passage that best "
                            "matches this claim (text matching).")
            take.clicked.connect(lambda: self._choose('take_me_there'))
            row.addWidget(take)
            row.addStretch()
            for label, choice, tip in (
                    ("✓ Approve Semantics", 'approve_semantics',
                     "The claim faithfully represents the source (blue)."),
                    ("✓ Approve Citation Only", 'approve_citation',
                     "The source is right, semantics not confirmed "
                     "(green)."),
                    ("✗ Disapprove", 'disapprove',
                     "Semantic concern (red)."),
                    ("Skip", 'close', "Leave the colour unchanged.")):
                b = QPushButton(label)
                b.setToolTip(tip)
                b.clicked.connect(lambda _=False, c=choice: self._choose(c))
                row.addWidget(b)
            pending = getattr(parent, '_semantic_pending', None)
            if pending:
                stop = QPushButton(f"Cancel Remaining ({len(pending)})")
                stop.clicked.connect(lambda: self._choose('cancel_all'))
                row.addWidget(stop)
        else:
            row.addStretch()
            close = QPushButton("Close")
            close.clicked.connect(self.close)
            row.addWidget(close)
        layout.addLayout(row)
        self.resize(640, 420)

    @classmethod
    def show_record(cls, parent, item, actionable, on_choice=None):
        dlg = cls(parent, item, actionable, on_choice)
        # Keep a reference so the window isn't garbage-collected.
        parent._semantic_view_dialog = dlg
        dlg.show()
        dlg.raise_()
        return dlg

    def _copy(self):
        from PyQt6.QtWidgets import QApplication
        QApplication.clipboard().setText(self.text.toPlainText())

    def _choose(self, choice):
        if choice == 'take_me_there':
            if self._on_choice:
                self._on_choice(self._item, choice)
            return
        self._handled = True
        self.close()
        if self._on_choice:
            self._on_choice(self._item, choice)

    def closeEvent(self, event):
        if self._actionable and not self._handled:
            self._handled = True
            if self._on_choice:
                self._on_choice(self._item, 'close')
        super().closeEvent(event)


class CitationHighlighter(QSyntaxHighlighter):
    """
    Highlights [x] style citations, colouring each number by its own
    validation status.

    In a multi-citation like [3,7,12] the three numbers are independent
    elements, so they are formatted separately — 3 can be green while 7
    is red.  The surrounding brackets and commas are drawn in a neutral
    grey so the numbers read as distinct items.

    Colour precedence for one number in one place:
      1. a per-claim semantic verdict (blue = semantics approved,
         red = semantic concern), looked up by the claim's text;
      2. otherwise the per-source attribution status (green/red);
      3. otherwise grey (unvalidated).
    """

    STATUS_COLORS = {
        'approved': "#2ecc71",
        'disapproved': "#e74c3c",
        'unvalidated': "#7f8c8d",
        SEMANTIC_APPROVED: "#3498db",
        SEMANTIC_DISAPPROVED: "#e74c3c",
    }
    PUNCTUATION_COLOR = "#b3b9bd"

    def __init__(self, parent, validation_data=None, semantic_data=None):
        super().__init__(parent)
        self.validation_data = validation_data or {}
        self.semantic_data = semantic_data or {}

    def highlightBlock(self, text):
        # A soft line break (Shift+Enter) is U+2028 inside a block but
        # '\n' in toPlainText(); normalise so claims match the stored keys.
        norm = text.replace('\u2028', '\n')
        for match in CITATION_RE.finditer(text):
            # Neutral base for the brackets/commas
            base = QTextCharFormat()
            base.setForeground(QColor(self.PUNCTUATION_COLOR))
            base.setFontWeight(QFont.Weight.Bold)
            self.setFormat(match.start(), match.end() - match.start(), base)

            claim = (get_preceding_text(norm, match.start())
                     if self.semantic_data else None)
            inner_offset = match.start(1)
            for nm in re.finditer(r'\d+', match.group(1)):
                num = int(nm.group(0))
                status = None
                if self.semantic_data:
                    status = self.semantic_data.get(
                        semantic_claim_key(num, claim))
                if not status:
                    status = self.validation_data.get(
                        str(num), {}).get('status', 'unvalidated')
                fmt = QTextCharFormat()
                fmt.setForeground(QColor(self.STATUS_COLORS.get(
                    status, self.STATUS_COLORS['unvalidated'])))
                fmt.setFontWeight(QFont.Weight.Bold)
                fmt.setFontUnderline(True)
                self.setFormat(inner_offset + nm.start(),
                               nm.end() - nm.start(), fmt)


class _HeightGrip(QFrame):
    """A thin horizontal handle under a section editor. Drag to resize
    the editor; double-click to return to automatic height."""

    MIN_HEIGHT = 80

    def __init__(self, section_editor):
        super().__init__(section_editor)
        self._ed = section_editor
        self._drag_y = None
        self._start_h = None
        self.setFixedHeight(7)
        self.setCursor(Qt.CursorShape.SizeVerCursor)
        self.setToolTip("Drag to resize this section. "
                        "Double-click to reset.")
        self.setStyleSheet(
            "_HeightGrip { background: #e3e6e8; border-radius: 3px; }"
            "_HeightGrip:hover { background: #c7ccd0; }")

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_y = event.globalPosition().y()
            self._start_h = self._ed.editor.height()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag_y is not None:
            dy = event.globalPosition().y() - self._drag_y
            self._ed.set_user_height(
                max(self.MIN_HEIGHT, int(self._start_h + dy)))
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self._drag_y = None
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        self._ed.set_user_height(None)
        super().mouseDoubleClickEvent(event)


class SectionEditor(QWidget):
    """
    Editor widget for a single review section (e.g., Introduction).
    Uses a plain QWidget with a collapsible content area — avoids the
    QGroupBox.setCheckable crash entirely.
    """
    content_changed = pyqtSignal(str, str)

    def __init__(self, section_key: str, display_name: str,
                 parent_tab=None, auto_only: bool = False):
        super().__init__()
        self.section_key = section_key
        self.display_name = display_name
        self.parent_tab = parent_tab
        self._collapsed = False
        self._auto_only = auto_only
        self._build_ui()

    def _build_ui(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 6)

        # ── Header row ──
        header = QHBoxLayout()
        self.header_layout = header
        self.collapse_btn = QPushButton("▼")
        self.collapse_btn.setFixedSize(24, 24)
        self.collapse_btn.clicked.connect(self._toggle_collapse)
        header.addWidget(self.collapse_btn)

        header.addWidget(QLabel(f"<b>{self.display_name}</b>"))
        header.addStretch()

        self.write_btn = QPushButton("✦ AI Write")
        self.write_btn.setToolTip("Generate this section using AI")
        self.write_btn.clicked.connect(
            lambda: self.parent_tab.ai_write_section(self.section_key))
        header.addWidget(self.write_btn)

        self.context_btn = QPushButton("📋 Context")
        self.context_btn.setToolTip("Configure what context is sent to the AI")
        self.context_btn.clicked.connect(
            lambda: self.parent_tab.configure_context(self.section_key))
        header.addWidget(self.context_btn)

        # Hide AI buttons for auto-assembled sections (e.g. Citations)
        if self._auto_only:
            self.write_btn.setVisible(False)
            self.context_btn.setVisible(False)

        outer.addLayout(header)

        # ── Collapsible content ──
        self.content_widget = QWidget()
        cw_layout = QVBoxLayout(self.content_widget)
        cw_layout.setContentsMargins(4, 2, 4, 2)

        self.editor = QTextEdit()
        self.editor.setMinimumHeight(150)
        self.editor.setFont(QFont("Georgia", 11))
        self.editor.textChanged.connect(self._on_text_changed)
        self.editor.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.editor.customContextMenuRequested.connect(self._context_menu)
        self.highlighter = CitationHighlighter(self.editor.document())
        cw_layout.addWidget(self.editor)

        # Drag handle to resize this editor's height (the Main tab is a
        # scrolling column of editors, so a per-editor handle stands in
        # for a splitter). Double-click resets to automatic height.
        self.user_height = None
        self.height_grip = _HeightGrip(self)
        cw_layout.addWidget(self.height_grip)

        outer.addWidget(self.content_widget)

        self.setStyleSheet(
            "SectionEditor { border: 1px solid #bbb; border-radius: 4px; "
            "padding: 4px; margin-bottom: 2px; }")

    def add_header_button(self, button):
        """Append an extra button to this section's header row."""
        self.header_layout.addWidget(button)

    # ── collapse helpers ──
    def _toggle_collapse(self):
        self._collapsed = not self._collapsed
        self.content_widget.setVisible(not self._collapsed)
        self.collapse_btn.setText("▶" if self._collapsed else "▼")

    def set_collapsed(self, collapsed: bool):
        self._collapsed = collapsed
        self.content_widget.setVisible(not collapsed)
        self.collapse_btn.setText("▶" if collapsed else "▼")

    # ── text helpers ──
    def _on_text_changed(self):
        self.content_changed.emit(self.section_key, self.editor.toPlainText())

    def set_text(self, text: str):
        self.editor.blockSignals(True)
        self.editor.setPlainText(text or "")
        self.editor.blockSignals(False)

    def get_text(self) -> str:
        return self.editor.toPlainText()

    def update_validation_data(self, data: dict, semantic: dict = None):
        self.highlighter.validation_data = data
        if semantic is not None:
            self.highlighter.semantic_data = semantic
        self.highlighter.rehighlight()

    # ── height handling (see _HeightGrip) ──
    def set_user_height(self, h):
        self.user_height = h
        self.apply_list_view_height()

    def apply_list_view_height(self):
        """Height used when several sections are shown at once."""
        if self.user_height:
            self.editor.setFixedHeight(self.user_height)
        else:
            self.release_height()

    def release_height(self, minimum: int = 150):
        """Let the editor size freely (isolated single-section view)."""
        self.editor.setMinimumHeight(minimum)
        self.editor.setMaximumHeight(16777215)

    # ── context menu with citation actions ──
    def _context_menu(self, pos):
        menu = self.editor.createStandardContextMenu()
        menu.addSeparator()

        cursor = self.editor.textCursor()
        selected = cursor.selectedText()
        if selected:
            improve_action = QAction("✦ Improve Selected Text", self)
            improve_action.triggered.connect(
                lambda: self.parent_tab.improve_text(self.section_key, selected))
            menu.addAction(improve_action)

        # ── Citation detection at click position ──
        # Work in absolute document coordinates rather than block-relative
        # ones: the downstream actions need to edit an exact location, and
        # a block offset alone can't identify which of several identical
        # citations was clicked.
        from citation_manager import span_at_position, part_at_position

        full_text = self.editor.toPlainText()
        abs_pos = self.editor.cursorForPosition(pos).position()
        span = span_at_position(full_text, abs_pos)

        if span:
            part = part_at_position(span, abs_pos)
            if part is not None:
                self._add_citation_actions(menu, span, part)

        menu.exec(self.editor.mapToGlobal(pos))

    def _add_citation_actions(self, menu, span, part):
        """
        Add citation actions for the single number the user clicked.

        For a multi-citation the clicked number is the target; the other
        numbers in the bracket are left completely alone.  Bulk actions
        for the whole bracket are still available in a submenu.
        """
        num = part['number']
        is_multi = len(span['numbers']) > 1
        suffix = f" in {span['match']}" if is_multi else ""

        menu.addSeparator()
        header = menu.addAction(f"── Citation [{num}]{suffix} ──")
        header.setEnabled(False)

        view_act = QAction(f"View Source [{num}]", self)
        view_act.triggered.connect(
            lambda: self.parent_tab.view_citation_sources([num]))
        menu.addAction(view_act)

        sk = self.section_key
        semantic_mode = self.parent_tab.semantic_mode()

        app_act = QAction(f"✓ Approve [{num}]", self)
        app_act.setToolTip("Mark the source as correctly cited (green).")
        app_act.triggered.connect(
            lambda: self.parent_tab.validate_citation(
                [num], "approved", section_key=sk, span=span))
        menu.addAction(app_act)

        sem_act = QAction(f"✓ Approve Semantics [{num}]", self)
        sem_act.triggered.connect(
            lambda: self.parent_tab.approve_semantics(sk, span, [num]))
        menu.addAction(sem_act)

        dis_act = QAction(f"✗ Disapprove [{num}]", self)
        dis_act.triggered.connect(
            lambda: self.parent_tab.validate_citation(
                [num], "disapproved", section_key=sk, span=span))
        menu.addAction(dis_act)

        auto_act = QAction(f"🔍 Auto-Detect [{num}] (regex)", self)
        auto_act.triggered.connect(
            lambda: self.parent_tab.auto_detect_citation(
                self.section_key, span, [num]))
        menu.addAction(auto_act)

        ai_label = (f"✦ AI-Detect [{num}] (semantics)" if semantic_mode
                    else f"✦ AI-Detect [{num}]")
        ai_act = QAction(ai_label, self)
        ai_act.triggered.connect(
            lambda: self.parent_tab.ai_detect_citation(
                self.section_key, span, [num]))
        menu.addAction(ai_act)

        note = self.parent_tab.semantic_note_for(sk, span, num)
        if note:
            note_act = QAction(f"View Semantic Verdict [{num}]", self)
            note_act.triggered.connect(
                lambda: self.parent_tab.show_semantic_note(sk, span, num))
            menu.addAction(note_act)

        swap_act = QAction(f"🔄 Find Best Source & Swap [{num}]", self)
        swap_act.triggered.connect(
            lambda: self.parent_tab.swap_citation(
                self.section_key, span, part))
        menu.addAction(swap_act)

        if not is_multi:
            return

        # ── Bulk actions on the whole bracket ──
        all_nums = list(span['numbers'])
        sub = menu.addMenu(f"Entire citation {span['match']}")

        view_all = QAction(f"View All Sources {span['match']}", self)
        view_all.triggered.connect(
            lambda: self.parent_tab.view_citation_sources(all_nums))
        sub.addAction(view_all)

        app_all = QAction("✓ Approve All", self)
        app_all.triggered.connect(
            lambda: self.parent_tab.validate_citation(
                all_nums, "approved", section_key=sk, span=span))
        sub.addAction(app_all)

        sem_all = QAction("✓ Approve All Semantics", self)
        sem_all.triggered.connect(
            lambda: self.parent_tab.approve_semantics(sk, span, all_nums))
        sub.addAction(sem_all)

        dis_all = QAction("✗ Disapprove All", self)
        dis_all.triggered.connect(
            lambda: self.parent_tab.validate_citation(
                all_nums, "disapproved", section_key=sk, span=span))
        sub.addAction(dis_all)

        auto_all = QAction("🔍 Auto-Detect All (regex)", self)
        auto_all.triggered.connect(
            lambda: self.parent_tab.auto_detect_citation(
                self.section_key, span, all_nums))
        sub.addAction(auto_all)

        ai_all = QAction("✦ AI-Detect All (semantics)" if semantic_mode
                         else "✦ AI-Detect All", self)
        ai_all.triggered.connect(
            lambda: self.parent_tab.ai_detect_citation(
                self.section_key, span, all_nums))
        sub.addAction(ai_all)


# ═══════════════════════════════════════════════════════════════════
#  Main Review Tab
# ═══════════════════════════════════════════════════════════════════

class MainReviewTab(QWidget):
    """The main review editing tab."""

    section_changed = pyqtSignal()
    request_sources_pop = pyqtSignal(list)
    request_navigate_to_source = pyqtSignal(int, str, int)  # source_number, excerpt, detail_tab_index
    sources_renumbered = pyqtSignal()  # source numbering/order changed

    def __init__(self, config_manager, api_manager, session, parent=None):
        super().__init__(parent)
        self.config = config_manager
        self.api = api_manager
        self.session = session
        self.section_editors = {}
        self._build_ui()
        self._load_from_session()

    # ── UI construction ──────────────────────────────────────────────

    def _build_ui(self):
        layout = QVBoxLayout(self)

        # Top toolbar
        top_bar = QHBoxLayout()
        top_bar.addWidget(QLabel("Paper Topic:"))
        self.topic_edit = QLineEdit()
        self.topic_edit.setPlaceholderText(
            "Enter the topic of your systematic review")
        self.topic_edit.textChanged.connect(self._on_topic_changed)
        top_bar.addWidget(self.topic_edit)

        self.citation_val_box = QComboBox()
        self.citation_val_box.addItems(['Validate Citations Using Summaries', 'Validate Citations Using Full-Texts'])
        self.citation_val_box.setCurrentIndex(0)
        self.citation_val_box.setItemData(
            0, "Compare citations against each source's AI-generated "
               "summary (falls back to full text, then abstract).\n"
               "Cheaper, but a semantic check against a summary only "
               "shows agreement with the summary, not the paper.",
            Qt.ItemDataRole.ToolTipRole)
        self.citation_val_box.setItemData(
            1, "Compare citations against each source's full text.\n"
               "More expensive for AI validation, but checks against the "
               "paper itself.",
            Qt.ItemDataRole.ToolTipRole)
        self.citation_val_box.setToolTip(
            "Which source text the citation validators compare against.")
        top_bar.addWidget(self.citation_val_box)

        self.ai_val_mode_box = QComboBox()
        for i, (label, tip) in enumerate(AI_VALIDATION_MODES):
            self.ai_val_mode_box.addItem(label)
            self.ai_val_mode_box.setItemData(
                i, tip, Qt.ItemDataRole.ToolTipRole)
        self.ai_val_mode_box.setCurrentIndex(0)
        self.ai_val_mode_box.setToolTip(
            "What AI validation checks, for both right-click AI-Detect and "
            "Validate All Citations → AI Validation.\n"
            "Hover over each option for details.")
        top_bar.addWidget(self.ai_val_mode_box)

        thesis_btn = QPushButton("Thesis")
        thesis_btn.clicked.connect(self._manage_thesis)
        top_bar.addWidget(thesis_btn)

        write_all_btn = QPushButton("✦ Write All Sections")
        write_all_btn.setToolTip(
            "Auto-write the entire review using current context")
        write_all_btn.clicked.connect(self._write_all)
        top_bar.addWidget(write_all_btn)

        validate_all_btn = QPushButton("Validate All Citations")
        validate_all_btn.clicked.connect(self._validate_all_citations)
        top_bar.addWidget(validate_all_btn)
        layout.addLayout(top_bar)

        # View controls
        view_bar = QHBoxLayout()
        view_bar.addWidget(QLabel("View:"))
        all_btn = QPushButton("All Sections")
        all_btn.clicked.connect(self._show_all_sections)
        view_bar.addWidget(all_btn)
        for name in ["Abstract", "Intro", "Methods", "Results",
                      "Discussion", "Conclusion", "Citations"]:
            btn = QPushButton(name)
            btn.clicked.connect(partial(self._show_single_section,
                                        name.lower()))
            view_bar.addWidget(btn)
        # Results subsection isolator
        self.results_sub_combo = QComboBox()
        self.results_sub_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.results_sub_combo.setMinimumWidth(140)
        self.results_sub_combo.setPlaceholderText("Results subsection…")
        view_bar.addWidget(self.results_sub_combo)
        self.results_sub_go_btn = QPushButton("Go")
        self.results_sub_go_btn.setToolTip(
            "Isolate the selected results subsection")
        self.results_sub_go_btn.clicked.connect(
            self._show_selected_results_subsection)
        view_bar.addWidget(self.results_sub_go_btn)

        view_bar.addStretch()
        layout.addLayout(view_bar)

        # Scrollable section area
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        self.sections_container = QWidget()
        self.sections_layout = QVBoxLayout(self.sections_container)

        for key, display in [("abstract", "Abstract"),
                              ("intro", "Introduction"),
                              ("methods", "Methods")]:
            ed = SectionEditor(key, display, parent_tab=self)
            ed.content_changed.connect(self._on_section_changed)
            self.section_editors[key] = ed
            self.sections_layout.addWidget(ed)

        # Results: header + dynamic sub-editors
        self.results_header_widget = QWidget()
        rh_layout = QHBoxLayout(self.results_header_widget)
        rh_layout.setContentsMargins(0, 8, 0, 0)
        rh_layout.addWidget(QLabel("<b>── Results ──</b>"))
        rh_layout.addStretch()
        gen_btn = QPushButton("✦ Generate Results Topics")
        gen_btn.clicked.connect(self._generate_results_topics)
        rh_layout.addWidget(gen_btn)
        add_btn = QPushButton("+ Add Subsection")
        add_btn.clicked.connect(self._add_results_subsection)
        rh_layout.addWidget(add_btn)
        rm_btn = QPushButton("- Remove Subsection")
        rm_btn.clicked.connect(self._remove_results_subsection)
        rh_layout.addWidget(rm_btn)
        self.sections_layout.addWidget(self.results_header_widget)

        self.results_editors_container = QWidget()
        self.results_editors_layout = QVBoxLayout(
            self.results_editors_container)
        self.results_editors_layout.setContentsMargins(20, 0, 0, 0)
        self.sections_layout.addWidget(self.results_editors_container)

        for key, display in [("discussion", "Discussion"),
                              ("conclusion", "Conclusion")]:
            ed = SectionEditor(key, display, parent_tab=self)
            ed.content_changed.connect(self._on_section_changed)
            self.section_editors[key] = ed
            self.sections_layout.addWidget(ed)

        # Citations section — auto-assembled, no AI Write / Context
        citations_ed = SectionEditor(
            "citations", "Citations (auto-assembled)",
            parent_tab=self, auto_only=True)
        citations_ed.editor.setReadOnly(True)
        citations_ed.editor.setStyleSheet(
            "QTextEdit { background-color: #f8f8f0; }")
        citations_ed.content_changed.connect(self._on_section_changed)

        self.renumber_btn = QPushButton("⇅ Renumber Sequentially")
        self.renumber_btn.setToolTip(
            "Renumber sources so those cited in the review become 1..n in "
            "order of first appearance, with uncited sources following "
            "after. Updates in-text citations, the reference list and the "
            "Sources tab.")
        self.renumber_btn.clicked.connect(self.renumber_sources_sequentially)
        citations_ed.add_header_button(self.renumber_btn)

        self.section_editors["citations"] = citations_ed
        self.sections_layout.addWidget(citations_ed)

        # Spacer widget that can be hidden when a single section is isolated
        self._bottom_spacer = QWidget()
        self._bottom_spacer.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)
        self.sections_layout.addWidget(self._bottom_spacer)
        scroll.setWidget(self.sections_container)
        layout.addWidget(scroll)

    # ── Session I/O ──────────────────────────────────────────────────

    def _load_from_session(self):
        self.topic_edit.setText(self.session.paper_topic or "")
        for key in ["abstract", "intro", "methods",
                     "discussion", "conclusion"]:
            val = getattr(self.session, key, None)
            if key in self.section_editors:
                self.section_editors[key].set_text(val or "")
                self.section_editors[key].update_validation_data(
                    self.session.citation_validations, self._semantic_map())
        # Update citation validation highlighting on the citations editor
        if 'citations' in self.section_editors:
            self.section_editors['citations'].update_validation_data(
                self.session.citation_validations, self._semantic_map())
        self._rebuild_results_editors()
        self._rebuild_citations()

    def _rebuild_results_editors(self):
        for k in [k for k in self.section_editors if k.startswith('results_')]:
            ed = self.section_editors.pop(k)
            self.results_editors_layout.removeWidget(ed)
            ed.setParent(None)
            ed.deleteLater()

        for i, rs in enumerate(self.session.results):
            key = f"results_{i}"
            title = rs.get('section', f'Subsection {i+1}')
            ed = SectionEditor(key, f"Results: {title}", parent_tab=self)
            ed.content_changed.connect(self._on_section_changed)
            ed.set_text(rs.get('text', ''))
            ed.update_validation_data(self.session.citation_validations,
                                      self._semantic_map())
            self.section_editors[key] = ed
            self.results_editors_layout.addWidget(ed)

        self._update_results_sub_combo()

    def refresh_from_session(self):
        self._load_from_session()

    # ── Signals ──────────────────────────────────────────────────────

    def _on_topic_changed(self, text):
        self.session.paper_topic = text
        self.section_changed.emit()

    def _on_section_changed(self, section_key: str, text: str):
        if section_key.startswith('results_'):
            idx = int(section_key.split('_')[1])
            if idx < len(self.session.results):
                self.session.results[idx]['text'] = text
        else:
            setattr(self.session, section_key, text if text else None)
        # Auto-rebuild the citations list whenever any content section changes
        # (but not when citations itself changes, to avoid recursion)
        if section_key != 'citations':
            self._rebuild_citations()
        self.section_changed.emit()

    def _rebuild_citations(self):
        """
        Scan all review text for [N] style citations, look up each
        source's citation string, and auto-populate the Citations editor.
        Uses original source numbers (no reordering — that's export-only).
        """
        from citation_manager import (
            get_cited_numbers_in_order, build_reference_list)

        cited_numbers = sorted(set(get_cited_numbers_in_order(self.session)))
        if not cited_numbers:
            self._set_citations_text("")
            return

        self._set_citations_text(
            build_reference_list(self.session, cited_numbers))

    # ── Sequential renumbering ───────────────────────────────────────

    def _reload_section_texts(self):
        """Push session text back into every editor without re-triggering
        change signals (used after an out-of-band rewrite)."""
        for key in ("abstract", "intro", "methods",
                    "discussion", "conclusion"):
            if key in self.section_editors:
                self.section_editors[key].set_text(
                    getattr(self.session, key, None) or "")
        for i, rs in enumerate(self.session.results):
            key = f"results_{i}"
            if key in self.section_editors:
                self.section_editors[key].set_text(rs.get('text') or "")

    def renumber_sources_sequentially(self):
        """
        Renumber sources so cited ones are 1..n in order of first
        appearance and uncited ones follow at n+1..N, updating the in-text
        citations, the reference list and the Sources tab ordering.

        With no citations present this simply collapses the existing
        numbering to a gap-free sequence.
        """
        from citation_manager import (
            build_sequential_renumber_mapping, apply_renumbering)

        if not self.session.sources:
            QMessageBox.information(
                self, "No Sources",
                "There are no sources to renumber.")
            return

        plan = build_sequential_renumber_mapping(self.session)
        mapping = plan['mapping']
        if not mapping:
            QMessageBox.information(
                self, "Nothing to Renumber",
                "No numbered sources or citations were found.")
            return

        cited_count = len(plan['order'])
        unused_count = len(plan['unused'])

        if plan['is_noop']:
            QMessageBox.information(
                self, "Already Sequential",
                f"Numbering is already sequential.\n\n"
                f"Cited sources: {cited_count}\n"
                f"Uncited sources: {unused_count}")
            return

        # ── Confirmation, with the phantom warning up front ──
        detail = [
            f"  • {cited_count} cited source(s) → 1–{cited_count}"
            if cited_count else "  • No citations found in the review body",
        ]
        if unused_count:
            start = cited_count + 1
            detail.append(
                f"  • {unused_count} uncited source(s) → "
                f"{start}–{start + unused_count - 1}")
        body = (
            "Sources will be renumbered and reordered:\n\n"
            + "\n".join(detail) +
            "\n\nIn-text citations, the reference list, validation "
            "states, per-section context selections and the Sources tab "
            "order will all be updated to match.")
        if plan['phantom']:
            phantom_str = ', '.join(f'[{n}]' for n in plan['phantom'])
            body += (
                f"\n\n⚠ Warning: {phantom_str} "
                f"{'is' if len(plan['phantom']) == 1 else 'are'} cited in "
                f"the text but {'has' if len(plan['phantom']) == 1 else 'have'} "
                f"no matching source. "
                f"{'It' if len(plan['phantom']) == 1 else 'They'} will still "
                f"reserve a number so the text stays consistent, leaving a "
                f"gap in the reference list.")

        reply = QMessageBox.question(
            self, "Renumber Sequentially",
            body + "\n\nContinue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        if reply != QMessageBox.StandardButton.Yes:
            return

        summary = apply_renumbering(self.session, mapping)

        # Refresh every view that depends on source numbers
        self._reload_section_texts()
        for ed in self.section_editors.values():
            ed.update_validation_data(self.session.citation_validations,
                                      self._semantic_map())
        self._rebuild_citations()

        self.sources_renumbered.emit()
        self.section_changed.emit()

        msg = (f"Renumbering complete.\n\n"
               f"Cited sources: {cited_count} (now 1–{cited_count})\n"
               f"Uncited sources: {unused_count}\n"
               f"Total sources: {summary['sources_renumbered']}")
        if summary['dropped_validations']:
            msg += (f"\n\nDiscarded {summary['dropped_validations']} stale "
                    f"validation record(s) that referenced sources which "
                    f"no longer exist.")
        QMessageBox.information(self, "Renumbered", msg)

    def _set_citations_text(self, text: str):
        """Set the citations editor text without triggering a change loop."""
        if 'citations' not in self.section_editors:
            return
        ed = self.section_editors['citations']
        ed.editor.blockSignals(True)
        ed.editor.setPlainText(text)
        ed.editor.blockSignals(False)
        self.session.citations = text if text else None

    # ── View toggling ────────────────────────────────────────────────

    def _show_all_sections(self):
        for ed in self.section_editors.values():
            ed.setVisible(True)
            ed.set_collapsed(False)
            ed.apply_list_view_height()
            ed.height_grip.setVisible(True)
            ed.setSizePolicy(
                QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        self.results_header_widget.setVisible(True)
        self.results_editors_container.setVisible(True)
        self._bottom_spacer.setVisible(True)

    def _show_single_section(self, section_key: str):
        is_results = section_key == "results"
        for key, ed in self.section_editors.items():
            if is_results:
                show = key.startswith("results_")
            else:
                show = (key == section_key)
            ed.setVisible(show)
            if show:
                ed.set_collapsed(False)
                # Several results subsections shown together keep their
                # dragged heights; a single isolated section fills the view.
                if is_results:
                    ed.apply_list_view_height()
                else:
                    ed.release_height()
                ed.height_grip.setVisible(is_results)
                ed.setSizePolicy(
                    QSizePolicy.Policy.Preferred,
                    QSizePolicy.Policy.Expanding)
            else:
                ed.setSizePolicy(
                    QSizePolicy.Policy.Preferred,
                    QSizePolicy.Policy.Preferred)
        self.results_header_widget.setVisible(is_results)
        self.results_editors_container.setVisible(is_results)
        # Hide the bottom spacer so the visible editor(s) can expand
        self._bottom_spacer.setVisible(False)

    def _show_selected_results_subsection(self):
        """Isolate the results subsection currently selected in the combo."""
        idx = self.results_sub_combo.currentIndex()
        if idx < 0 or idx >= len(self.session.results):
            return
        target_key = f"results_{idx}"
        for key, ed in self.section_editors.items():
            show = (key == target_key)
            ed.setVisible(show)
            if show:
                ed.set_collapsed(False)
                ed.release_height()
                ed.height_grip.setVisible(False)
                ed.setSizePolicy(
                    QSizePolicy.Policy.Preferred,
                    QSizePolicy.Policy.Expanding)
            else:
                ed.setSizePolicy(
                    QSizePolicy.Policy.Preferred,
                    QSizePolicy.Policy.Preferred)
        self.results_header_widget.setVisible(False)
        self.results_editors_container.setVisible(True)
        self._bottom_spacer.setVisible(False)

    def _update_results_sub_combo(self):
        """Refresh the results-subsection combo box from session data."""
        self.results_sub_combo.blockSignals(True)
        self.results_sub_combo.clear()
        for i, rs in enumerate(self.session.results):
            title = rs.get('section', f'Subsection {i + 1}')
            self.results_sub_combo.addItem(title)
        self.results_sub_combo.blockSignals(False)

    # ── Thesis ───────────────────────────────────────────────────────

    def _manage_thesis(self):
        current = self.session.thesis or ""
        dlg = QInputDialog(self)
        dlg.setWindowTitle("Thesis Statement")
        dlg.setLabelText(
            "Thesis (optional — guides results subsection generation):")
        dlg.setTextValue(current)
        dlg.setOption(
            QInputDialog.InputDialogOption.UsePlainTextEditForTextInput)
        dlg.resize(600, 300)
        if dlg.exec():
            self.session.thesis = dlg.textValue()
            self.section_changed.emit()

    # ── Context building ─────────────────────────────────────────────

    def _build_context_string(self, section_key: str) -> str:
        config = self.session.section_contexts.get(section_key, {})
        parts = []

        # Sections that should NOT include source summaries by default
        # (they already receive review_string in their prompts)
        no_default_summaries = {'discussion', 'conclusion', 'abstract'}
        has_saved_config = bool(config)

        # Source summaries
        summary_nums = config.get('summaries', [])
        limit = config.get('summary_limit', 0)
        source_dict = {}

        # Only include summaries if there's a saved config with explicit
        # selections, OR if this is a section that defaults to including them
        if has_saved_config and summary_nums:
            for s in self.session.sources:
                src = s if isinstance(s, dict) else s
                num = src.get('number')
                if num in summary_nums:
                    summary = src.get('summary')
                    if summary:
                        source_dict[num] = summary
        elif not has_saved_config and section_key not in no_default_summaries:
            # Default: include non-rejected summaries for intro/results sections
            for s in self.session.sources:
                src = s if isinstance(s, dict) else s
                # Never include rejected sources by default
                if src.get('rating') is False:
                    continue
                num = src.get('number')
                summary = src.get('summary')
                if summary:
                    source_dict[num] = summary
        # else: no saved config + discussion/conclusion/abstract = empty

        if limit > 0:
            source_dict = dict(list(source_dict.items())[:limit])
        if source_dict:
            parts.append(f"Source Summaries: {source_dict}")

        # Full texts
        for s in self.session.sources:
            src = s if isinstance(s, dict) else s
            if src.get('number') in config.get('full_texts', []) \
               and src.get('full_text'):
                parts.append(
                    f"Full Text [{src['number']}]: "
                    f"{src['full_text'][:3000]}")

        # Topics
        for t in self.session.topics:
            top = t if isinstance(t, dict) else t
            if top.get('topic_id') in config.get('topics', []) \
               and top.get('text'):
                parts.append(f"Topic — {top['title']}: {top['text']}")

        # Statistics
        for st in self.session.statistics:
            stat = st if isinstance(st, dict) else st
            if stat.get('stat_id') in config.get('statistics', []):
                parts.append(
                    f"Statistic — {stat['question']}: "
                    f"{stat.get('text_response', '')}")

        # Review sections as context
        for ref in config.get('review_sections', []):
            if ref.startswith('results_'):
                idx = int(ref.split('_')[1])
                if idx < len(self.session.results):
                    rs = self.session.results[idx]
                    parts.append(
                        f"Results - {rs.get('section', '')}: "
                        f"{rs.get('text', '')}")
            else:
                val = getattr(self.session, ref, None)
                if val:
                    parts.append(f"{ref.capitalize()}: {val}")

        return "\n\n".join(parts) if parts else ""

    # ── AI write ─────────────────────────────────────────────────────

    def ai_write_section(self, section_key: str):
        if not self.session.paper_topic:
            QMessageBox.warning(self, "No Topic",
                                "Please set a paper topic first.")
            return
        if not self.config.claude_api_key \
           and self.config.active_api == "claude":
            from dialogs import PromptSettingsDialog
            PromptSettingsDialog(self.config, self.api, self).exec()
            return

        context = self._build_context_string(section_key)

        prompt_key_map = {
            'abstract': 'write_abstract',
            'intro': 'write_intro',
            'methods': 'write_methods',
            'discussion': 'write_discussion',
            'conclusion': 'write_conclusion',
        }

        if section_key.startswith('results_'):
            prompt_key = 'write_results_section'
            idx = int(section_key.split('_')[1])
            section_title = self.session.results[idx].get('section', 'Untitled')
            thesis_clause = ""
            if self.session.thesis:
                thesis_clause = (
                    f"The thesis of this review is: "
                    f"{self.session.thesis}. ")
            variables = {
                'topic': self.session.paper_topic,
                'section_title': section_title,
                'thesis_clause': thesis_clause,
                'review_string': self.session.build_review_string(),
                'context': context,
            }
        elif section_key == 'methods':
            prompt_key = 'write_methods'
            sections_list = ', '.join(
                rs.get('section', 'Untitled')
                for rs in self.session.results)
            variables = {
                'topic': self.session.paper_topic,
                'methods_notes': '',
                'screening_approach':
                    'relevance assessment and inclusion criteria',
                'section_list': sections_list or 'TBD',
            }
        else:
            prompt_key = prompt_key_map.get(section_key, 'write_intro')
            variables = {
                'topic': self.session.paper_topic,
                'review_string': self.session.build_review_string(),
                'context': context,
            }

        from length_control import prepare as prepare_length
        params = self.config.get_params_for_prompt(prompt_key)
        # Adds the computed {word_limit} (see length_control).
        prompt_template, variables = prepare_length(
            self.config, prompt_key, self.config.get_prompt(prompt_key),
            variables, params)
        dlg = PromptApprovalDialog(
            prompt_key, prompt_template, variables, self.config, self)
        if dlg.exec():
            formatted_prompt = dlg.get_formatted_prompt()
            try:
                from api_manager import LLMWorker
                self._active_worker = LLMWorker(
                    self.api, formatted_prompt, params,
                    length_key=prompt_key)
                self._active_section_key = section_key
                self._active_worker.finished.connect(
                    self._on_ai_write_complete)
                self._active_worker.error.connect(self._on_ai_error)
                self.section_editors[section_key].write_btn.setEnabled(False)
                self.section_editors[section_key].write_btn.setText(
                    "⏳ Writing...")
                self._active_worker.start()
            except Exception as e:
                QMessageBox.critical(self, "Error", str(e))

    def _on_ai_write_complete(self, result: str):
        key = self._active_section_key
        if key in self.section_editors:
            self.section_editors[key].write_btn.setEnabled(True)
            self.section_editors[key].write_btn.setText("✦ AI Write")

        lr = getattr(self._active_worker, 'length_result', None)
        dlg = OutputApprovalDialog(key, result, self,
                                   note=lr.note() if lr else "")
        if dlg.exec() and dlg.approved:
            if key in self.section_editors:
                self.section_editors[key].set_text(result)
                self._on_section_changed(key, result)

    def _on_ai_error(self, error_msg: str):
        key = self._active_section_key
        if key in self.section_editors:
            self.section_editors[key].write_btn.setEnabled(True)
            self.section_editors[key].write_btn.setText("✦ AI Write")
        QMessageBox.critical(self, "AI Error", error_msg)

    # ── Context config dialog ────────────────────────────────────────

    def configure_context(self, section_key: str):
        current = self.session.section_contexts.get(section_key, {})
        dlg = ContextConfigDialog(section_key, self.session, current, self)
        if dlg.exec():
            self.session.section_contexts[section_key] = dlg.get_config()
            self.section_changed.emit()

    # ── Text improvement ─────────────────────────────────────────────

    def improve_text(self, section_key: str, selected_text: str):
        prompt_template = self.config.get_prompt('improve_text')
        variables = {'selected_text': selected_text}
        dlg = PromptApprovalDialog(
            'improve_text', prompt_template, variables, self.config, self)
        if dlg.exec():
            formatted = dlg.get_formatted_prompt()
            params = self.config.get_params_for_prompt('improve_text')
            try:
                result = self.api.query(formatted, **params)
                out_dlg = OutputApprovalDialog(
                    "Text Improvement", result, self)
                if out_dlg.exec() and out_dlg.approved:
                    editor = self.section_editors[section_key].editor
                    cursor = editor.textCursor()
                    cursor.insertText(result)
            except Exception as e:
                QMessageBox.critical(self, "Error", str(e))

    # ── Citation actions ─────────────────────────────────────────────

    def view_citation_sources(self, numbers: list):
        self.request_sources_pop.emit(numbers)

    def validate_citation(self, numbers: list, status: str,
                          section_key=None, span=None):
        """Set the per-source attribution status (green/red).

        When called from a right-click on a specific citation, any
        semantic status on that claim is cleared too, so the colour the
        user just chose is the colour they see (a semantic verdict would
        otherwise take precedence)."""
        for n in numbers:
            self.session.citation_validations[str(n)] = {
                'status': status, 'validation_method': 'manual'}
        if section_key is not None and span is not None:
            from citation_manager import claim_record, REVIEW_MANUAL
            for num, key, claim in self._claim_keys(
                    section_key, span, numbers):
                rec = claim_record(self.session, key) if claim.strip() else None
                if rec is not None:
                    rec['status'] = None
                    rec['decided_by'] = 'manual'
                    rec['decided_at'] = _now_iso()
                    rec['manual_verdict'] = status
                    rec['review_type'] = REVIEW_MANUAL
        self._refresh_highlights()
        self.section_changed.emit()

    # ── Semantic validation: shared helpers ──────────────────────────

    def semantic_mode(self) -> bool:
        """True when the AI dropdown is set to validate semantics."""
        return self.ai_val_mode_box.currentIndex() == 1

    def _semantic_map(self) -> dict:
        return semantic_status_map(self.session)

    def _refresh_highlights(self):
        sem = self._semantic_map()
        for ed in self.section_editors.values():
            ed.update_validation_data(self.session.citation_validations, sem)

    def _claim_keys(self, section_key, span, numbers):
        """[(number, claim key, claim text)] for the clicked citation."""
        if section_key not in self.section_editors:
            return []
        text = self.section_editors[section_key].get_text()
        claim = get_preceding_text(text, span['start'])
        return [(n, semantic_claim_key(n, claim), claim) for n in numbers]

    def _source_by_number(self, num):
        for s in self.session.sources:
            if s.get('number') == num:
                return s
        return None

    def _active_model_id(self) -> str:
        usage = self.api.get_last_usage() if hasattr(
            self.api, 'get_last_usage') else None
        if usage and usage.get('model'):
            return usage['model']
        if self.config.active_api == 'claude':
            return self.config.claude_model or ''
        return self.config.active_ollama_model or ''

    def _build_semantic_job(self, text, citation_start, num, cited_with,
                            template, claim_override=None):
        """Format the semantic prompt for one claim/source pair.

        Returns (job dict, None) or (None, reason it was skipped)."""
        from citation_manager import (
            marked_paragraph, source_text_for_mode, cap_source_text,
            joint_citation_note)
        from citation_manager import clean_claim_text
        claim = clean_claim_text(
            claim_override if claim_override is not None
            else get_preceding_text(text, citation_start))
        if not claim:
            return None, 'no_claim'
        src = self._source_by_number(num)
        if src is None:
            return None, 'no_source'
        source_text, evidence = source_text_for_mode(
            src, self.citation_val_box.currentIndex())
        if not source_text.strip():
            return None, 'no_source_text'
        source_text, truncated = cap_source_text(source_text)
        prompt = template.format(
            citation_number=num,
            claim_text=claim,
            paragraph_context=marked_paragraph(text, citation_start),
            joint_citation_note=joint_citation_note(num, cited_with),
            source_context=source_text)
        return {
            'number': num, 'claim': claim, 'prompt': prompt,
            'evidence_mode': evidence, 'evidence_truncated': truncated,
        }, None

    def _record_ai_semantic(self, key, job, flag, tag, explanation,
                            method, set_status: bool, model=None):
        """Store an AI semantic verdict on the claim's record."""
        from citation_manager import sync_semantic_validations
        recs = self.session.semantic_validations
        if key not in recs:
            recs = sync_semantic_validations(self.session)
        rec = recs.get(key)
        if rec is None:
            return None
        rec.update({
            'ai_verdict': flag, 'error_tag': tag,
            'explanation': explanation, 'ai_method': method,
            'ai_error': None,
            'evidence_mode': job['evidence_mode'],
            'evidence_truncated': job['evidence_truncated'],
            'model': model or self._active_model_id(),
            'checked_at': _now_iso(),
        })
        rec['review_type'] = 'ai_semantic'
        if set_status:
            rec['status'] = SEMANTIC_APPROVED if flag else SEMANTIC_DISAPPROVED
            rec['decided_by'] = f'ai_{method}'
            rec['decided_at'] = _now_iso()
        return rec

    def _set_semantic_status(self, key, status, decided_by='manual'):
        from citation_manager import sync_semantic_validations
        recs = self.session.semantic_validations
        if key not in recs:
            recs = sync_semantic_validations(self.session)
        rec = recs.get(key)
        if rec is None:
            return False
        rec['status'] = status
        rec['decided_by'] = decided_by
        rec['decided_at'] = _now_iso()
        if decided_by == 'manual':
            rec['review_type'] = 'manual'
            rec['manual_verdict'] = {
                SEMANTIC_APPROVED: 'semantics approved',
                SEMANTIC_DISAPPROVED: 'semantic concern'}.get(status, 'approved')
        return True

    def approve_semantics(self, section_key, span, numbers):
        """Right-click → Approve Semantics: mark these claims blue."""
        from citation_manager import sync_semantic_validations
        sync_semantic_validations(self.session)
        for num, key, claim in self._claim_keys(section_key, span, numbers):
            if not claim.strip():
                QMessageBox.information(
                    self, "No Claim Text",
                    f"Citation [{num}] has no claim text before it in this "
                    f"paragraph, so there is nothing to approve.")
                continue
            self._set_semantic_status(key, SEMANTIC_APPROVED, 'manual')
        self._refresh_highlights()
        self.section_changed.emit()

    def semantic_note_for(self, section_key, span, num):
        """The stored semantic record for one clicked citation, if it has
        an AI verdict or a status."""
        keys = self._claim_keys(section_key, span, [num])
        if not keys:
            return None
        rec = (self.session.semantic_validations or {}).get(keys[0][1])
        if rec and (rec.get('ai_verdict') is not None or rec.get('status')
                    or rec.get('ai_error')):
            return rec
        return None

    def show_semantic_note(self, section_key, span, num):
        rec = self.semantic_note_for(section_key, span, num)
        if rec:
            _SemanticResultDialog.show_record(self, rec, actionable=False)

    def _get_citation_preceding_text(self, section_key, span):
        """
        Extract the preceding sentence for a citation and let the user
        adjust the amount of text to match against.
        Returns the user-approved text, or None if cancelled.

        `span` carries an absolute offset into the section text, so this
        no longer has to guess which block the citation lives in — the
        old block scan silently returned the wrong offset whenever the
        citation wasn't in the first block, or when the same citation
        string appeared more than once.
        """
        from citation_manager import get_preceding_sentence
        full_text = self.section_editors[section_key].get_text()
        abs_start = span['start']

        sentence = get_preceding_sentence(full_text, abs_start)
        if not sentence:
            sentence = full_text[max(0, abs_start - 200):abs_start].strip()

        dlg = QInputDialog(self)
        dlg.setWindowTitle("Citation Text to Match")
        dlg.setLabelText(
            "The text below will be matched against sources.\n"
            "You can edit it to include more or less context:")
        dlg.setTextValue(sentence)
        dlg.setOption(
            QInputDialog.InputDialogOption.UsePlainTextEditForTextInput)
        dlg.resize(600, 250)
        if dlg.exec():
            return dlg.textValue().strip()
        return None

    def auto_detect_citation(self, section_key, span, numbers):
        from citation_manager import auto_detect_match
        preceding = self._get_citation_preceding_text(section_key, span)
        if preceding is None:
            return

        # Pre-compute results for all citation numbers
        pending = []
        for num in numbers:
            source_text = ""
            for s in self.session.sources:
                src = s if isinstance(s, dict) else s
                if src.get('number') == num:
                    if self.citation_val_box.currentIndex() == 0:
                        source_text = (src.get('summary')
                                       or src.get('full_text')
                                       or src.get('abstract') or "")
                    if self.citation_val_box.currentIndex() == 1:
                        source_text = (src.get('full_text') or "")
                    break
            is_match, excerpt, score = auto_detect_match(
                preceding, source_text)
            pending.append((num, is_match, excerpt, score))

        self._auto_detect_pending = pending
        self._auto_detect_preceding = preceding
        self._auto_detect_ctx = (section_key, span)
        self._show_next_auto_detect_dialog()

    def _show_next_auto_detect_dialog(self):
        """Show a non-modal dialog for the next queued auto-detect result."""
        if not self._auto_detect_pending:
            return

        num, is_match, excerpt, score = self._auto_detect_pending.pop(0)
        preceding = self._auto_detect_preceding

        dlg = QDialog(self)
        dlg.setWindowTitle(f"Auto-Detect: Citation [{num}]")
        dlg.setModal(False)
        layout = QVBoxLayout(dlg)

        msg_label = QLabel(
            f"Text: \"{preceding[:200]}...\"\n\n"
            f"Best match (score: {score:.2f}):\n"
            f"\"{excerpt[:300]}...\"\n\n"
            f"Match found: {'Yes' if is_match else 'No'}\n\n"
            f"Approve this citation?")
        msg_label.setWordWrap(True)
        layout.addWidget(msg_label)

        btn_layout = QHBoxLayout()
        yes_btn = QPushButton("✓ Approve")
        no_btn = QPushButton("✗ Disapprove")
        take_btn = QPushButton("🔍 Take Me There")
        cancel_btn = QPushButton("Cancel")
        btn_layout.addWidget(yes_btn)
        btn_layout.addWidget(no_btn)
        btn_layout.addWidget(take_btn)
        btn_layout.addWidget(cancel_btn)
        layout.addLayout(btn_layout)

        ctx = getattr(self, '_auto_detect_ctx', None)

        def record(decision):
            # Regex was run on this claim: store its result and reset the
            # claim's AI decisions so the regex outcome is what shows.
            if not ctx:
                return
            from citation_manager import record_regex_review
            sk, sp = ctx
            for _n, key, claim in self._claim_keys(sk, sp, [num]):
                if claim.strip():
                    rec = record_regex_review(
                        self.session, key, is_match, score, 0.3, excerpt,
                        evidence=self.citation_val_box.currentText())
                    if rec is not None:
                        rec['decided_by'] = 'manual'
                        rec['decided_at'] = _now_iso()
                        rec['manual_verdict'] = decision

        def on_approve():
            record("approved")
            self.validate_citation([num], "approved")
            dlg.close()
            self._show_next_auto_detect_dialog()

        def on_disapprove():
            record("disapproved")
            self.validate_citation([num], "disapproved")
            dlg.close()
            self._show_next_auto_detect_dialog()

        def on_cancel():
            self._auto_detect_pending.clear()
            dlg.close()

        def on_take_me_there():
            self._navigate_to_citation(num, excerpt)

        yes_btn.clicked.connect(on_approve)
        no_btn.clicked.connect(on_disapprove)
        cancel_btn.clicked.connect(on_cancel)
        take_btn.clicked.connect(on_take_me_there)

        # Prevent garbage collection while dialog is open
        self._active_citation_dialog = dlg
        dlg.resize(500, 300)
        dlg.show()
        dlg.raise_()

    def _navigate_to_citation(self, citation_number, excerpt):
        """Navigate to the matched excerpt in the Sources tab."""
        # Map citation_val_box index to the sources detail_tabs index
        # 0 = summaries → detail_tabs index 2 (Summary tab)
        # 1 = full texts → detail_tabs index 1 (Full Text tab)
        val_mode = self.citation_val_box.currentIndex()
        detail_tab_index = 2 if val_mode == 0 else 1
        self.request_navigate_to_source.emit(
            citation_number, excerpt, detail_tab_index)

    def ai_detect_citation(self, section_key, span, numbers):
        if self.semantic_mode():
            self._ai_detect_semantics(section_key, span, numbers)
            return
        preceding = self._get_citation_preceding_text(section_key, span)
        if preceding is None:
            return

        for num in numbers:
            source_text = ""
            for s in self.session.sources:
                src = s if isinstance(s, dict) else s
                if src.get('number') == num:
                    if self.citation_val_box.currentIndex() == 0:
                        source_text = (src.get('summary')
                                       or src.get('full_text')
                                       or src.get('abstract') or "")
                    if self.citation_val_box.currentIndex() == 1:
                        source_text = (src.get('full_text') or "")
                    break
            prompt_template = self.config.get_prompt('ai_validate_citation')
            variables = {
                'citation_number': num,
                'preceding_text': preceding[:500],
                'source_context': source_text[:2000],
            }
            formatted = prompt_template.format(**variables)
            try:
                result = self.api.query(formatted,
                    **self.config.get_params_for_prompt('ai_validate_citation'))
                from citation_manager import (record_ai_source_review,
                                              parse_source_verdict)
                verdict, expl = parse_source_verdict(result)
                for _n, key, claim in self._claim_keys(section_key, span, [num]):
                    if claim.strip():
                        record_ai_source_review(
                            self.session, key, verdict, expl or result,
                            method='single', model=self._active_model_id(),
                            evidence=self.citation_val_box.currentText())
                reply = QMessageBox.question(
                    self, f"AI-Detect: Citation [{num}]",
                    f"AI Analysis:\n{result}\n\nApprove this citation?",
                    QMessageBox.StandardButton.Yes |
                    QMessageBox.StandardButton.No |
                    QMessageBox.StandardButton.Cancel)
                if reply == QMessageBox.StandardButton.Yes:
                    self.validate_citation([num], "approved")
                elif reply == QMessageBox.StandardButton.No:
                    self.validate_citation([num], "disapproved")
            except Exception as e:
                QMessageBox.critical(self, "Error", str(e))

    def _ai_detect_semantics(self, section_key, span, numbers):
        """Right-click AI-Detect with the dropdown on 'Semantics'.

        The AI's verdict is stored on the claim's record (so it appears
        in the export) but the colour changes only when the user picks a
        button in the result window."""
        from citation_manager import (
            sync_semantic_validations, parse_semantic_verdict)
        preceding = self._get_citation_preceding_text(section_key, span)
        if preceding is None:
            return
        text = self.section_editors[section_key].get_text()
        template = self.config.get_prompt('ai_validate_semantics')
        params = self.config.get_params_for_prompt('ai_validate_semantics')
        sync_semantic_validations(self.session)
        keys = {n: k for n, k, _c in self._claim_keys(
            section_key, span, numbers)}

        progress = (BatchProgress(self, "AI semantic check", len(numbers),
                                  api=self.api)
                    if len(numbers) > 1 else None)
        results = []
        for i, num in enumerate(numbers):
            if progress:
                if progress.was_cancelled():
                    break
                progress.step(i, f"Source [{num}]")
            cited_with = [n for n in span['numbers'] if n != num]
            try:
                job, skip = self._build_semantic_job(
                    text, span['start'], num, cited_with, template,
                    claim_override=preceding)
            except (KeyError, ValueError, IndexError) as e:
                if progress:
                    progress.finish()
                QMessageBox.warning(
                    self, "Prompt Error",
                    f"The 'ai_validate_semantics' prompt could not be "
                    f"formatted ({e}). Check it in Prompt Settings.")
                return
            if job is None:
                QMessageBox.information(
                    self, f"AI-Detect: Citation [{num}]",
                    {'no_claim': "There is no claim text to check.",
                     'no_source': f"Source [{num}] was not found.",
                     'no_source_text':
                         f"Source [{num}] has no text for the selected "
                         f"'Validate Citations Using …' mode."
                     }.get(skip, skip))
                continue
            try:
                raw = self.api.query(job['prompt'], **params)
                flag, tag, explanation = parse_semantic_verdict(raw)
            except Exception as e:
                if progress:
                    progress.note_error()
                rec = (self.session.semantic_validations or {}).get(
                    keys.get(num))
                if rec is not None:
                    rec['ai_error'] = str(e)[:500]
                    rec['checked_at'] = _now_iso()
                QMessageBox.critical(
                    self, f"AI-Detect: Citation [{num}]", str(e))
                continue
            rec = self._record_ai_semantic(
                keys.get(num), job, flag, tag, explanation,
                method='single', set_status=False)
            results.append({
                'key': keys.get(num), 'number': num, 'job': job,
                'claim': job['claim'], 'ai_verdict': flag,
                'error_tag': tag, 'explanation': explanation,
                'evidence_mode': job['evidence_mode'],
                'evidence_truncated': job['evidence_truncated'],
                'model': (rec or {}).get('model'),
                'checked_at': (rec or {}).get('checked_at'),
                'cited_with': cited_with,
                'section_key': section_key, 'span': span,
            })
        if progress:
            progress.finish()
        self.section_changed.emit()

        self._semantic_pending = results
        self._show_next_semantic_dialog()

    def _show_next_semantic_dialog(self):
        if not getattr(self, '_semantic_pending', None):
            return
        item = self._semantic_pending.pop(0)
        self._active_semantic_dialog = _SemanticResultDialog.show_record(
            self, item, actionable=True,
            on_choice=self._on_semantic_choice)

    def _on_semantic_choice(self, item, choice):
        """Apply a button from the semantic result window."""
        from citation_manager import sync_semantic_validations
        if choice == 'cancel_all':
            self._semantic_pending = []
            return
        if choice == 'close':
            self._show_next_semantic_dialog()
            return
        if choice == 'take_me_there':
            self._take_me_to_claim(item)
            return
        # The window is non-modal: make sure the claim still exists.
        recs = sync_semantic_validations(self.session)
        if item['key'] not in recs:
            QMessageBox.warning(
                self, "Text Changed",
                f"The claim for citation [{item['number']}] has been "
                f"edited or removed since it was checked, so no change "
                f"was applied.")
            self._show_next_semantic_dialog()
            return
        num = item['number']
        if choice == 'approve_semantics':
            self._set_semantic_status(item['key'], SEMANTIC_APPROVED,
                                      'manual')
        elif choice == 'approve_citation':
            self.session.citation_validations[str(num)] = {
                'status': 'approved', 'validation_method': 'ai_detect'}
            self._set_semantic_status(item['key'], None, 'manual')
        elif choice == 'disapprove':
            self._set_semantic_status(item['key'], SEMANTIC_DISAPPROVED,
                                      'manual')
        self._refresh_highlights()
        self.section_changed.emit()
        self._show_next_semantic_dialog()

    def _take_me_to_claim(self, item):
        """Open the cited source at the passage that best matches the
        claim (the same text matching the regex validator uses)."""
        from citation_manager import auto_detect_match, source_text_for_mode
        src = self._source_by_number(item['number'])
        if not src:
            return
        text, _ = source_text_for_mode(src, self.citation_val_box.currentIndex())
        _, excerpt, _ = auto_detect_match(item['claim'], text)
        self._navigate_to_citation(item['number'], excerpt)

    def swap_citation(self, section_key, span, part):
        """
        Find the best-matching source for ONE number within a citation and
        offer to swap just that number.

        In a multi-citation only `part` is considered a candidate for
        replacement; the other numbers in the bracket are untouched, and
        they are excluded from the search so the swap can't produce a
        duplicate like [2,2].
        """
        from citation_manager import (
            auto_detect_match, find_best_source_match)

        num = part['number']
        preceding = self._get_citation_preceding_text(section_key, span)
        if preceding is None:
            return

        # Score the CURRENT citation
        current_text = ""
        for s in self.session.sources:
            src = s if isinstance(s, dict) else s
            if src.get('rating') is False:
                continue
            if src.get('number') == num:
                if self.citation_val_box.currentIndex() == 0:
                    current_text = (src.get('summary')
                                    or src.get('full_text')
                                    or src.get('abstract') or "")
                if self.citation_val_box.currentIndex() == 1:
                    current_text = (src.get('full_text') or "")
                break

        _, current_excerpt, current_score = auto_detect_match(
            preceding, current_text)

        # Exclude every number already in this bracket, not just the
        # clicked one, so we never suggest a source that's already there.
        best = find_best_source_match(
            preceding, self.session.sources,
            self.citation_val_box.currentIndex(),
            exclude_numbers=list(span['numbers']))

        if best is None:
            QMessageBox.information(
                self, "No Alternative",
                f"No alternative sources found for citation [{num}].")
            return

        best_num, best_excerpt, best_score = best
        self._swap_state = {
            'section_key': section_key,
            'span': span,
            'part': part,
            'preceding': preceding,
            'num': num,
            'current_excerpt': current_excerpt,
            'current_score': current_score,
            'best_num': best_num,
            'best_excerpt': best_excerpt,
            'best_score': best_score,
        }
        self._show_swap_dialog()

    def _show_swap_dialog(self):
        """Show a non-modal dialog comparing the current source with the
        best alternative for a single clicked citation number."""
        state = self._swap_state
        preceding = state['preceding']
        section_key = state['section_key']
        span = state['span']
        part = state['part']
        num = state['num']
        current_excerpt = state['current_excerpt']
        current_score = state['current_score']
        best_num = state['best_num']
        best_excerpt = state['best_excerpt']
        best_score = state['best_score']

        in_multi = len(span['numbers']) > 1
        context_note = (f"\n(Only [{num}] within {span['match']} will "
                        f"change.)" if in_multi else "")

        # Build comparison message
        msg = (
            f"Matching text:\n\"{preceding[:200]}\"\n\n"
            f"── Current: [{num}] (score: {current_score:.3f}) ──\n"
            f"\"{current_excerpt[:250]}\"\n\n"
            f"── Best alternative: [{best_num}] "
            f"(score: {best_score:.3f}) ──\n"
            f"\"{best_excerpt[:250]}\"\n\n")

        if best_score > current_score:
            msg += (
                f"⬆ Source [{best_num}] is a better match "
                f"(+{best_score - current_score:.3f}).\n"
                f"Swap [{num}] → [{best_num}]?{context_note}")
        else:
            msg += (
                f"Current source [{num}] is already the best or "
                f"equal match. Swap anyway to [{best_num}]?{context_note}")

        dlg = QDialog(self)
        title_suffix = f" in {span['match']}" if in_multi else ""
        dlg.setWindowTitle(f"Swap Citation [{num}]{title_suffix}?")
        dlg.setModal(False)
        layout = QVBoxLayout(dlg)

        msg_label = QLabel(msg)
        msg_label.setWordWrap(True)
        layout.addWidget(msg_label)

        btn_layout = QHBoxLayout()
        yes_btn = QPushButton("✓ Swap")
        no_btn = QPushButton("✗ Keep")
        view_current_btn = QPushButton(f"View Current [{num}]")
        view_best_btn = QPushButton(f"View Alternative [{best_num}]")
        btn_layout.addWidget(yes_btn)
        btn_layout.addWidget(no_btn)
        btn_layout.addWidget(view_current_btn)
        btn_layout.addWidget(view_best_btn)
        layout.addLayout(btn_layout)

        def on_swap():
            from citation_manager import replace_citation_number
            editor = self.section_editors[section_key]
            text = editor.get_text()

            # The dialog is non-modal, so the text may have been edited
            # while it was open. Verify the recorded offsets still point
            # at the citation we scored before touching anything.
            if text[span['start']:span['end']] != span['match']:
                dlg.close()
                QMessageBox.warning(
                    self, "Text Changed",
                    f"The text around citation {span['match']} has changed "
                    f"since this comparison was generated, so the swap was "
                    f"not applied. Please right-click the citation again.")
                return

            new_text, new_bracket = replace_citation_number(
                text, span, part, best_num)

            # Preserve the viewport so the editor doesn't jump to the top
            scrollbar = editor.editor.verticalScrollBar()
            scroll_pos = scrollbar.value()
            editor.set_text(new_text)
            scrollbar.setValue(scroll_pos)

            self._on_section_changed(section_key, new_text)
            dlg.close()

            if in_multi:
                detail = (f"{span['match']} → {new_bracket}"
                          if new_bracket != span['match'] else new_bracket)
                QMessageBox.information(
                    self, "Swapped",
                    f"Citation [{num}] swapped to [{best_num}].\n\n{detail}")
            else:
                QMessageBox.information(
                    self, "Swapped",
                    f"Citation [{num}] swapped to [{best_num}].")

        def on_keep():
            dlg.close()

        def on_view_current():
            self._navigate_to_citation(num, current_excerpt)

        def on_view_best():
            self._navigate_to_citation(best_num, best_excerpt)

        yes_btn.clicked.connect(on_swap)
        no_btn.clicked.connect(on_keep)
        view_current_btn.clicked.connect(on_view_current)
        view_best_btn.clicked.connect(on_view_best)

        # Prevent garbage collection while dialog is open
        self._active_swap_dialog = dlg
        dlg.resize(550, 350)
        dlg.show()
        dlg.raise_()

    # ── Results topic generation ─────────────────────────────────────

    def _generate_results_topics(self):
        if not self.session.paper_topic:
            QMessageBox.warning(self, "No Topic",
                                "Please set a paper topic first.")
            return

        source_dict = {}
        for i, s in enumerate(self.session.sources):
            src = s if isinstance(s, dict) else s
            if src.get('rating') is False:
                continue
            summary = src.get('summary')
            if summary:
                source_dict[src.get('number', i)] = summary
            if len(source_dict) > 100: # Limit to stop AI from losing context
                break

        thesis_clause = ""
        if self.session.thesis:
            thesis_clause = (
                f"The thesis of this review is: {self.session.thesis}. "
                "Generate subsection headers that explicitly address "
                "this thesis. ")

        variables = {
            'topic': self.session.paper_topic,
            'thesis_clause': thesis_clause,
            'source_string': str(source_dict),
        }
        prompt_template = self.config.get_prompt('generate_results_topics')
        dlg = PromptApprovalDialog(
            'generate_results_topics', prompt_template,
            variables, self.config, self)
        if dlg.exec():
            formatted = dlg.get_formatted_prompt()
            try:
                result = self.api.query(formatted,
                    **self.config.get_params_for_prompt('generate_results_topics'))
                topics = [t.strip() for t in result.split(';') if t.strip()]
                reply = QMessageBox.question(
                    self, "Results Topics",
                    f"Generated {len(topics)} topics:\n" +
                    "\n".join(f"  {i+1}. {t}"
                              for i, t in enumerate(topics)) +
                    "\n\nApply these as results subsections?",
                    QMessageBox.StandardButton.Yes |
                    QMessageBox.StandardButton.No)
                if reply == QMessageBox.StandardButton.Yes:
                    self.session.results = []
                    for i, topic in enumerate(topics):
                        self.session.results.append({
                            'section_number': i,
                            'section': topic, 'text': None})
                    self._rebuild_results_editors()
                    self.section_changed.emit()
            except Exception as e:
                QMessageBox.critical(self, "Error", str(e))

    def _add_results_subsection(self):
        title, ok = QInputDialog.getText(
            self, "New Results Subsection", "Subsection title:")
        if ok and title:
            idx = len(self.session.results)
            self.session.results.append({
                'section_number': idx, 'section': title, 'text': None})
            self._rebuild_results_editors()
            self.section_changed.emit()

    def _remove_results_subsection(self):
        if not self.session.results:
            QMessageBox.information(
                self, "No Subsections",
                "There are no results subsections to remove.")
            return

        # Build a list of subsection titles for the user to pick from
        items = [f"{i+1}. {rs.get('section', 'Untitled')}"
                 for i, rs in enumerate(self.session.results)]
        choice, ok = QInputDialog.getItem(
            self, "Remove Results Subsection",
            "Select a subsection to remove:", items, 0, False)
        if ok and choice:
            idx = items.index(choice)
            title = self.session.results[idx].get('section', 'Untitled')
            reply = QMessageBox.question(
                self, "Confirm Removal",
                f"Remove results subsection \"{title}\"?\n\n"
                f"Any text in this subsection will be lost.",
                QMessageBox.StandardButton.Yes |
                QMessageBox.StandardButton.No)
            if reply == QMessageBox.StandardButton.Yes:
                old_key = f"results_{idx}"
                del self.session.results[idx]
                # Clean up section_rate on every source:
                # section_rate index 0 = intro, index idx+1 = this subsection
                rate_idx = idx + 1
                for s in self.session.sources:
                    src = s if isinstance(s, dict) else s
                    sr = src.get('section_rate')
                    if sr and rate_idx < len(sr):
                        del sr[rate_idx]
                # Clean up section_contexts:
                # 1) Remove the config entry for this subsection
                self.session.section_contexts.pop(old_key, None)
                # 2) Remove from 'review_sections' lists in other configs
                for cfg in self.session.section_contexts.values():
                    ref_list = cfg.get('review_sections', [])
                    if old_key in ref_list:
                        ref_list.remove(old_key)
                # 3) Renumber results_N keys above the deleted index
                n_remaining = len(self.session.results)
                new_contexts = {}
                for key, val in self.session.section_contexts.items():
                    if key.startswith('results_'):
                        old_idx = int(key.split('_')[1])
                        if old_idx > idx:
                            new_contexts[f'results_{old_idx - 1}'] = val
                        else:
                            new_contexts[key] = val
                    else:
                        new_contexts[key] = val
                self.session.section_contexts = new_contexts
                # Renumber remaining subsections
                for i, rs in enumerate(self.session.results):
                    rs['section_number'] = i
                self._rebuild_results_editors()
                self.section_changed.emit()

    def _write_all(self):
        reply = QMessageBox.question(
            self, "Write All Sections",
            "This will auto-write all sections using AI with current "
            "context. Results are auto-applied without individual "
            "approval dialogs. Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        if reply == QMessageBox.StandardButton.Yes:
            self._write_all_queue = [
                k for k in
                (['intro'] +
                 [f'results_{i}'
                  for i in range(len(self.session.results))] +
                 ['discussion', 'conclusion', 'abstract'])
                if k in self.section_editors
            ]
            self._write_all_active = True
            self._write_all_index = 0
            self._write_all_length_notes = []
            # api=None: the calls run on worker threads, so their usage is
            # added from each worker's own record in the done/error slots.
            self._write_all_progress = BatchProgress(
                self, "Writing all sections", len(self._write_all_queue))
            self._write_next_queued_section()

    def _write_next_queued_section(self):
        """Pop the next section from the write-all queue and write it."""
        progress = getattr(self, '_write_all_progress', None)
        if progress is not None and progress.was_cancelled():
            self._write_all_queue = []
        if not self._write_all_queue:
            self._write_all_active = False
            summary = ""
            if progress is not None:
                progress.finish()
                summary = "\n\n" + progress.summary()
                self._write_all_progress = None
            notes = getattr(self, '_write_all_length_notes', [])
            if notes:
                summary += ("\n\nLength control:\n• " + "\n• ".join(notes))
            QMessageBox.information(
                self, "Done", "All sections have been written." + summary
                if not (progress and progress._cancelled) else
                "Write All was cancelled; sections already written were "
                "kept." + summary)
            return

        section_key = self._write_all_queue.pop(0)
        if section_key not in self.section_editors:
            self._write_next_queued_section()
            return
        if progress is not None:
            progress.step(self._write_all_index,
                          self.section_editors[section_key].display_name)
            self._write_all_index += 1

        # Build prompt (same logic as ai_write_section but no dialog)
        context = self._build_context_string(section_key)

        prompt_key_map = {
            'abstract': 'write_abstract',
            'intro': 'write_intro',
            'methods': 'write_methods',
            'discussion': 'write_discussion',
            'conclusion': 'write_conclusion',
        }

        if section_key.startswith('results_'):
            prompt_key = 'write_results_section'
            idx = int(section_key.split('_')[1])
            section_title = self.session.results[idx].get(
                'section', 'Untitled')
            thesis_clause = ""
            if self.session.thesis:
                thesis_clause = (
                    f"The thesis of this review is: "
                    f"{self.session.thesis}. ")
            variables = {
                'topic': self.session.paper_topic,
                'section_title': section_title,
                'thesis_clause': thesis_clause,
                'review_string': self.session.build_review_string(),
                'context': context,
            }
        elif section_key == 'methods':
            prompt_key = 'write_methods'
            sections_list = ', '.join(
                rs.get('section', 'Untitled')
                for rs in self.session.results)
            variables = {
                'topic': self.session.paper_topic,
                'methods_notes': '',
                'screening_approach':
                    'relevance assessment and inclusion criteria',
                'section_list': sections_list or 'TBD',
            }
        else:
            prompt_key = prompt_key_map.get(section_key, 'write_intro')
            variables = {
                'topic': self.session.paper_topic,
                'review_string': self.session.build_review_string(),
                'context': context,
            }

        from length_control import prepare as prepare_length
        params = self.config.get_params_for_prompt(prompt_key)
        prompt_template, variables = prepare_length(
            self.config, prompt_key, self.config.get_prompt(prompt_key),
            variables, params)
        try:
            formatted_prompt = prompt_template.format(**variables)
        except (KeyError, ValueError) as e:
            QMessageBox.warning(
                self, "Prompt Error",
                f"Error formatting prompt for {section_key}: {e}")
            self._write_next_queued_section()
            return

        try:
            from api_manager import LLMWorker
            worker = LLMWorker(self.api, formatted_prompt, params,
                               length_key=prompt_key)
            # Bind the section_key into the callbacks via default arg
            worker.finished.connect(
                lambda result, k=section_key:
                    self._on_write_all_section_done(k, result))
            worker.error.connect(
                lambda err, k=section_key:
                    self._on_write_all_section_error(k, err))
            self.section_editors[section_key].write_btn.setEnabled(False)
            self.section_editors[section_key].write_btn.setText(
                "⏳ Writing...")
            worker.start()
            # Keep a reference so the worker isn't garbage-collected
            self._active_worker = worker
        except Exception as e:
            QMessageBox.critical(self, "Error", str(e))
            self._write_next_queued_section()

    def _on_write_all_section_done(self, section_key: str, result: str):
        """Auto-apply result for a write-all section, then continue."""
        self._add_write_all_usage()
        lr = getattr(getattr(self, '_active_worker', None), 'length_result', None)
        if lr is not None and lr.first_clipped:
            name = (self.section_editors[section_key].display_name
                    if section_key in self.section_editors else section_key)
            self._write_all_length_notes.append(f"{name}: {lr.note()}")
        if section_key in self.section_editors:
            self.section_editors[section_key].write_btn.setEnabled(True)
            self.section_editors[section_key].write_btn.setText(
                "✦ AI Write")
            self.section_editors[section_key].set_text(result)
            self._on_section_changed(section_key, result)
        # Continue to next section in queue
        self._write_next_queued_section()

    def _on_write_all_section_error(self, section_key: str, error: str):
        """Handle error during write-all, continue to next section."""
        self._add_write_all_usage()
        progress = getattr(self, '_write_all_progress', None)
        if progress is not None:
            progress.note_error()
        if section_key in self.section_editors:
            self.section_editors[section_key].write_btn.setEnabled(True)
            self.section_editors[section_key].write_btn.setText(
                "✦ AI Write")
        QMessageBox.warning(
            self, f"Error writing {section_key}",
            f"Skipping {section_key}: {error}")
        self._write_next_queued_section()

    def _add_write_all_usage(self):
        progress = getattr(self, '_write_all_progress', None)
        worker = getattr(self, '_active_worker', None)
        if progress is not None and worker is not None:
            progress.add_usage(getattr(worker, 'usage', None))

    def _validate_all_citations(self):
        from PyQt6.QtWidgets import QDialog, QDialogButtonBox

        # Ask user which validation method to use
        msg = QMessageBox(self)
        msg.setWindowTitle("Validate All Citations")
        msg.setText(
            "Choose a validation method for all citations:")
        sem = self.semantic_mode()
        evidence = ("full texts" if self.citation_val_box.currentIndex() == 1
                    else "summaries")
        ai_desc = (
            "<b>AI Validation — Source Semantics</b> (from the dropdown): "
            "checks whether each claim faithfully represents its cited "
            f"source, using {evidence}. One call per claim/source pair. "
            "Passing claims turn blue."
            if sem else
            "<b>AI Validation — Source</b> (from the dropdown): uses the "
            "LLM to check each citation against its source "
            f"({evidence}). Approved citations turn green.")
        msg.setInformativeText(
            f"{ai_desc}<br><br>"
            "<b>Automated (regex)</b> — uses text similarity matching "
            "to score each citation (faster, requires a threshold).")
        ai_btn = msg.addButton(
            "AI Validation (Semantics)" if sem else "AI Validation",
            QMessageBox.ButtonRole.AcceptRole)
        regex_btn = msg.addButton(
            "Automated (regex)", QMessageBox.ButtonRole.ActionRole)
        cancel_btn = msg.addButton(QMessageBox.StandardButton.Cancel)
        msg.exec()

        clicked = msg.clickedButton()
        if clicked == cancel_btn:
            return
        elif clicked == ai_btn:
            if sem:
                self._validate_all_citations_semantic()
            else:
                self._validate_all_citations_ai()
        elif clicked == regex_btn:
            self._validate_all_citations_regex()

    def _validate_all_citations_ai(self):
        """Validate all citations using AI (original behavior).

        Prompt, parameters and the way verdicts are stored are unchanged
        from v1.0.5; only a progress window and a failure count were
        added."""
        reply = QMessageBox.question(
            self, "AI Validation",
            "This will use AI to validate all citations. "
            "This may take a while. Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        if reply != QMessageBox.StandardButton.Yes:
            return

        from citation_manager import find_citation_spans, get_preceding_text
        failed = [0]
        jobs = []
        prompt = self.config.get_prompt('ai_validate_citation_batch')
        from citation_manager import sync_semantic_validations
        sync_semantic_validations(self.session)
        evidence_label = self.citation_val_box.currentText()
        for key, editor in self.section_editors.items():
            text = editor.get_text()
            if not text:
                continue
            spans = find_citation_spans(text)
            for span in spans:
                preceding = get_preceding_text(text, span['start'])
                for num in span['numbers']:
                    source_text = ""
                    for s in self.session.sources:
                        src = s if isinstance(s, dict) else s
                        if src.get('number') == num:
                            if self.citation_val_box.currentIndex() == 0:
                                source_text = (src.get('summary')
                                               or src.get('full_text')
                                               or src.get('abstract') or "")
                            elif self.citation_val_box.currentIndex() == 1:
                                source_text = (src.get('full_text') or "")
                            break
                    formatted = prompt.format(
                        citation_number=num,
                        preceding_text=preceding[:500],
                        source_context=source_text[:2000])

                    def work(formatted=formatted):
                        raw = self.api.query(
                            formatted,
                            **self.config.get_params_for_prompt('ai_validate_citation_batch')).strip()
                        usage = self.api.get_last_usage() or {}
                        return raw, usage.get('model')

                    def apply(res, num=num, preceding=preceding):
                        result, model = res
                        status = ('approved'
                                  if result.lower().startswith('true')
                                  else 'disapproved')
                        self.session.citation_validations[str(num)] = {
                            'status': status,
                            'validation_method': 'batch_ai'}
                        # Per-claim record of the AI source review.
                        from citation_manager import (
                            record_ai_source_review, semantic_claim_key)
                        if preceding.strip():
                            record_ai_source_review(
                                self.session,
                                semantic_claim_key(num, preceding),
                                status == 'approved', result,
                                method='batch', model=model or '',
                                evidence=evidence_label,
                                sync_if_missing=False)

                    def on_error(e, raw):
                        # Unchanged: a failed call leaves the status as
                        # it was. It is now counted and reported.
                        failed[0] += 1

                    jobs.append(Job(f"[{num}] in {editor.display_name}",
                                    work, apply, on_error))

        # Results are applied in document order (also in parallel mode),
        # so a source cited several times ends with the verdict for its
        # last citation, exactly as before.
        progress = run_jobs(self, "AI citation validation", jobs,
                            self.api, self.config)
        failed = failed[0]
        for ed in self.section_editors.values():
            ed.update_validation_data(self.session.citation_validations,
                                      self._semantic_map())
        self.section_changed.emit()
        note = (f"\n\n{failed} call(s) failed; those citations were left "
                f"unchanged." if failed else "")
        QMessageBox.information(
            self, "Done",
            f"AI citation validation complete.{note}\n\n{progress.summary()}")

    def _validate_all_citations_semantic(self):
        """Validate All → AI Validation with the dropdown on 'Semantics'.

        One call per distinct claim/source pair, in reading order. The
        verdicts set the colour directly (blue/red), as the attribution
        batch does for green/red. Claims whose semantic status was set
        by hand are never re-checked."""
        from citation_manager import (
            sync_semantic_validations, enumerate_citation_instances,
            parse_semantic_verdict)

        records = sync_semantic_validations(self.session)
        if not records:
            QMessageBox.information(
                self, "No Citations", "No citations were found in the text.")
            return

        first = {}
        for inst in enumerate_citation_instances(self.session):
            first.setdefault(inst['key'], inst)

        template = self.config.get_prompt('ai_validate_semantics')
        params = self.config.get_params_for_prompt('ai_validate_semantics')

        jobs = []
        skipped = {'manual': 0, 'no_claim': 0, 'no_source': 0,
                   'no_source_text': 0}
        for key, rec in records.items():
            if rec.get('decided_by') == 'manual' and rec.get('status'):
                skipped['manual'] += 1
                continue
            inst = first[key]
            try:
                job, skip = self._build_semantic_job(
                    inst['text'], inst['citation_start'], inst['number'],
                    inst['cited_with'], template)
            except (KeyError, ValueError, IndexError) as e:
                QMessageBox.warning(
                    self, "Prompt Error",
                    f"The 'ai_validate_semantics' prompt could not be "
                    f"formatted ({e}). Check it in Prompt Settings.")
                return
            if job is None:
                skipped[skip] += 1
                continue
            job['key'] = key
            job['section'] = rec['section']
            job['reviewed'] = rec.get('ai_verdict') is not None
            jobs.append(job)

        if not jobs:
            QMessageBox.information(
                self, "Nothing to Check",
                "No claims could be checked.\n\n"
                + self._semantic_skip_text(skipped))
            return

        unreviewed = [j for j in jobs if not j['reviewed']]

        def est(js):
            return sum(len(j['prompt']) for j in js) // 4

        dlg = QMessageBox(self)
        dlg.setWindowTitle("Semantic Validation")
        dlg.setText(f"{len(records)} claim/source pair(s) found in the text.")
        dlg.setInformativeText(
            f"Checkable now: {len(jobs)} "
            f"({len(unreviewed)} without an AI verdict yet).\n\n"
            f"Estimated input, unreviewed only: ~{est(unreviewed):,} tokens "
            f"in {len(unreviewed)} call(s).\n"
            f"Estimated input, re-check all: ~{est(jobs):,} tokens "
            f"in {len(jobs)} call(s).\n"
            f"(Estimate = prompt characters ÷ 4; output adds roughly "
            f"50–150 tokens per call.)\n\n"
            + self._semantic_skip_text(skipped))
        unrev_btn = dlg.addButton(
            f"Check Unreviewed ({len(unreviewed)})",
            QMessageBox.ButtonRole.AcceptRole)
        all_btn = dlg.addButton(
            f"Re-check All ({len(jobs)})", QMessageBox.ButtonRole.ActionRole)
        dlg.addButton(QMessageBox.StandardButton.Cancel)
        if not unreviewed:
            unrev_btn.setEnabled(False)
        dlg.exec()
        if dlg.clickedButton() == unrev_btn:
            run = unreviewed
        elif dlg.clickedButton() == all_btn:
            run = jobs
        else:
            return

        counts = {'supported': 0, 'not_supported': 0, 'errors': 0}
        tags = {}
        applied = [0]
        jobs = []
        for job in run:
            def work(job=job):
                raw = self.api.query(job['prompt'], **params)
                usage = self.api.get_last_usage() or {}
                return raw, usage.get('model')

            def apply(res, job=job):
                raw, model = res
                flag, tag, explanation = parse_semantic_verdict(raw)
                self._record_ai_semantic(job['key'], job, flag, tag,
                                         explanation, method='batch',
                                         set_status=True, model=model)
                if flag:
                    counts['supported'] += 1
                else:
                    counts['not_supported'] += 1
                    tags[tag] = tags.get(tag, 0) + 1
                # Repaint as we go so the colours fill in during the run.
                applied[0] += 1
                if applied[0] % 5 == 0:
                    self._refresh_highlights()

            def on_error(e, raw, job=job):
                counts['errors'] += 1
                rec = self.session.semantic_validations.get(job['key'])
                if rec is not None:
                    rec['ai_error'] = str(e)[:500]
                    rec['checked_at'] = _now_iso()

            jobs.append(Job(f"[{job['number']}] in {job['section']}",
                            work, apply, on_error))

        progress = run_jobs(self, "Semantic citation validation", jobs,
                            self.api, self.config)
        self._refresh_highlights()
        self.section_changed.emit()

        tag_lines = "".join(f"\n    {t}: {n}" for t, n in
                            sorted(tags.items(), key=lambda kv: -kv[1]))
        err = (f"\nErrors: {counts['errors']} (left unchanged; see the "
               f"export's 'Last error' column)" if counts['errors'] else "")
        QMessageBox.information(
            self, "Semantic Validation Complete",
            f"Supported (blue): {counts['supported']}\n"
            f"Not supported / questionable (red): {counts['not_supported']}"
            f"{tag_lines}{err}\n\n{progress.summary()}\n\n"
            "This check has not been evaluated; review flagged and "
            "approved claims yourself. Export the details with File → "
            "Export Spreadsheet → Citation Review.")

    @staticmethod
    def _semantic_skip_text(skipped: dict) -> str:
        labels = {
            'manual': "already decided by hand (never re-checked)",
            'no_claim': "no claim text before the citation",
            'no_source': "cited source number not found",
            'no_source_text': "source has no text for the selected mode",
        }
        lines = [f"Skipped — {labels[k]}: {v}"
                 for k, v in skipped.items() if v]
        return "\n".join(lines) if lines else "Nothing skipped."

    def _validate_all_citations_regex(self):
        """Validate all citations using automated text similarity matching."""
        from PyQt6.QtWidgets import QDoubleSpinBox, QDialog, QFormLayout

        # Ask for threshold
        dlg = QDialog(self)
        dlg.setWindowTitle("Set Similarity Threshold")
        layout = QVBoxLayout(dlg)
        layout.addWidget(QLabel(
            "Set the minimum similarity score (0.0–1.0) for a citation "
            "to be approved.\n\n"
            "Lower values are more lenient, higher values are stricter.\n"
            "Recommended: 0.25–0.40"))
        form = QFormLayout()
        threshold_spin = QDoubleSpinBox()
        threshold_spin.setRange(0.0, 1.0)
        threshold_spin.setSingleStep(0.05)
        threshold_spin.setValue(0.30)
        threshold_spin.setDecimals(2)
        form.addRow("Threshold:", threshold_spin)
        layout.addLayout(form)
        btn_layout = QHBoxLayout()
        ok_btn = QPushButton("Run Validation")
        ok_btn.clicked.connect(dlg.accept)
        btn_layout.addWidget(ok_btn)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(dlg.reject)
        btn_layout.addWidget(cancel_btn)
        layout.addLayout(btn_layout)
        if not dlg.exec():
            return

        threshold = threshold_spin.value()

        from citation_manager import (
            find_citation_spans, get_preceding_text, auto_detect_match)

        validated_count = 0
        approved_count = 0
        disapproved_count = 0
        from citation_manager import (sync_semantic_validations,
                                      record_regex_review, semantic_claim_key)
        sync_semantic_validations(self.session)
        evidence_label = self.citation_val_box.currentText()

        for key, editor in self.section_editors.items():
            text = editor.get_text()
            if not text:
                continue
            spans = find_citation_spans(text)
            for span in spans:
                preceding = get_preceding_text(text, span['start'])
                if not preceding:
                    continue
                for num in span['numbers']:
                    source_text = ""
                    for s in self.session.sources:
                        src = s if isinstance(s, dict) else s
                        if src.get('number') == num:
                            if self.citation_val_box.currentIndex() == 0:
                                source_text = (src.get('summary')
                                               or src.get('full_text')
                                               or src.get('abstract') or "")
                            elif self.citation_val_box.currentIndex() == 1:
                                source_text = (src.get('full_text') or "")
                            break
                    if not source_text:
                        continue
                    

                    is_match, excerpt, score = auto_detect_match(
                        preceding, source_text, threshold=threshold)

                    status = 'approved' if score >= threshold \
                        else 'disapproved'
                    self.session.citation_validations[str(num)] = {
                        'status': status,
                        'validation_method': 'auto_detect',
                        'match_text': f"score={score:.3f}"}
                    # Per-claim record; resets this claim's AI decisions.
                    record_regex_review(
                        self.session, semantic_claim_key(num, preceding),
                        status == 'approved', score, threshold, excerpt,
                        evidence=evidence_label, sync_if_missing=False)
                    validated_count += 1
                    if status == 'approved':
                        approved_count += 1
                    else:
                        disapproved_count += 1


        for ed in self.section_editors.values():
            ed.update_validation_data(self.session.citation_validations,
                                      self._semantic_map())
        self.section_changed.emit()
        QMessageBox.information(
            self, "Done",
            f"Automated citation validation complete.\n\n"
            f"Validated: {validated_count}\n"
            f"Approved (≥{threshold:.2f}): {approved_count}\n"
            f"Disapproved (<{threshold:.2f}): {disapproved_count}")
