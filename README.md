# AI Systematic Review Foundry

A desktop application for coordinating, drafting, and verifying systematic
reviews with a human-in-the-loop AI workflow. Retrieve sources from PubMed,
screen them for inclusion, extract evidence by topic, draft every section of
the review, and validate every citation, all from one interface, with an
approval step in front of anything the AI generates.

> **You are the captain of this ship.** Every AI-generated prompt is shown to
> you before it's sent, and every AI-generated response is shown to you before
> it's applied. The Foundry gives you tools to move fast and to check your
> work. It does not replace your judgment. Verifying that the final review is
> accurate is your responsibility.

> **Experimental software.** The Foundry is a research prototype. Its AI
> features, including the citation checks, are aids for a human reviewer and
> should not be relied on as validated methods.

---

## Table of Contents

- [Installation](#installation)
- [Initial Setup](#initial-setup)
- [Core Concepts](#core-concepts)
- [Workflow](#workflow)
  1. [Set Your Review Topic](#1-set-your-review-topic)
  2. [Gather Sources](#2-gather-sources)
  3. [Screen Sources for Inclusion](#3-screen-sources-for-inclusion)
  4. [Summarize and Assess Sources](#4-summarize-and-assess-sources)
  5. [Extract Topics and Statistics (Optional)](#5-extract-topics-and-statistics-optional)
  6. [Build Your Results Subsections](#6-build-your-results-subsections)
  7. [Write the Review](#7-write-the-review)
  8. [Validate Citations](#8-validate-citations)
  9. [Export](#9-export)
- [Managing Sources Directly](#managing-sources-directly)
- [Customizing Prompts and Model Parameters](#customizing-prompts-and-model-parameters)
- [Batch Runs and Parallel Mode](#batch-runs-and-parallel-mode)
- [Sessions, Auto-Save, and Recovery](#sessions-auto-save-and-recovery)
- [Window Layout](#window-layout)
- [Keyboard Shortcuts](#keyboard-shortcuts)
- [Tips for Better Results](#tips-for-better-results)

---

## Installation

### Windows (recommended)

Download the latest installer from the
[Releases page](https://github.com/mclaughlinliam3/AI-Systematic-Review-Foundry/releases/latest)
and run it.

### From source (Windows, macOS, Linux)

1. Install [Python](https://www.python.org/downloads/) 3.10 or later.
2. Download or clone this repository.
3. Install dependencies:
   ```bash
   pip install -r requirements.txt
   pip install openpyxl
   ```
   `openpyxl` is needed for spreadsheet import and export.
4. Run the app:
   ```bash
   python main_app.py
   ```

---

## Initial Setup

Before you can retrieve sources or use AI features, open **Prompt Settings →
Open Prompt Manager…** and go to the **API Settings** tab.

### 1. NCBI API key (required for source retrieval)

Used to pull sources from PubMed/PMC. It's free.

- Get a key: https://www.ncbi.nlm.nih.gov/datasets/docs/v2/api/api-keys/
- Paste it into the **API Key** field under **NCBI PubMed**.

### 2. An LLM backend (required for any AI feature)

You need at least one of the following:

**Claude (remote, recommended for quality)**
- Create an account and generate a key at https://platform.claude.com/settings/keys
- Paste it into the **API Key** field under **Claude API**.
- Pick a model from the **Model** dropdown. It starts with a built-in list;
  click **Check for New Models** to ask the API what else is available, and
  tick **Show older / dated versions** to see older models.
- **Always use the newest available model** is on by default. Choosing a
  model yourself turns it off, so your choice stays fixed.
- Click **Test Active API Connection** to confirm it works.
- Note: Claude is a paid API. Running queries costs money based on token
  usage, and you may hit rate limits under heavy use.

**Ollama (local, free, slower)**
- Install [Ollama](https://ollama.com/) and pull a model.
- Set the **URL** under **Ollama (Local)** (defaults to
  `http://localhost:11434`), click **Refresh Models**, and select your
  installed model. You can also type a model name into **Add Model**.
- Local models are typically slower and less capable than Claude unless you
  have a powerful GPU.

Switch which backend is active at any time from the **Active API** selector
at the top of the API Settings tab.

### 3. Institutional credentials (optional, experimental)

Fields for institutional login credentials (marked Beta) sit under
**NCBI PubMed**. Support for using these to unlock full text behind paywalls
is still being investigated and is not yet wired into source retrieval.
Sources that aren't open-access may still come back without full text (see
[Managing Sources Directly](#managing-sources-directly) for how to fill
those in by hand).

---

## Core Concepts

A few ideas show up throughout the app and are worth understanding up front:

- **The ✦ icon marks an AI action.** Any button with a ✦ will send a prompt
  to your configured LLM.
- **Prompt approval.** Before an AI prompt is sent, you're shown exactly what
  will be sent and can edit it in place.
- **Output approval.** After the AI responds, you're shown the result and can
  approve it (applying it to your session) or reject it.
- **Context configuration (📋 Context button).** Nearly every AI-writing
  action has a **Context** button next to it. This opens a window where you
  choose exactly what information (which sources, sections, topics, or
  statistics) gets included in that specific prompt. Since AI accuracy drops
  when it's given too much text at once, deliberately limiting context is the
  main tool the Foundry gives you for keeping the AI focused and accurate.
  Many context windows also offer **Auto-Select Top N**, which uses a prior
  relevance rating to pick the best sources for you.
- **Iterative mode.** Available on topic/statistic extraction. When checked,
  the AI reviews sources one at a time, building up its answer incrementally
  instead of seeing everything at once. This is slower and uses more tokens,
  but is generally more accurate about sourcing. Leave it unchecked for small
  numbers of sources to save time.
- **Progress window.** Every batch AI action (screening, summarizing, rating,
  writing all sections, validating citations) shows a progress window with
  the current item, how many are done, and the tokens spent so far. **Cancel**
  stops after the current item and keeps the results already finished.
- **Length control.** Section drafts and source summaries are given a word
  target that fits within the response's token limit, so they don't get cut
  off mid-sentence. If a response is cut off anyway, the Foundry recovers it
  automatically (see [Length control](#length-control)).

---

## Workflow

### 1. Set Your Review Topic

In the **Main Review** tab, enter your paper topic in the **Paper Topic**
field. Use the **Thesis** button to write or AI-generate a working thesis
statement to anchor the rest of the review.

### 2. Gather Sources

Switch to the **Sources** tab.

1. Under search terms, either write your own boolean PubMed search strings or
   click **✦ Generate Search Terms** to have the AI propose some. Set how many
   results you want returned per term.
2. Click **🔍 Retrieve Sources** to pull matching records from PubMed/PMC,
   including abstract, full text (when available), and metadata.
3. Some sources won't return an abstract or full text (e.g. the article isn't
   open-access). Click **Fill out All Sources** to retry filling in missing
   metadata via NCBI, or handle individual sources manually. See
   [Managing Sources Directly](#managing-sources-directly).
4. Need something PubMed can't give you? Use **+ Add Manual Source** to enter
   a source by hand, or see [Importing Sources](#managing-sources-directly)
   to bring in sources from a reference manager.

### 3. Screen Sources for Inclusion

Still in the **Sources** tab:

1. Enter your **Inclusion Criteria** and **Exclusion Criteria** at the
   bottom of the tab. This is optional. If you skip it, the AI will use its
   own subjective judgment, which is harder to predict.
2. Choose your **screening mode**: by default screening sends the title and
   abstract to the AI; check **"Use full text instead of abstract"** to send
   the full text instead (slower, more thorough).
3. Click **✦ Screen for Inclusion** to have the AI mark each source as
   included or excluded, with an explanation you can review. You can
   override any verdict manually with the **Include** / **Exclude** buttons,
   or re-run judgment on a single source with **AI Assess ✦**.

### 4. Summarize and Assess Sources

- **✦ Batch Summarize** generates a summary for every included source that
  doesn't have one yet (about 650 words by default). Summaries are what most
  later steps (topic extraction, section writing, citation checks against
  summaries) use instead of full text, to keep prompts short. Summaries that
  run past the token limit are continued automatically, so the end of the
  paper (where limitations usually sit) is not lost.
- **✦ Risk of Bias** runs a Cochrane RoB 2–based assessment across all
  included sources. This tool is tuned for randomized controlled trials by
  default. For other study types or more specificity, edit the
  `risk_of_bias` prompt (see [Customizing Prompts](#customizing-prompts-and-model-parameters)).
  You can also assess or clear a single source's rating from its detail view.

### 5. Extract Topics and Statistics (Optional)

The review can be written directly from source summaries, but for more
precise control over what evidence goes where, use the **Topics** and
**Statistics (Beta)** tabs. They work almost identically:

- **Topics** are for research questions, e.g. *"What evidence is there that
  SSRIs improve Major Depressive Disorder?"*
- **Statistics** are for pulling specific numerical data points, and offer
  both a **Query (Text Response)** mode and a **Query (Python-parseable)**
  mode for machine-readable output.

For either tab:

1. Write your own topics/questions, or click **✦ Auto-Generate Topics Based
   on Accepted Summaries** / **✦ AI-Generate Questions Based on Paper
   Contents** to have the AI propose some based on your paper topic and
   accepted sources.
2. Click **✦ Rate Sources for Topics** (or **for Stats**) to have the AI score
   every source's relevance to every topic. This lets you use **Auto-Select
   Top N** later instead of hand-picking sources each time.
3. Click **✦ AI Write Topic** (or the relevant **Query** button for
   statistics) to have the AI pull information from your configured sources.
   Check **Iterative mode** for higher sourcing accuracy at the cost of
   speed.
4. If a response gets too long, click **✦ Distill** to have the AI condense
   it.
5. Click **🔗 Link to Sections** to have a topic or statistic automatically
   appear in a review section's context whenever you write that section.

### 6. Build Your Results Subsections

Back in **Main Review**, the results section is written piecemeal across
subsections you define. Click **✦ Generate Results Topics** to have the AI
propose subsections, or use **+ Add Subsection** / **- Remove Subsection** to
manage them yourself.

Once subsections exist, return to the **Sources** tab and click **✦ Rate for
Sections** to have the AI score each source's relevance to each subsection.
This feeds the same Auto-Select Top N context tool described above.

### 7. Write the Review

For any section (Abstract, Intro, Methods, each Results subsection,
Discussion, or Conclusion), click **✦ AI Write** to draft it, or **✦ Write
All Sections** at the top to draft everything at once (assuming sources,
criteria, and subsections are already set up).

Default context per section:
- **Intro** and each **Results subsection**: the top 10 rated sources for
  that subsection.
- **Discussion**: the intro and full results.
- **Conclusion** and **Abstract**: the rest of the written paper.

Default word targets: Abstract 250, Intro 400, Methods 350, each Results
subsection 450, Discussion 1,000, Conclusion 250. The target actually sent
is the smaller of this and what the section's token limit allows; you can
change both in the Prompt Manager. If a draft is still cut off, the AI is
asked to rewrite it shorter, and anything still incomplete is trimmed to its
last full sentence and flagged in the approval window.

Click **📋 Context** next to any section to override what it sees. For
example, you can anchor a section around specific Topics instead of raw
sources (if you do this, also edit that section's prompt so it doesn't
reference context you've removed). Any section can also be edited by hand at
any time; select text and right-click **✦ Improve Selected Text** to have the
AI revise just that passage. Use the **View** buttons to isolate a single
section, or jump to a specific results subsection with the subsection
dropdown and **Go**.

The **Citations** section is assembled automatically from the sources you
cite. Its **⇅ Renumber Sequentially** button renumbers sources so the ones
cited become 1…n in order of first appearance, updating the in-text
citations, reference list, and Sources tab together.

### 8. Validate Citations

The AI can cite the wrong source for a real piece of information, or cite
the right source for a claim the source doesn't actually support (an
overstated effect, a reversed direction, a misreported number, the wrong
population). Both are far more common than outright fabrication, so the
Foundry includes several ways to check citations, format `[x]`.

**Use semantic review.** In the author's testing, regex text matching
performed worse than AI semantic review, so semantic review is the
recommended way to validate citations. Regex matching is still available as
a fast, free first pass, but it only measures word overlap with the source;
it can't tell whether a claim represents the source faithfully.

#### Setting up

Two dropdowns at the top of the **Main Review** tab control every check:

| Dropdown | Options |
|---|---|
| What to compare against | **Validate Citations Using Summaries** (cheaper) or **Validate Citations Using Full-Texts** (checks against the paper itself) |
| What the AI checks | **AI Validates Source** (is the text from the cited source?) or **AI Validates Source Semantics** (does the claim faithfully represent the source?) |

**Recommended:** set the second dropdown to **AI Validates Source
Semantics**. The app starts on **AI Validates Source**, so change it before
validating. For a final check, compare against **full texts**: a semantic
check against a summary only shows that the claim agrees with the summary,
not with the paper.

#### What the colors mean

| Color | Meaning |
|---|---|
| Gray | Not yet validated |
| Blue | Semantics approved (by the AI or by you) |
| Green | Source approved (the text comes from the cited source) |
| Red | Disapproved, or a semantic problem was found |

#### In bulk

Click **Validate All Citations** and choose **AI Validation (Semantics)**.
The Foundry finds every claim/source pair in the paper (a sentence citing
three sources is checked three times, once per source, with the rest of the
paragraph as context) and shows an estimate of the tokens it will use. Then
choose:

- **Check Unreviewed**: only claims without an AI verdict yet.
- **Re-check All**: every claim again.

Claims you've approved or disapproved by hand are never overwritten. Each
verdict comes with a short explanation and an error tag such as
`overstatement`, `wrong_direction`, `numeric_mismatch`,
`population_mismatch`, `missing_qualifier`, or `not_in_source`.

**Automated (regex)** is the other option in the same window. It scores every
citation for text similarity against a threshold you set (0.0–1.0; lower is
more lenient, 0.25–0.40 is a reasonable starting point). Running regex on a
citation **replaces any earlier AI verdicts for it**, so its color then comes
from the regex result; run semantic review again afterward if you need it.

#### Per citation

Right-click a `[x]` in any section's text. In a multi-citation like
`[2, 5]`, the actions apply to the number you clicked; an **Entire citation**
submenu acts on all of them.

| Option | What it does |
|---|---|
| View Source | Shows the full source behind the citation |
| ✓ Approve | Marks the source as correctly cited (green) |
| ✓ Approve Semantics | Marks the claim as a faithful representation of the source (blue) |
| ✗ Disapprove | Marks the citation red |
| 🔍 Auto-Detect (regex) | Runs a text-similarity match against the cited source and shows you the best matching passage |
| ✦ AI-Detect (semantics) | Asks the AI whether the claim faithfully represents the source, then shows its verdict and explanation. From there you can **✓ Approve Semantics**, **✓ Approve Citation Only** (right source, meaning not confirmed), **✗ Disapprove**, **Skip**, or **🔍 Take Me There** (opens the source at the best-matching passage). Shows as **✦ AI-Detect** when the second dropdown is on **AI Validates Source** |
| View Semantic Verdict | Reopens the AI's last semantic verdict for that claim |
| 🔄 Find Best Source & Swap | Searches every source for a better match to the cited claim, and shows old vs. proposed new citation side-by-side for you to accept or reject |

A suggested routine: run **Validate All Citations → AI Validation
(Semantics)**, then work through every red citation by reading the source
passage. Fix the text, swap the citation with **Find Best Source & Swap**, or
approve it by hand. Spot-check some blue citations too.

Semantic verdicts are stored per claim, so if you reword a claim, its earlier
semantic verdict no longer applies. Recheck it after editing.

### 9. Export

Use **File → Export** to produce the final review as:

- **Word Document (.docx)**
- **PDF (.pdf)**
- **LaTeX (.tex)**: you'll need a LaTeX compiler to typeset it

Use **File → Export Spreadsheet** to export to `.xlsx`:

- **Sources**, **Topics**, or **Statistics** tables, for use outside the app.
- **Citation Review**: one row per cited claim, in reading order, colored
  to match the paper. Each row shows the claim, the source, the verdict, and
  the details of whichever check reviewed it last (regex threshold and match
  score; AI explanation and model; semantic error tag), with a final column
  saying whether it was last reviewed by regex text matching, AI source
  review, AI semantic review, or by hand. A Settings sheet records the
  prompts used. This is useful as an audit trail for your methods section.

If any citations are unapproved, unevaluated, or flagged with a semantic
concern when you export, you'll be warned so you can double-check them
first.

---

## Managing Sources Directly

- **Fixing missing data:** if a source didn't retrieve an abstract or full
  text, open its detail view, use **Open DOI in Browser** to find the
  original article, and paste in the missing information manually.
- **Adding sources by hand:** use **+ Add Manual Source** in the Sources tab.
- **Removing a source:** select it and click **- Remove Source**.
- **Importing from a reference manager:** click **File → Import Sources…**,
  which supports:
  - **RIS files** (`.ris`), the universal export format from EndNote,
    Zotero, Mendeley, and most databases.
  - **CSV/XLSX with automatic column detection.**
  - **Assisted import**, which opens a column-mapper dialog if
    auto-detection doesn't find a good match, letting you manually pair your
    file's columns to the app's source fields.
- **Importing topics or statistics:** use **File → Import CSV/XLSX** for
  either data type.

---

## Customizing Prompts and Model Parameters

Every AI action in the Foundry is backed by an editable prompt template.
Open **Prompt Settings → Open Prompt Manager…** to:

- View and edit the exact wording of any default prompt (**Prompts** tab).
- **Reset to Default** if you want to undo your changes.
- Adjust model parameters (max tokens, temperature, retries, etc.) for each
  prompt, or the defaults for all prompts (**Master Parameters** tab).

Every prompt now has its own sensible default token limit and temperature,
and the values you set in the Prompt Manager are the ones actually used.

You'll also see and can edit the fully-assembled prompt immediately before
it's sent, every time you trigger an AI action, so prompt customization
here is for your defaults, not a one-time gate.

### Length control

For writing and summary prompts, the **Prompts** tab shows a **Preferred
length** field and the word target that will actually be sent, based on the
prompt's max tokens. The **Master Parameters** tab has the overall settings:

- **Recover from cut-off answers** (on by default).
- How much of the token budget the first attempt aims for (85% by default).
- How short a rewritten section should be (70% of the budget by default).
- How many times a cut-off summary may be continued (2 by default).
- **Reset Words-per-Token Calibration**: the Foundry learns how many tokens
  each model uses per word from your own runs; this button clears that.

---

## Batch Runs and Parallel Mode

By default, batch actions send one request at a time. With the Claude API you
can turn on parallel mode to run several at once, which can make large
batches much faster.

1. Open **Prompt Settings → Open Prompt Manager… → Batch Parallelism**.
2. Tick **Run batch AI functions in parallel** and set **Maximum
   simultaneous requests**.
3. Click **Check My Rate Limits** to see your account's limits and how many
   simultaneous requests a batch would use.

In parallel mode the Foundry starts with two requests at a time and adds more
as calls succeed, backing off automatically if the API reports a rate limit.
Results are still applied in document order, so the outcome is the same as a
one-at-a-time run. If parallel requests stop working (for example, with
Ollama, or after repeated errors), the rest of the batch switches back to one
request at a time on its own and the progress window says so.

---

## Sessions, Auto-Save, and Recovery

- By default, your work is saved to
  `Documents/SystematicReviewFoundry/untitled.json`.
- The app auto-saves to your active session periodically in the background.
- **Ctrl+S** saves immediately; **File → Save As…** changes the name/location
  going forward; **File → Load…** opens a different session and makes it
  active.
- Sessions from earlier versions open without any changes needed.
- Custom prompts, API keys, and model parameters are stored separately in a
  `config.json` file in your OS's application-data folder, so they persist
  across sessions and projects.

---

## Window Layout

- Panels that share space (for example the criteria and search-term boxes,
  or the source list and details on the Sources tab) can be resized by
  dragging the divider between them.
- **⇅ Stack Panels** on the Sources tab switches the source list and details
  between side-by-side and stacked.
- **View → Pop Out** opens any tab in its own window; **View → Reattach All
  Tabs** puts them back.

---

## Keyboard Shortcuts

| Shortcut | Action |
|---|---|
| `Ctrl+N` | New project |
| `Ctrl+S` | Save |
| `Ctrl+Shift+S` | Save As… |
| `Ctrl+O` | Load a session |
| `Ctrl+F` | Find (in whichever text field is focused) |
| `Ctrl+Q` | Quit |

---

## Tips for Better Results

- **Keep context small and specific.** The AI's chances of misattributing a
  source or hallucinating rise sharply with how much text it sees at once.
  Use the 📋 Context tools rather than defaulting to "everything."
- **Rate before you write.** Running the relevant "Rate Sources" step before
  writing a section makes Auto-Select Top N genuinely useful, instead of
  hand-picking sources every time.
- **Use Iterative mode for anything source-heavy.** It costs more time and
  tokens, but meaningfully improves sourcing accuracy for topics and
  statistics.
- **Validate semantically, against full texts.** Set the validation dropdowns
  to **AI Validates Source Semantics** and **Full-Texts** before the final
  check. Regex matching only measures word overlap.
- **Don't skip the red citations.** Read the source passage for every red
  citation. **Find Best Source & Swap** catches the common failure of a real,
  correct fact attributed to the wrong source.
- **Treat AI output as a draft.** Every response is shown to you before it's
  applied, and every section remains manually editable afterward. Use that.
