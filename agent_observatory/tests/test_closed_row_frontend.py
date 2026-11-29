"""Closed Sessions rows, PART 2 — the FRONT-END contract of the row design + its two actions.

Source/CSS assertions (the convention of test_live_avatar_controls.py and
test_gallery_v2_frontend.py): they pin the seams a browser run cannot pin cheaply — that the agent
chip reads the ONE palette source instead of its own hex, that the row's ✕/✎ are the SHARED
implementations the live History strip uses, and that the list never clobbers an open editor or an
armed ✕. The clicking itself is proven by the real-Chrome driver recorded in the run log.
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

#: the eight spawnable agent kinds the card names (the chip must colour each one)
AGENTS = ("claude", "codex", "opencode", "qwen", "antigravity", "hermes", "grok", "kimi")


def _root_block() -> str:
    start = CSS.index(":root {")
    return CSS[start:CSS.index("\n}", start)]


def _rules_for(pattern: str) -> list:
    """Every CSS rule body whose selector matches ``pattern`` (a regex)."""
    out = []
    for m in re.finditer(r"([^{}]+)\{([^{}]*)\}", CSS):
        if re.search(pattern, m.group(1)):
            out.append(m.group(2))
    return out


# ============================================================ ONE per-agent palette source
def test_root_declares_the_one_per_agent_palette():
    root = _root_block()
    for agent in AGENTS + ("wavefront",):
        assert f"--agent-{agent}:" in root, agent


def test_spawn_buttons_and_every_agent_chip_read_that_palette_and_never_a_hex():
    # the tinted families: spawn buttons, the History strip badge, the Closed Sessions chip,
    # and the Antigravity wordmark letters
    bodies = _rules_for(r"\.btn\.new-term\[data-agent|\.ch-badge\[data-agent|"
                        r"\.cs-chip\[data-agent|\.ag-(blue|red|yellow|green)\b")
    assert len(bodies) >= 20
    for body in bodies:
        assert not re.search(r"#[0-9a-fA-F]{3,8}\b", body), body   # no re-declared hex, ever
        assert "var(--agent-" in body, body


def test_the_row_chip_colour_is_the_spawn_buttons_colour_for_all_eight_kinds():
    for agent in AGENTS:
        chip = _rules_for(rf"\.cs-chip\[data-agent=\"{agent}\"\]")
        assert chip, agent
        assert f"--agent-chip: var(--agent-{agent})" in chip[0], agent
        button = _rules_for(rf"\.btn\.new-term\[data-agent=\"{agent}\"\]\s*\{{?$|"
                            rf"\.btn\.new-term\[data-agent=\"{agent}\"\]\s*$")
        # the button's own rule must reference the SAME var (its text tint, or — for the
        # gradient-bordered kinds — its identity stop)
        btn_rules = [b for b in _rules_for(rf"\.btn\.new-term\[data-agent=\"{agent}\"\]") if b]
        assert btn_rules, agent
        assert any(f"var(--agent-{agent})" in b for b in btn_rules), agent


def test_a_shell_or_unknown_kind_gets_a_neutral_chip():
    chip = _rules_for(r"\.closed-row \.cs-chip\s*$|\.closed-row \.cs-chip\b")
    assert any("var(--agent-chip, var(--text-3))" in b for b in chip)
    assert 'if (AGENT_KINDS.indexOf(kind) >= 0) chip.dataset.agent = kind;' in CLOSED_JS


def test_the_agent_kind_list_is_declared_once_and_shared():
    assert JS.count('["claude", "codex", "opencode", "qwen", "antigravity", "hermes", "grok", "wavefront", "kimi"]') == 1
    assert "const KIND_BADGE_AGENTS = AGENT_KINDS;" in LIVE_JS
    assert "const KNOWN_AGENTS = AGENT_KINDS;" in LIVE_JS


# ============================================================ the avatar: FINISHED photo only
def test_the_page_offers_exactly_two_avatar_choices_above_the_list():
    controls = HTML.index('class="avatar-display-controls"')
    lst = HTML.index('id="closed-list"')
    left = HTML.index('class="live-left"')
    assert left < controls < lst
    select = HTML[HTML.index('id="closed-avatar-size"'):HTML.index("</select>", controls)]
    assert select.count("<option") == 2
    assert 'value="mini"' in select and 'value="hidden"' in select
    assert ">Mini</option>" in select and ">Hidden</option>" in select


def test_the_avatar_pref_is_validated_persisted_and_applied():
    assert '["mini", "hidden"]' in CLOSED_JS
    assert 'localStorage.getItem("obs.closed.avatarSize") || "mini"' in CLOSED_JS
    assert 'localStorage.setItem("obs.closed.avatarSize", avatarSize)' in CLOSED_JS
    assert "listEl.dataset.avatarSize = avatarSize" in CLOSED_JS


def test_the_row_avatar_is_a_static_photo_from_the_gallery_resolver():
    assert '/api/gallery/finished_photos' in CLOSED_JS
    assert 'document.createElement("img")' in CLOSED_JS
    # PHOTOS ONLY — the closed rows never build a video element or read a video url
    assert 'createElement("video")' not in CLOSED_JS
    assert "video_url" not in CLOSED_JS
    # a photo that fails to load degrades to the placeholder, never a broken image
    assert 'img.addEventListener("error", () => box.classList.add("empty"))' in CLOSED_JS


def test_avatar_css_has_the_mini_size_the_hidden_mode_and_the_placeholder():
    assert "#closed-list { --closed-avatar-size: 44px; }" in CSS
    assert '#closed-list[data-avatar-size="hidden"] .cs-avatar { display: none; }' in CSS
    assert ".closed-row .cs-avatar.empty { display: flex;" in CSS
    assert ".closed-row .cs-avatar:not(.empty) .cs-avatar-fallback { display: none; }" in CSS


# ============================================================ the row line + date groups
def test_the_row_reads_date_chip_topic_actions():
    row = CLOSED_JS[CLOSED_JS.index("function buildRow"):CLOSED_JS.index("function renderList")]
    order = [row.index(bit) for bit in ('"cs-when"', '"cs-chip"', '"cs-topic"', '"cs-actions"')]
    assert order == sorted(order)
    assert 'row.appendChild(buildAvatar(rec));' in row
    assert 'fmtDayTime(rec.started_at)' in row


def test_crashed_row_exposes_expandable_recorder_tail_and_exit_context():
    row = CLOSED_JS[CLOSED_JS.index("function buildRow"):CLOSED_JS.index("function renderList")]
    assert 'rec.state === "crashed"' in row
    assert '"cs-crash-chip", "CRASHED"' in row
    assert '"details", "cs-crash-tail"' in row
    assert 'rec.crash_tail' in row and 'rec.recorder_tail_pointer' in row
    assert ".closed-row .cs-crash-tail pre {" in CSS


def test_a_saved_name_wins_over_the_automatic_topic():
    row = CLOSED_JS[CLOSED_JS.index("function buildRow"):CLOSED_JS.index("function renderList")]
    assert "const shown = name || topic || rec.label || cwdTail(rec.cwd) || rec.sid;" in row
    assert '"cs-topic" + (name ? " named" : "")' in row
    assert ".closed-row .cs-topic.named { font-weight: 700; }" in CSS


def test_date_group_headers_are_today_yesterday_then_the_date():
    assert 'return "Today"' in CLOSED_JS and 'return "Yesterday"' in CLOSED_JS
    render = CLOSED_JS[CLOSED_JS.index("function renderList"):]
    assert 'el("div", "cs-group", groupLabel(rowStamp(rec)))' in render
    assert ".cs-group {" in CSS


def test_the_topic_feed_is_batched_over_the_rendered_page():
    assert '"/api/closed/session_topics?sids=" + encodeURIComponent(batch.join(","))' in CLOSED_JS
    assert "const TOPIC_BATCH = 50;" in CLOSED_JS
    render = CLOSED_JS[CLOSED_JS.index("function renderList"):]
    assert "ensureTopics(page.map((rec) => rec.sid));" in render


# ============================================================ the two row ACTIONS
def test_the_arm_state_machine_exists_once_and_both_pages_use_it():
    assert JS.count("function makeArmedDeleteBtn") == 1
    assert JS.count("setTimeout(disarm, DEL_ARM_MS)") == 1      # one state machine, not two
    assert "const DEL_ARM_MS = 3500;" in JS
    assert "makeArmedDeleteBtn({" in LIVE_JS                    # the History strip's ✕
    assert "makeArmedDeleteBtn({" in CLOSED_JS                  # the Closed Sessions ✕
    assert JS.count("function beginInlineRename") == 1
    assert "beginInlineRename({" in LIVE_JS and "beginInlineRename({" in CLOSED_JS
    assert JS.count("async function saveChatName") == 1


def test_arming_and_editing_never_select_the_row():
    helper = JS[JS.index("function makeArmedDeleteBtn"):JS.index("function beginInlineRename")]
    assert "ev.stopPropagation();" in helper
    rename = JS[JS.index("function beginInlineRename"):JS.index("function makeRenameBtnFor")]
    assert 'wrap.addEventListener("click", (ev) => ev.stopPropagation());' in rename
    assert 'ev.stopPropagation();' in JS[JS.index("function makeRenameBtnFor"):
                                         JS.index("function wireRestartButtons")]


def test_delete_covers_every_chat_id_of_the_session_and_keeps_the_recording():
    # PART 3 re-anchor (claim unchanged): the loop moved OUT of makeSessionDeleteBtn into the
    # shared `deleteSessionChats`, because part 3's 🧹 bulk cleanup must run the identical
    # per-session delete — one call site, so a bulk sweep cannot take a shortcut past its guards.
    # Every assertion below is part 2's, verbatim, now read off that function.
    block = CLOSED_JS[CLOSED_JS.index("async function deleteSessionChats"):
                      CLOSED_JS.index("function makeSessionRenameBtn")]
    assert "for (const cid of ids" in block
    assert '"/api/chat_history/" + encodeURIComponent(cid), { method: "DELETE" }' in block
    assert "the recording is kept" in block
    # honest partial-failure reporting
    assert "failed.push" in block and 'throw new Error("delete failed — "' in block
    assert "sibling_errors" in block
    # nothing in the closed page ever deletes a recording
    assert "/api/recordings" not in block
    assert CLOSED_JS.count('method: "DELETE"') == 1


def test_a_session_with_no_chat_history_cannot_be_renamed_or_deleted():
    assert 'disabledTitle: "no chat history to delete"' in CLOSED_JS
    assert '"no chat history to name"' in CLOSED_JS


def test_rename_targets_the_primary_chat_and_says_so():
    block = CLOSED_JS[CLOSED_JS.index("function makeSessionRenameBtn"):
                      CLOSED_JS.index("function buildRow")]
    assert "info.primary_chat_id" in block
    assert "primary chat" in block                     # the control's title text says which chat
    assert "saveChatName(primary, value)" in block
    assert 'row.querySelector(".cs-topic")' in block


def test_a_re_render_never_clobbers_an_open_editor_or_an_armed_delete():
    render = CLOSED_JS[CLOSED_JS.index("function renderList"):]
    assert 'if (listEl.querySelector(".ch-name-edit, .ch-del.armed")) return;' in render
    # the live strip keeps its own guard
    assert 'if (histListEl.querySelector(".ch-name-edit")) return;' in LIVE_JS


def test_the_actions_reuse_the_history_strips_control_styles():
    # one definition of the ✕ / ✎ / editor styles — the closed rows just use the same classes
    assert CSS.count(".ch-del {") == 1 and CSS.count(".ch-ren {") == 1
    assert CSS.count("\n.ch-name-edit {") == 1      # the base rule (the .ch-edit-row tweak aside)
    assert 'el("button", "ch-del", "✕")' in JS and JS.count('el("button", "ch-del", "✕")') == 1
    assert JS.count('el("button", "ch-ren", "✎")') == 1


# ============================================================ Part 1's seams stay put
def test_part_one_seams_are_untouched():
    assert 'rec.open === false' in CLOSED_JS                    # the closed-pane list source
    assert "const PAGE = 50;" in CLOSED_JS                      # paging
    for tx in ("chat", "tool", "code", "all"):
        assert f'data-tx="{tx}"' in HTML                        # the four views
    assert "function selectHashTarget" in CLOSED_JS             # #<sid> deep-links
    assert '/api/closed/session_history/' in CLOSED_JS
    assert '/api/session_log/' in CLOSED_JS
