"""Phase B (codex): tool-call + code-change extraction from the terminal screen render.

Anchored to a real captured-shape fixture (tests/fixtures/screens/codex_session.txt). Independent
of the rollout JSONL — proves we recover what codex DISPLAYED.
"""
from __future__ import annotations
import os

from observatory import codex_tool_call_history as T
from observatory import codex_code_history as C

_FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "screens", "codex_session.txt")


def _lines():
    return open(_FIXTURE, encoding="utf-8").read().splitlines()


def test_tool_calls_extracted_in_order():
    calls = T.extract_tool_calls(_lines())
    tools = [c["tool"] for c in calls]
    assert tools == ["Write", "Bash", "Read", "Edit"]
    by = {c["tool"]: c for c in calls}
    assert by["Write"]["target"] == "snake.py"
    assert "py_compile" in by["Bash"]["target"]
    assert by["Write"]["status"].startswith("Wrote 150 lines")
    assert by["Bash"]["status"].startswith("OK: compiles")


def test_prose_glyph_lines_not_tools():
    # "● I'll create…" and "● The game is ready…" are prose, not tool calls.
    calls = T.extract_tool_calls(_lines())
    assert not any("game is ready" in c["target"].lower() for c in calls)
    assert not any("i'll create" in c["target"].lower() for c in calls)


def test_code_changes_only_mutating_tools():
    changes = C.extract_code_changes(_lines())
    assert [(c["tool"], c["file_path"]) for c in changes] == [("Write", "snake.py"), ("Edit", "snake.py")]
    # Bash / Read are NOT code changes
    assert all(c["tool"] in ("Write", "Edit", "MultiEdit", "Create", "Update", "NotebookEdit") for c in changes)


def test_code_change_carries_the_preview_diff():
    changes = C.extract_code_changes(_lines())
    write = changes[0]
    assert "Wrote 150 lines" in write["diff"]
    assert "#!/usr/bin/env python3" in write["diff"]      # the preview body the CLI printed
    edit = changes[1]
    assert "speed = 80" in edit["diff"] and "speed = 100" in edit["diff"]   # +/- diff preview


def test_empty_and_garbage_safe():
    assert T.extract_tool_calls([]) == [] and C.extract_code_changes([]) == []
    junk = ["random", "● not a tool just prose", "  ⎿  orphan result", "❯ user typed"]
    assert T.extract_tool_calls(junk) == [] and C.extract_code_changes(junk) == []


def test_codex_0_14x_tool_calls_ran_read_write():
    """codex 0.14x renders tools as `• Ran <cmd>` (+ `└ output`), `• Explored`/`└ Read <file>`, and
    `• Added/Edited <file> (+N -M)`. Extract each as a structured call."""
    from observatory import codex_tool_call_history as ct
    screen = [
        "• Explored",
        "  └ Read snake.py",
        "• Ran python3 -m py_compile snake.py",
        "  └ (no output)",
        "• Added hello.py (+2 -0)",
        "    1 +for i in range(1, 4):",
        "    2 +    print(i)",
        "• Ran python3 hello.py",
        "  └ 1",
        "    2",
        "• Edited config.py (+1 -1)",
    ]
    tools = ct.extract_tool_calls(screen)
    got = [(t["tool"], t["target"], t["status"]) for t in tools]
    assert ("Read", "snake.py", "") in got
    assert ("Bash", "python3 -m py_compile snake.py", "(no output)") in got
    assert ("Write", "hello.py", "") in got
    assert ("Bash", "python3 hello.py", "1") in got
    assert ("Edit", "config.py", "") in got


def test_codex_0_14x_code_change_added_with_numbered_diff():
    """A `• Added <file> (+N -M)` header + line-numbered `<n> +code` diff becomes a Write change with
    the line numbers dropped (`+code`/`-code` kept)."""
    from observatory import codex_code_history as cc
    screen = [
        "• I’m creating hello.py.",
        "• Added hello.py (+2 -0)",
        "    1 +for i in range(1, 4):",
        "    2 +    print(i)",
        "• Ran python3 hello.py",
    ]
    changes = cc.extract_code_changes(screen)
    assert len(changes) == 1
    assert changes[0]["tool"] == "Write" and changes[0]["file_path"] == "hello.py"
    assert changes[0]["diff"] == "+for i in range(1, 4):\n+    print(i)"


def test_background_terminal_command_is_recorded_as_a_tool_call():
    """The card says this command "belongs in tool_calls" — so it is routed there, not just
    dropped from chat. Both the ↳-glyphed and the un-glyphed live forms are accepted."""
    calls = T.extract_tool_calls([
        "● Waited for background terminal · PYTHONPATH=agent_observatory python3 -m pytest -q",
        "  ↳ Interacted with background terminal · vtt.server --host 127.0.0.1 --port 18077",
    ])
    assert [c["tool"] for c in calls] == ["Bash", "Bash"]
    assert calls[0]["target"] == "PYTHONPATH=agent_observatory python3 -m pytest -q"
    assert calls[1]["target"] == "vtt.server --host 127.0.0.1 --port 18077"


def test_background_terminal_progress_counter_is_not_a_tool_call():
    """The counter shape carries no command — the `·` separator is what makes it a call."""
    assert T.extract_tool_calls(["● Waiting for background terminal     47"]) == []
    assert T.extract_tool_calls(["● Waiting for background terminal  1  06"]) == []


def test_background_terminal_prose_is_not_a_tool_call():
    """Anti-overreach on the extractor side too."""
    assert T.extract_tool_calls([
        "● I interacted with the background terminal to stop the server, then verified it."]) == []


# ── wrapped command headers (auditor finding, rework #4) ──────────────────────────────────────
# The chat parser dropped a wrapped gutter line and its continuation rows, but tool_calls kept
# only the FIRST visual row — recording the command truncated mid-flag, as if that were the whole
# command. Both command headers are affected; both are covered here.

def _wrapped_screen():
    import os
    path = os.path.join(os.path.dirname(__file__), "fixtures", "screens",
                        "codex_background_terminal_wrapped.txt")
    with open(path, encoding="utf-8") as fh:
        return fh.read().splitlines()


def test_wrapped_background_terminal_command_is_recorded_WHOLE():
    """The exact defect: the target ended at `--screens`, cut mid-flag."""
    calls = T.extract_tool_calls(_wrapped_screen())
    assert calls, "the wrapped gutter line produced no tool call at all"
    target = calls[0]["target"]
    assert "--screenshot=" in target, "the flag the wrap split in half was not rejoined"
    assert "shot.png" in target
    assert target.endswith("about:blank"), f"target still truncated: {target[-40:]!r}"
    assert "--screens " not in target, "rows were joined with a separator, corrupting the command"


def test_wrapped_ran_command_is_recorded_WHOLE():
    """`• Ran <cmd>` truncated identically (measured: a 394-char command recorded as 294)."""
    W = 300
    cmd = ("python3 -m pytest agent_observatory -q --maxfail=1 "
           + "--ignore=agent_observatory/tests/test_x.py " * 8).rstrip()
    head = "● Ran " + cmd
    rows = [head[i:i + W] for i in range(0, len(head), W)]
    assert len(rows) > 1, "fixture must actually wrap"
    screen = ["❯ run it", *rows, "  " + "x" * (W - 2), "● It passed."]
    assert T.extract_tool_calls(screen)[0]["target"] == cmd


def test_unwrap_is_identity_on_a_capture_that_does_not_wrap():
    """Anti-overreach: an ordinary short capture must be extracted exactly as before."""
    plain = ["● Ran python3 -m py_compile snake.py", "  └ (no output)",
             "● Added snake.py (+117 -0)"]
    assert T.extract_tool_calls(plain) == [
        {"tool": "Bash", "target": "python3 -m py_compile snake.py", "status": "(no output)"},
        {"tool": "Write", "target": "snake.py", "status": ""},
    ]


def test_unwrap_stops_at_the_next_marker_row():
    """A full-width header followed by a NEW marker row must not swallow it."""
    W = 300
    head = ("● Ran " + "echo " + "a" * 400)[:W]
    screen = ["❯ hi", head, "● This is the next real assistant line, not part of the command.",
              "  " + "y" * (W - 2)]
    target = T.extract_tool_calls(screen)[0]["target"]
    assert "next real assistant line" not in target


# ── multi-line command blocks (auditor finding, rework #5) ────────────────────────────────────
# codex renders a multi-line shell script as a one-line header plus a `│` gutter. Only the header
# was recorded, so a real background-server command reached tool_calls as target "set -e".

_MULTILINE = [
    "● Ran set -e",
    "  │ python3 -m http.server 8099 > /tmp/codex_http_8099.log 2>&1 &",
    "  │ pid=$!",
    "  │ … +5 lines",
    "  └ worked pid=292101 bytes=277",
]


def test_multiline_command_body_is_recorded_not_discarded():
    """The visible `│` rows belong to the command, not to nothing."""
    calls = T.extract_tool_calls(_MULTILINE)
    assert len(calls) == 1
    target = calls[0]["target"]
    assert target.splitlines()[0] == "set -e"
    assert "python3 -m http.server 8099 > /tmp/codex_http_8099.log 2>&1 &" in target
    assert "pid=$!" in target
    assert calls[0]["status"] == "worked pid=292101 bytes=277"


def test_multiline_command_keeps_codex_own_elision_marker():
    """`… +5 lines` is KEPT on purpose.

    codex does not print the remaining lines, so nothing can recover them. A target that simply
    ended after the visible rows would claim to be the whole command; keeping codex's own marker
    makes the record say what it actually is — the visible part of a longer command.
    """
    target = T.extract_tool_calls(_MULTILINE)[0]["target"]
    assert "… +5 lines" in target, "the elision marker was dropped, making the record look complete"


def test_single_line_command_is_unchanged():
    """Anti-overreach: the ordinary one-line command keeps its exact old shape."""
    assert T.extract_tool_calls(["● Ran python3 -m py_compile snake.py", "  └ (no output)"]) == [
        {"tool": "Bash", "target": "python3 -m py_compile snake.py", "status": "(no output)"}]


def test_command_body_gutter_does_not_attach_to_a_bare_tool_call():
    """Only a COMMAND header accepts a `│` body — a legacy bare tool line must not absorb one."""
    assert T.extract_tool_calls(
        ["  Write(snake.py)", "  │ not part of a command", "  ⎿  Wrote 150 lines"]) == [
        {"tool": "Write", "target": "snake.py", "status": "Wrote 150 lines"}]


def test_wrapped_header_is_not_spliced_onto_its_command_body():
    """A full-width header followed by a `│` row is a header plus its BODY, not a wrap.

    Joining those character-exact would splice the second command line onto the end of the first,
    silently inventing a command that was never run.
    """
    W = 300
    head = ("● Ran " + "echo " + "b" * 400)[:W]
    screen = ["❯ hi", head, "  │ second_command --flag", "  " + "y" * (W - 2), "  └ done"]
    target = T.extract_tool_calls(screen)[0]["target"]
    first = target.splitlines()[0]
    assert not first.endswith("second_command --flag"), "body row was spliced onto the header"
    assert "second_command --flag" in target, "body row was lost"


# ── codex 0.144x shape gap (validation nro 4, run 2026-07-25_0005, live-proven on pane ─────────
# c93fb1a82d63 + the operator's proof-run capture pane d26a5f269986): every shape below was
# DISPLAYED by the step-5 sweep and MISSED (or corrupted) by the extractor. One row each.

def test_deleted_single_file_is_a_delete_row():
    """`• Deleted <path> (+0 -n)` — displayed live 20:44, never recorded (shape gap)."""
    calls = T.extract_tool_calls([
        "• Deleted tool_test.jddqgt/probe.txt (+0 -1)",
        "    1 -edited",
    ])
    assert calls == [{"tool": "Delete", "target": "tool_test.jddqgt/probe.txt", "status": ""}]


def test_multi_file_edit_emits_one_row_per_file():
    """The `• Edited 2 files (+0 -6)` header carries NO file — the per-file `└ <path> (+a -b)`
    sub-rows are the calls. Pre-fix this recorded target '2' and dropped the SECOND file
    (subagent-word-game/game.py lost, operator proof-run 2026-07-24)."""
    calls = T.extract_tool_calls([
        "• Edited 2 files (+0 -6)",
        "  └ safe-tool-test/game.py (+0 -3)",
        "    1 -secret = \"sandbox\"",
        "    2 -guess = input(\"Guess the word: \").strip().lower()",
        "",
        "  └ subagent-word-game/game.py (+0 -3)",
        "    1 -secret = \"kiwi\"",
    ])
    assert [(c["tool"], c["target"]) for c in calls] == [
        ("Edit", "safe-tool-test/game.py"), ("Edit", "subagent-word-game/game.py")]
    assert all(c["target"] != "2" for c in calls)


def test_unknown_bullet_header_terminates_the_pending_region():
    """THE BLEED: an unknown `•` header must CLOSE the preceding tool's region, so a later
    `└` line can never fill the earlier row's status (proof-run: the MCP result row became the
    Bash row's status — `read -r line…` → `codex_apps.read_mcp_resour…`)."""
    calls = T.extract_tool_calls([
        "• Ran read -r line; echo \"received: $line\"",
        "• Something codex has never shown before",
        "  └ codex_apps.read_mcp_resource({\"server\":\"codex_apps\"})",
    ])
    assert calls[0] == {"tool": "Bash", "target": 'read -r line; echo "received: $line"',
                        "status": ""}
    assert "read_mcp_resource" not in calls[0]["status"]


def test_explored_list_and_search_are_rows():
    """`• Explored` covers more than `└ Read`: `└ List <dir>` and `└ Search <pat> in <where>`
    (both displayed live in the sweep)."""
    calls = T.extract_tool_calls([
        "• Explored",
        "  └ List codex-word-game-sandbox",
        "• Explored",
        "  └ Search test tools safely|isolated temp in MEMORY.md",
        "• Explored",
        "  └ Read MEMORY.md",
    ])
    assert [(c["tool"], c["target"]) for c in calls] == [
        ("List", "codex-word-game-sandbox"),
        ("Search", "test tools safely|isolated temp in MEMORY.md"),
        ("Read", "MEMORY.md"),
    ]


def test_mcp_calling_and_called_inline():
    """`• Calling <server>.<method>(<args>)` is the running render, `• Called …` + `└ {json}`
    the settled one — one row identity each (the store's settle-replace folds the pair)."""
    calls = T.extract_tool_calls([
        "• Calling codex.list_mcp_resources({})",
        "• Called codex.list_mcp_resources({})",
        "  └ {\"resources\": [{\"server\": \"codex_apps\"}]}",
    ])
    assert calls[0] == {"tool": "codex.list_mcp_resources", "target": "{}", "status": ""}
    assert calls[1]["tool"] == "codex.list_mcp_resources" and calls[1]["target"] == "{}"
    assert calls[1]["status"].startswith('{"resources":')


def test_mcp_called_bare_with_wrapped_method_row():
    """The bare form: `• Called` alone, the identity on the `└ <method>(<args>` row — which
    wraps MID-TOKEN at codex's own column (not the pane's), continuation indented deeper; the
    JSON result follows on indented rows. Record the WHOLE call, never the wrapped truncation,
    and take the JSON head as status."""
    calls = T.extract_tool_calls([
        "• Called",
        "  └ codex_apps.read_mcp_resource({\"server\":\"codex_apps\",\"uri\":\"plugin://",
        "        plugin_connector_1p_2330815c823c8191941e5dc465bb899f\"})",
        "    {\"server\": \"codex_apps\", \"uri\": \"plugin://plugin_connector_1p\", \"contents\": []}",
    ])
    assert len(calls) == 1
    call = calls[0]
    assert call["tool"] == "codex_apps.read_mcp_resource"
    assert call["target"] == '{"server":"codex_apps","uri":"plugin://plugin_connector_1p_2330815c823c8191941e5dc465bb899f"}'
    assert call["status"].startswith('{"server": "codex_apps"')


def test_web_search_running_then_settled():
    """`• Searching the web` (running) -> `• Searched the web[ for <q>]` (settled). Both map to
    WebSearch; the settled render carries the query (live: `for Python official website`)."""
    calls = T.extract_tool_calls([
        "• Searching the web",
        "• Searched the web for Python official website",
        "• Searching the web",
        "• Searched the web",
    ])
    assert calls[0] == {"tool": "WebSearch", "target": "", "status": ""}
    assert calls[1] == {"tool": "WebSearch", "target": "Python official website",
                        "status": "Searched the web"}
    assert calls[2] == {"tool": "WebSearch", "target": "", "status": ""}
    assert calls[3] == {"tool": "WebSearch", "target": "", "status": "Searched the web"}


def test_subagent_lifecycle_uuid_forms():
    """The uuid forms (operator proof-run): Spawned/Closed/Resuming/Resumed/Sent input/
    Waiting for/Finished waiting — one row each, the └ line as status/identity."""
    calls = T.extract_tool_calls([
        "• Spawned 019f9498-39bc-7833-9576-53784b541ce9 (gpt-5.6-sol medium)",
        "  └ Create a tiny one-word guessing game in a unique temporary directory",
        "• Resuming 019f9498-39bc-7833-9576-53784b541ce9",
        "• Resumed 019f9498-39bc-7833-9576-53784b541ce9",
        "  └ Pending init",
        "• Sent input to 019f9498-39bc-7833-9576-53784b541ce9",
        "  └ Reply only with PONG. Make no file changes.",
        "• Waiting for 019f9498-39bc-7833-9576-53784b541ce9",
        "• Finished waiting",
        "  └ 019f9498-39bc-7833-9576-53784b541ce9: Completed - PONG",
        "• Closed 019f9498-39bc-7833-9576-53784b541ce9",
    ])
    got = [(c["tool"], c["target"], c["status"]) for c in calls]
    assert ("SpawnAgent", "019f9498-39bc-7833-9576-53784b541ce9 (gpt-5.6-sol medium)",
            "Create a tiny one-word guessing game in a unique temporary directory") in got
    assert ("ResumeAgent", "019f9498-39bc-7833-9576-53784b541ce9", "") in got
    assert ("ResumeAgent", "019f9498-39bc-7833-9576-53784b541ce9", "Pending init") in got
    assert ("MessageAgent", "019f9498-39bc-7833-9576-53784b541ce9",
            "Reply only with PONG. Make no file changes.") in got
    assert ("WaitAgent", "019f9498-39bc-7833-9576-53784b541ce9", "") in got
    assert ("WaitAgent", "019f9498-39bc-7833-9576-53784b541ce9", "Completed - PONG") in got
    assert ("CloseAgent", "019f9498-39bc-7833-9576-53784b541ce9", "") in got


def test_subagent_wait_agents_collective_form():
    """`• Waiting for agents` / `• Finished waiting` + `└ No agents completed yet` (live sweep)
    — the collective form keeps the 'agents' target so the pair folds."""
    calls = T.extract_tool_calls([
        "• Waiting for agents",
        "• Finished waiting",
        "  └ No agents completed yet",
    ])
    assert calls[0] == {"tool": "WaitAgent", "target": "agents", "status": ""}
    assert calls[1] == {"tool": "WaitAgent", "target": "agents",
                        "status": "No agents completed yet"}


def test_backtick_agent_start_and_interact():
    """`• Started `<goal-path>` [· <suffix>]` and `• Interacted with `<goal-path>`` — the
    goal-named sub-agent renders (live sweep: `/root/tool_probe` with a `· Main [default]`
    suffix that must NOT pollute the target)."""
    calls = T.extract_tool_calls([
        "• Started `/root/tool_probe` · Main [default]",
        "• Interacted with `/root/tool_probe`",
    ])
    assert calls[0] == {"tool": "StartAgent", "target": "/root/tool_probe", "status": ""}
    assert calls[1] == {"tool": "InteractAgent", "target": "/root/tool_probe", "status": ""}


def test_viewed_image_and_updated_plan():
    """`• Viewed Image` + `└ <file>`; `• Updated Plan` + `└ <summary>` with its checklist rows
    ignored (the ✔/□ items are plan CONTENT, not calls)."""
    calls = T.extract_tool_calls([
        "• Viewed Image",
        "  └ sandbox_test_image.png",
        "• Updated Plan",
        "  └ All demonstrations passed; only exact cleanup and final goal closure remain.",
        "    ✔ Inspect sandbox and active goal state",
        "    □ Clean up exact test artifacts and report coverage",
    ])
    assert calls[0] == {"tool": "ViewImage", "target": "sandbox_test_image.png", "status": ""}
    assert calls[1] == {"tool": "UpdatePlan",
                        "target": "All demonstrations passed; only exact cleanup and final goal closure remain.",
                        "status": ""}
    assert len(calls) == 2


# ── code history: Deleted + multi-file (same live evidence) ─────────────────────────────────────

def test_code_change_deleted_single_file():
    from observatory import codex_code_history as cc
    changes = cc.extract_code_changes([
        "• Deleted tool_test.jddqgt/probe.txt (+0 -1)",
        "    1 -edited",
    ])
    assert len(changes) == 1
    assert changes[0]["tool"] == "Delete" and changes[0]["file_path"] == "tool_test.jddqgt/probe.txt"
    assert changes[0]["diff"] == "-edited"


def test_code_change_multi_file_edit_one_entry_per_file():
    """The multi-file header yields ONE ENTRY PER `└ <path>` sub-row, each with its OWN diff —
    the second file's change is never dropped."""
    from observatory import codex_code_history as cc
    changes = cc.extract_code_changes([
        "• Edited 2 files (+0 -6)",
        "  └ safe-tool-test/game.py (+0 -3)",
        "    1 -secret = \"sandbox\"",
        "    2 -guess = input(\"Guess the word: \").strip().lower()",
        "",
        "  └ subagent-word-game/game.py (+0 -3)",
        "    1 -secret = \"kiwi\"",
    ])
    assert [(c["tool"], c["file_path"]) for c in changes] == [
        ("Edit", "safe-tool-test/game.py"), ("Edit", "subagent-word-game/game.py")]
    assert changes[0]["diff"] == '-secret = "sandbox"\n-guess = input("Guess the word: ").strip().lower()'
    assert changes[1]["diff"] == '-secret = "kiwi"'
