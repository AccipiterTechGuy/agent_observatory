"""Closed Sessions, PART 3 — the FRONT-END contract of the discovery / hygiene layer.

Source + CSS assertions, the convention parts 1-2 use (test_closed_row_frontend.py): they pin the
seams a browser run cannot pin cheaply. The clicking itself is proven by the real-browser sweep
recorded in the run log; what lives here is the structure that sweep would not notice going wrong:

  * the filter chips read the ONE palette and the ONE agent-kind list — never a second copy;
  * shell / python / non-agent rows never reach the list at all, and P3's "shells" chip + its
    hidden-count note are gone with them (PART 4 superseded P3's "hidden by default" here — the
    three tests that pinned the old contract now pin the new one);
  * 🧹 bulk cleanup is structurally confined to the CURRENT filter result — it has no path to a
    row the filter is not showing, and it runs the SAME per-session delete part 2's ✕ runs;
  * 💬's store routing fires only for an engine-driven pane, and ≡ All is never routed.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HTML = (ROOT / "templates" / "closed.html").read_text(encoding="utf-8")
JS = (ROOT / "static" / "app.js").read_text(encoding="utf-8")
CSS = (ROOT / "static" / "app.css").read_text(encoding="utf-8")

# startClosed is the last page entry point; the module-level theme bootstrap follows it (the
# browser HologramChat's startTalk, the old end anchor, retired 2026-10-30).
CLOSED_JS = JS[JS.index("function startClosed"):JS.index("\n  applyStoredTheme();")]
LIVE_JS = JS[JS.index("function startLive"):JS.index("function startClosed")]

AGENTS = ("claude", "codex", "opencode", "qwen", "antigravity", "hermes", "grok", "kimi")


def _rules_for(pattern: str) -> list:
    out = []
    for m in re.finditer(r"([^{}]+)\{([^{}]*)\}", CSS):
        if re.search(pattern, m.group(1)):
            out.append(m.group(2))
    return out


def _block(start: str, end: str) -> str:
    return CLOSED_JS[CLOSED_JS.index(start):CLOSED_JS.index(end)]


# ============================================================ 1. the FILTER layer
def test_the_filter_bar_sits_above_the_list_with_chips_search_and_bulk():
    left = HTML.index('class="live-left"')
    filt = HTML.index('class="cs-filter"')
    lst = HTML.index('id="closed-list"')
    assert left < filt < lst           # the filter is ABOVE the list it filters
    for el_id in ("cs-chips", "cs-search", "cs-bulk", "cs-filter-note", "cs-bulk-panel",
                  "cs-bulk-days", "cs-bulk-arm", "cs-bulk-status"):
        assert 'id="%s"' % el_id in HTML, el_id


def test_the_chips_are_built_from_the_one_agent_kind_list_never_a_second_copy():
    build = _block("function buildChips", "function renderFilterNote")
    assert "AGENT_KINDS.forEach((k) => make(k));" in build
    # the ONE list is still declared exactly once in the whole file (part 2's claim)
    assert JS.count('["claude", "codex", "opencode", "qwen", "antigravity", "hermes", "grok", "wavefront", "kimi"]') == 1
    # …and no chip list is spelled out by hand anywhere in the closed page
    assert '"claude", "codex"' not in CLOSED_JS


def test_every_chip_reads_the_shared_palette():
    for agent in AGENTS + ("wavefront",):
        rules = _rules_for(r"\.cs-fchip\[data-agent=\"%s\"\]" % agent)
        assert rules, agent
        assert "--agent-chip: var(--agent-%s)" % agent in rules[0], agent
        assert not re.search(r"#[0-9a-fA-F]{3,8}\b", rules[0]), agent   # never a re-declared hex
    base = _rules_for(r"(?m)^\s*\.cs-fchip\s*$")
    assert any("var(--agent-chip, var(--text-3))" in b for b in base)
    # PART 4: every chip is now an agent chip, so each one carries its palette hook — there is no
    # neutral, hook-less chip left to build.
    build = _block("function buildChips", "function renderFilterNote")
    assert "b.dataset.agent = kind;" in build


def test_part4_no_shell_row_ever_reaches_the_list():
    """PART 4 replaces P3's "hidden by default, one click to show": a shell / python / non-agent
    row is dropped where the list is BUILT, so no consumer downstream (the note, the chips, the
    cursor, 🧹 bulk cleanup, the deep-link) can reach one."""
    assert "let filterKinds = new Set();" in CLOSED_JS
    shellrow = _block("function isShellRow", "function rowBucket")
    assert 'AGENT_KINDS.indexOf(String((rec && rec.kind) || "").toLowerCase()) < 0' in shellrow
    refresh = _block("async function refresh", "loadFinishedPhotos();")
    assert ".filter((rec) => rec && rec.sid && rec.open === false && !isShellRow(rec))" in refresh
    passes = _block("function passesChips", "function passesSearch")
    assert "if (!chipsActive()) return true;" in passes
    # a stale/hand-edited stored pref can never smuggle in an unknown bucket — including P3's
    # own saved "__shells__", which is now simply not a known bucket
    load = _block("(function loadFilterPref", "function saveFilterPref")
    assert "if (AGENT_KINDS.indexOf(k) >= 0) filterKinds.add(k);" in load


def test_part4_the_shells_chip_and_its_hidden_count_are_gone():
    """The P3 chip, its hidden-shells note and its one-click "show" are obsolete — with the rows
    themselves gone they could only ever have shown an empty list."""
    for dead in ("__shells__", "hiddenShellCount", "cs-show-shells", "make(SHELLS"):
        assert dead not in CLOSED_JS, dead
    assert "cs-show-shells" not in CSS
    note = _block("function renderFilterNote", "    // Re-derive the visible list")
    assert "hidden" not in note


def test_chips_and_search_compose_through_one_filter_definition():
    filt = _block("function filteredRows", "const chipsEl")
    assert "allRows.filter((rec) => passesChips(rec) && passesSearch(rec))" in filt
    # the search reads what the row DISPLAYS (name / topic / label / cwd tail / sid)
    text = _block("function rowText", "function chipsActive")
    for bit in ("name", "topic", "rec.label", "cwdTail(rec.cwd)", "rec.sid"):
        assert bit in text, bit
    assert ".toLowerCase()" in text


def test_search_covers_the_COMPLETE_admitted_set_with_no_cap():
    """AUDITOR FINDING 2. Topics arrive per RENDERED page, so a search typed before scrolling
    matched the newest rows by topic and everything else only by registry label/cwd. There WAS a
    300-row cap here; a search "over topic/custom names" that quietly omits older rows is the very
    failure the cap's own note was apologising for. No cap now — the complete chip-admitted set."""
    assert "SEARCH_LABEL_MAX" not in JS                       # the cap is GONE, not raised
    ensure = _block("function ensureSearchLabels", "    // The CURRENT filter result")
    assert "ensureTopics(allRows.filter(passesChips).map((rec) => rec.sid));" in ensure
    assert ".slice(" not in ensure                            # …and nothing truncates the set
    assert "ensureSearchLabels();" in _block("function applyFilter", "    if (searchEl) {")
    # a landed batch can change the RESULT, so it re-derives the filter, not just the rows
    landed = _block("function rowMetaLanded", "    // Batches are queued and drained")
    assert "if (searchText) applyFilter(false); else renderList();" in landed


def test_the_uncapped_sweep_is_batched_serially_and_says_it_is_not_done():
    """Uncapped must not mean 92 concurrent requests at the server. One batch in flight, sids
    enqueued newest-first so the visible rows still land first, and an honest "still reading N
    more…" so an incomplete result never looks complete."""
    drain = _block("function drainTopics", "    //: how many rows are still waiting")
    assert "if (topicDraining || !topicQueue.length) return;" in drain
    assert "const batch = topicQueue.splice(0, TOPIC_BATCH);" in drain
    assert "const next = () => { topicDraining = false; drainTopics(); };" in drain
    assert ".then(next, next);" in drain                      # the queue advances on BOTH outcomes
    enqueue = _block("function ensureTopics", "function drainTopics")
    assert "need.forEach((s) => { topicPending.add(s); topicQueue.push(s); });" in enqueue
    note = _block("function renderFilterNote", "    // Re-derive the visible list")
    assert "topicsOutstanding()" in note and '"still reading "' in note


def test_the_unfiltered_archive_stays_the_source_of_truth():
    # the poll compares + stores the UNFILTERED set; the filter derives `rows` from it
    assert "let allRows = [];" in CLOSED_JS and "let rows = [];" in CLOSED_JS
    assert "allRows = recs;" in CLOSED_JS
    # a deep-link resolves against the archive, not the current filter, and widens it to show the row
    assert "return (h && allRows.some((rec) => rec.sid === h)) ? h : null;" in CLOSED_JS
    assert "function admitSid" in CLOSED_JS
    assert "admitSid(sid);" in _block("function selectHashTarget", "    async function refresh() {")


def test_an_empty_filter_result_says_it_is_the_filter():
    render = _block("function renderList", "    if (listEl) {")
    assert '"no closed sessions match this filter"' in render


# ============================================================ 2. store BADGES
def test_badges_are_lazy_over_the_same_page_of_rows_as_the_topics_feed():
    assert '"/api/closed/session_counts?sids=" + encodeURIComponent(batch.join(","))' in CLOSED_JS
    render = _block("function renderList", "    if (listEl) {")
    assert "ensureTopics(page.map((rec) => rec.sid));" in render     # part 2's feed, unchanged
    assert "ensureCounts(page.map((rec) => rec.sid));" in render     # …and the badges beside it
    assert "const TOPIC_BATCH = 50;" in CLOSED_JS


def test_a_zero_badge_is_dimmed_but_a_pending_one_is_absent():
    build = _block("function buildBadges", "    // ---- PART 3: 📹 jump")
    assert "if (!c) return box;" in build                # nothing rendered until the batch lands
    assert 'el("span", "cs-badge" + (n ? "" : " zero")' in build
    for glyph in ("💬", "🔧", "📝"):
        assert glyph in build, glyph
    assert ".closed-row .cs-badge.zero { opacity: .35; }" in CSS


def test_a_failed_count_batch_is_never_cached_as_zero():
    ensure = _block("function ensureCounts", "function refetchCounts")
    tail = ensure[ensure.index(".catch("):]
    assert "countInfo.set" not in tail                   # only countPending is cleared on failure
    assert "countPending.delete(s)" in tail


# ============================================================ 3. KEYBOARD nav
def test_keyboard_nav_is_client_side_only_and_enter_is_the_commit():
    nav = _block("    let cursor = -1;", "    // Esc clears the search from the SEARCH BOX too")
    assert 'if (ev.key === "ArrowDown")' in nav and 'if (ev.key === "ArrowUp")' in nav.replace(
        'if (ev.key === "ArrowDown")', "")
    assert 'ev.key === "Enter"' in nav and "select(rec.sid);" in nav
    assert 'ev.key === "Escape"' in nav and "clearSearch()" in nav
    assert "fetch(" not in nav                           # ↑/↓ never fetch — moving is free
    assert 'id="closed-list" tabindex="0"' in HTML
    assert ".closed-row.cursor {" in CSS


def test_the_cursor_pages_the_list_forward_like_scrolling_does():
    nav = _block("function moveCursor", "    if (listEl) {\n      listEl.addEventListener(\"keydown\"")
    assert "shown = Math.min(rows.length, (Math.floor(cursor / PAGE) + 1) * PAGE);" in nav


# ============================================================ 4. 📹 jump-to-recording
def test_the_jump_uses_the_recordings_url_that_tab_already_links_to():
    jump = _block("function makeRecordingJumpBtn", "    // `[finished photo]")
    assert '"/recordings/" + encodeURIComponent(rec.sid)' in jump
    assert "ev.stopPropagation();" in jump               # jumping never selects the row
    # the Pane Recordings tab's own script is untouched: it still renders its rows the same way
    assert 'href="/recordings/\' + encodeURIComponent(sid) + \'"' in HTML


# ============================================================ 5. EXPORT / copy / Compact
def test_copy_takes_the_rendered_view_and_download_takes_the_raw_store_file():
    strip = _block("    const copyBtn = document.getElementById(\"cs-copy\");",
                   "    async function refreshLabReady")
    assert "body.textContent" in strip                                   # ⎘ = the rendered view
    assert "navigator.clipboard.writeText(text)" in strip
    assert '"/api/closed/session_store_file/" + encodeURIComponent(csCache.sid)' in strip
    # ⬇ never builds a blob out of what the view holds — it navigates to the read-only streamer
    assert "Blob(" not in CLOSED_JS and "createObjectURL" not in CLOSED_JS


def test_download_is_offered_only_for_a_kind_that_has_a_store_file():
    sync = _block("function syncViewActions", "    if (copyBtn) {\n      copyBtn.addEventListener")
    assert 'const CS_STORE_FILE_KINDS = ["chat", "tool", "code"];' in CLOSED_JS
    assert "CS_STORE_FILE_KINDS.indexOf(tx) >= 0" in sync
    assert "csCache.meta.kinds && csCache.meta.kinds[tx]" in sync
    assert '"≡ All is a screen replay — it has no store file"' in sync


def test_compact_is_gated_exactly_like_the_live_page_with_its_tooltip_verbatim():
    tooltip = '"start a Local LLM on the LAB page to enable compaction"'
    assert tooltip in LIVE_JS and tooltip in CLOSED_JS       # ONE wording, both pages
    assert "/api/lab/ping" in CLOSED_JS and "labReady = !!(d && d.ready);" in CLOSED_JS
    sync = _block("function syncViewActions", "    if (copyBtn) {\n      copyBtn.addEventListener")
    assert "compactBtn.disabled = !(chatId && labReady);" in sync


def test_compact_uses_the_one_compaction_endpoint_and_never_injects():
    block = _block("    if (compactBtn) {", "    async function refreshLabReady")
    assert '"/api/chat_history/" + encodeURIComponent(chatId) + "/inject"' in block
    assert 'JSON.stringify({ mode: "compact" })' in block
    # no request this page sends carries a pane_id — injecting stays the LIVE page's job
    assert not re.search(r"JSON\.stringify\([^)]*pane_id", CLOSED_JS)
    assert '"full"' not in block and '"compacted" })' not in block


def test_the_compacted_sub_view_exists_only_when_a_sidecar_does():
    assert 'data-tx="compacted" hidden' in HTML
    seg = _block("function segEnabled", "    // Grey + tooltip")
    assert 'if (tx === "compacted") return !!(meta && meta !== "pending" && meta.has_compacted);' in seg
    sync = _block("function syncSegStates", "function renderView")
    assert "b.hidden = pending || !segEnabled(tx);" in sync
    view = _block("function loadCompactedView", "    // ---- PART 3, step 7")
    assert '"/api/chat_history/" + encodeURIComponent(chatId) + "/compacted"' in view
    assert "method" not in view                              # a GET — the view never writes


# ============================================================ 6. 🧹 BULK cleanup
def test_bulk_is_structurally_confined_to_the_current_filter_result():
    scope = _block("function bulkScopeRows", "function setBulkStatus")
    # rule 1: the target set STARTS as the filter's own result — no second row source exists here
    assert "return filteredRows().filter((rec) => rowStamp(rec) <= cutoff);" in scope
    assert "allRows" not in scope                            # no path to a row the filter hides
    # rule 2: an editable age scope, default 7 days
    assert 'parseInt((bulkDaysEl && bulkDaysEl.value) || "7", 10)' in CLOSED_JS
    assert 'id="cs-bulk-days"' in HTML and 'value="7"' in HTML
    # rule 3: only sessions that actually have something to delete are counted — and "something"
    # means a FILE (has_store), never just a pane-registry link that outlives the delete
    assert 'return !!(info && (info.chat_ids || []).length && info.has_store);' in scope
    # …and the shells default is not hardcoded anywhere in the sweep
    assert "SHELLS" not in scope


def test_the_armed_count_is_exact_and_waits_for_every_scoped_row_to_be_read():
    arm = _block("function renderBulkArm", "    async function runBulk")
    assert "const unknown = bulkUnknownRows();" in arm
    assert "wait.disabled = true;" in arm                    # cannot arm on an under-count
    assert 'ensureTopics(unknown.map((rec) => rec.sid));' in arm
    assert '"delete " + n + " session"' in arm               # the EXACT count, on the button
    assert "go.disabled = !n || bulkRunning;" in arm
    unknown = _block("function bulkUnknownRows", "    function setBulkStatus")
    assert "bulkScopeRows().filter((rec) => !topicInfo.has(rec.sid))" in unknown


def test_the_bulk_arm_dies_with_the_scope_it_was_taken_on():
    """AUDITOR FINDING 1. The arm used to survive a chip/search change: the confirmation silently
    retargeted and the SECOND click deleted a set the operator never confirmed, with no fresh first
    click. The arm is now bound to a fingerprint of the exact targets it was shown for."""
    print_fn = _block("function bulkFingerprint", "    // Rules 1+2:")
    # the fingerprint is derived from bulkTargets() itself, so it cannot drift from the work
    assert "(targets || bulkTargets()).map((rec) => rec.sid).join" in print_fn
    assert "bulkDays() +" in print_fn                       # the age scope is part of it
    arm = _block("function renderBulkArm", "    async function runBulk")
    assert "if (bulkArmed && bulkFingerprint(targets) !== bulkArmPrint) {" in arm
    assert '"the filter changed — arm again"' in arm
    assert "bulkArmPrint = bulkFingerprint(targets);" in arm      # taken AT arm time
    # every scope input routes through a re-render, so the disarm actually fires
    sync = _block("function syncBulkControls", "    if (bulkBtn) {")
    assert "if (bulkOpen) renderBulkArm();" in sync
    assert "syncBulkControls();" in _block("function applyFilter", "    if (searchEl) {")
    assert 'bulkDaysEl.addEventListener("input", () => { disarmBulk();' in CLOSED_JS
    # …and the run itself refuses a scope that moved between the two clicks (the render-time
    # disarm can be raced by a batch landing mid-arm)
    run = _block("async function runBulk", "function syncBulkControls")
    assert "if (confirmedPrint && bulkFingerprint(targets) !== confirmedPrint) {" in run
    assert "nothing deleted, arm again" in run
    assert "runBulk(confirmed);" in arm


def test_bulk_is_two_step_and_re_reads_its_targets_at_run_time():
    arm = _block("function renderBulkArm", "    async function runBulk")
    assert "if (!bulkArmed) {" in arm and "bulkTimer = setTimeout(disarmBulk, DEL_ARM_MS);" in arm
    assert '"click again — delete "' in arm
    run = _block("async function runBulk", "function syncBulkControls")
    assert "const targets = bulkTargets();" in run           # re-read AFTER the arm, not reused


def test_bulk_runs_the_same_per_session_delete_as_part_twos_x():
    run = _block("async function runBulk", "function syncBulkControls")
    assert "await deleteSessionChats(rec.sid, (info && info.chat_ids) || []);" in run
    # ONE delete call site on the whole page — a bulk sweep cannot bypass the endpoint's guards
    assert CLOSED_JS.count('method: "DELETE"') == 1
    assert CLOSED_JS.count("async function deleteSessionChats") == 1
    # and the ✕ button runs exactly the same function
    assert "const failed = await deleteSessionChats(rec.sid, ids);" in CLOSED_JS


def test_bulk_reports_partial_failure_honestly_and_never_touches_a_recording():
    run = _block("async function runBulk", "function syncBulkControls")
    assert "failures.push" in run
    assert '"deleted " + done + " of " + targets.length + " — "' in run
    assert "/api/recordings" not in run and "/recordings/" not in run
    # the ONLY write this page performs on a session is the chat_history DELETE
    assert CLOSED_JS.count('method: "POST"') == 1           # ✦ Compact — the one other write


def test_bulk_only_exists_with_a_filter_active():
    sync = _block("function syncBulkControls", "    if (bulkBtn) {")
    assert "bulkBtn.hidden = !filterActive();" in sync


# ============================================================ 7. 💬 store routing (step 7)
def test_the_chat_lane_routes_to_the_store_only_for_an_engine_driven_pane():
    gate = _block("function chatStoreEligible", "function loadTranscriptView")
    assert "if (!(meta.kinds && meta.kinds.chat)) return false;" in gate   # a validated store exists
    assert "return !meta.sendbox;" in gate                                 # …and NOT send-box driven
    load = _block("function loadTranscriptView", "    // ---- PART 3: the right panel's EXPORT")
    # the third condition: the lane's OWN honest source tag says it fell back to a replay
    assert 'CS_REPLAY_SOURCES.indexOf(String(data.source || "none")) >= 0' in load
    assert 'const CS_REPLAY_SOURCES = ["pty", "recorded-raw", "capture", "none"];' in CLOSED_JS


def test_only_the_chat_segment_is_ever_routed_all_stays_the_raw_replay():
    load = _block("function loadTranscriptView", "    // ---- PART 3: the right panel's EXPORT")
    # the routing flag is SET exactly once, and only inside the branch guarded on key === "chat"
    assert load.count("csCache.chatFromStore = true") == 1
    at = load.index("csCache.chatFromStore = true")
    assert load.rindex('key === "chat" && chatStoreEligible()', 0, at) < at
    # …and READ only behind the same guard, so ≡ All has no path into the store at all
    assert load.count("csCache.chatFromStore") == 2
    assert 'if (key === "chat" && csCache.chatFromStore) {' in load
    assert 'loadKindView("chat", "chat_store", "chat")' in load
    # the FLAG is not a `views` slot: parking it there would be handed back as the cached store
    # payload and 💬 would render "(no entries)" forever (caught by the browser sweep).
    assert "views.chat_store = true" not in CLOSED_JS
    assert 'csCache = { sid: id, meta: "pending", views: {}, chatFromStore: false }' in CLOSED_JS
    assert 'const key = tools === "1" ? "all" : "chat";' in load           # the pair is unchanged


def test_the_routed_chat_view_reuses_the_store_renderer_the_other_kinds_use():
    assert JS.count("function csRenderEntries") == 1
    render = _block("function csRenderEntries", "function activeTx")
    assert 'else if (kind === "chat") {' in render
    assert "e.text" in render and "e.role" in render
    # the routed view goes through the SAME /api/closed/session_history endpoint
    assert '"/api/closed/session_history/" + encodeURIComponent(wantId) + "?kind="' in CLOSED_JS


def test_the_page_never_touches_the_send_box_gate_or_writes_a_store():
    # step 7 is view routing only: no PUT/PATCH of a store, no recordings write, no sweep call
    assert "sendbox_seen" not in CLOSED_JS
    assert 'method: "PUT"' not in CLOSED_JS
    # the one PATCH is part 2's rename, unchanged
    assert JS.count("async function saveChatName") == 1
