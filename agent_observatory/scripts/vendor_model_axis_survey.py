#!/usr/bin/env python3
"""Which of the eight CLIs can have their MODEL recorded from their own store — DERIVED, not quoted.

WHY A SCRIPT AND NOT A NUMBER IN A DOC. This axis has been written down as "2 of 8", "3 of 8" and
"4 of 8" at different times, each stale within a commit or two, and the reason is always the same:
the count was a sentence somebody had to remember to update. `docs/reference/live_matrix_3b.md`
carries the table; this is how the table's cells are re-derived, so the next person changes a
number by running something rather than by editing prose.

THE INSTRUMENT IS THE DEFECT THIS SURVEY EXISTS TO AVOID, and the history is explicit: three
separate probes reported "codex has no model" while reading `record["model"]` and
`record["message"]["model"]` — the value is at `payload.model`, on `turn_context`, a record type a
probe does not naturally reach for. So this does NOT read a guessed path. It walks every record to
any depth and reports every JSON path at which a model-shaped key holds a string, which is a
question that cannot be answered wrongly by looking in the wrong place.

AND IT VALIDATES ITSELF BEFORE IT REPORTS A ZERO. claude is the known-good: its store demonstrably
carries `message.model`. If the walker cannot find claude's model, the survey says so and exits
non-zero rather than printing a table of zeroes that reads like a finding. "If your probe reports
none, first make it report a number you already know is there."

READ-ONLY, on the operator's live credentials directories. Nothing here opens a file for writing;
the one SQLite store is opened through a `mode=ro&immutable=1` URI so no lock or journal is taken.

    python3 scripts/vendor_model_axis_survey.py [--json]
"""
from __future__ import annotations

import argparse
import collections
import glob
import json
import os
import re
import sqlite3
import sys

# The survey READS the stores with its own reimplemented parsers — deliberately, so a broken
# product reader cannot make a store look empty. But line (2) of its report is the PRODUCT's
# capability and must be read out of the product, so `agent_observatory/` goes on the path.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

HOME = os.path.expanduser("~")

#: A key that NAMES a model. Deliberately wider than any one vendor's spelling — claude writes
#: `model`, grok `model_id`, and the point of the walk is to find the spelling rather than assume
#: it. `model_provider` and `model_context_window` are NOT model names and are excluded by the
#: anchored pattern.
_MODEL_KEY = re.compile(r"^model(_?(id|name|version|slug))?$", re.I)

#: Values that name no model. `model_provider` values ("openai") slip in nowhere, but a store that
#: writes an empty string or a placeholder should not count as recordable.
_NOT_A_MODEL = {"", "none", "null", "unknown", "default", "auto"}


def _walk(value, path="", out=None):
    """Every (json path, value) at which a model-shaped key holds a non-empty string."""
    out = [] if out is None else out
    if isinstance(value, dict):
        for key, sub in value.items():
            here = f"{path}.{key}" if path else key
            if _MODEL_KEY.match(str(key)) and isinstance(sub, str) \
                    and sub.strip().lower() not in _NOT_A_MODEL:
                out.append((here, sub))
            _walk(sub, here, out)
    elif isinstance(value, list):
        for item in value:
            _walk(item, f"{path}[]", out)
    return out


def _jsonl_records(path, limit=200_000):
    """Line-oriented JSONL, tolerating a half-written tail — `vendor_ingest.read_records`' rule,
    reimplemented here so this script stays runnable without the package on the path."""
    out = []
    try:
        with open(path, "r", errors="replace") as handle:
            for line in handle:
                if len(out) >= limit:
                    break
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        return []
    return out


def _json_records(path):
    """A whole-file JSON object — hermes' shape, which the JSONL reader cannot see at all."""
    try:
        with open(path, "r", errors="replace") as handle:
            body = json.load(handle)
    except (OSError, ValueError):
        return []
    return body if isinstance(body, list) else [body]


def _survey_files(pattern, reader):
    files = sorted(glob.glob(os.path.join(HOME, pattern)))
    paths = collections.Counter()
    values = collections.Counter()
    with_model = 0
    for path in files:
        found = []
        for record in reader(path):
            found.extend(_walk(record))
        if found:
            with_model += 1
            for where, value in found:
                paths[where] += 1
                values[value] += 1
    return {"files": len(files), "files_with_a_model": with_model,
            "paths": dict(paths.most_common(6)), "values": dict(values.most_common(6))}


def _survey_sqlite(relative):
    """opencode's store: a 247 MB SQLite file, not a glob. Opened READ-ONLY and IMMUTABLE."""
    path = os.path.join(HOME, relative)
    if not os.path.exists(path):
        return {"files": 0, "files_with_a_model": 0, "paths": {}, "values": {},
                "note": "no such store"}
    paths, values = collections.Counter(), collections.Counter()
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
    except sqlite3.Error as exc:
        return {"files": 1, "files_with_a_model": 0, "paths": {}, "values": {},
                "note": f"could not open read-only: {exc}"}
    try:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")]
        for table in tables:
            try:
                rows = conn.execute(f'SELECT * FROM "{table}" LIMIT 20000')
                columns = [d[0] for d in rows.description]
                for row in rows:
                    for column, cell in zip(columns, row):
                        if _MODEL_KEY.match(column) and isinstance(cell, str) \
                                and cell.strip().lower() not in _NOT_A_MODEL:
                            paths[f"{table}.{column}"] += 1
                            values[cell] += 1
                        elif isinstance(cell, str) and cell.startswith("{"):
                            try:
                                blob = json.loads(cell)
                            except ValueError:
                                continue
                            for where, value in _walk(blob):
                                paths[f"{table}.{column}:{where}"] += 1
                                values[value] += 1
            except sqlite3.Error:
                continue
    finally:
        conn.close()
    return {"files": 1, "files_with_a_model": 1 if values else 0,
            "paths": dict(paths.most_common(6)), "values": dict(values.most_common(6)),
            "note": f"SQLite, {len(tables)} tables, first 20k rows each",
            "no_reader": "it is a 247 MB SQLite store, not a file glob FORMATS can declare"}


#: THE DECLARED STORE PER CLI — the one `vendor_ingest.FORMATS` reads where a reader exists, and
#: the one the CLI actually writes where it does not. Where those differ, BOTH are surveyed,
#: because "the reader exists and the model is not in it" is a different answer from "no reader",
#: and kimi is exactly that case.
STORES = [
    ("claude", ".claude/projects/*/*.jsonl", _jsonl_records, "declared, reader landed"),
    ("codex", ".codex/sessions/*/*/*/rollout-*.jsonl", _jsonl_records, "declared, reader landed"),
    ("kimi", ".kimi/sessions/*/*/wire.jsonl", _jsonl_records, "declared, reader landed"),
    ("kimi-code", ".kimi-code/sessions/*/*/agents/*/*.jsonl", _jsonl_records,
     "NOT declared: the CURRENT CLI's own store, no reader"),
    ("qwen", ".qwen/projects/*/chats/*.jsonl", _jsonl_records, "declared, reader landed"),
    ("grok", ".grok/sessions/*/*/chat_history.jsonl", _jsonl_records, "declared, reader landed"),
    # HERMES IS SPLIT, because its directory is not one store. 64 files: 11 real sessions, 52
    # failed-request dumps and one index. A count taken over the directory answers neither
    # question — see the `hermes` row of `docs/reference/live_matrix_3b.md`, which called this
    # store "web analytics, not a model source" on 14,027 records sampled from somewhere else.
    ("hermes", ".hermes/sessions/session_*.json", _json_records,
     "no reader: whole-file JSON, which the JSONL reader returns ZERO records for"),
    ("hermes-request-dumps", ".hermes/sessions/request_dump_*.json", _json_records,
     "not sessions: dumps of failed requests"),
    ("antigravity", ".gemini/antigravity-cli/brain/*/.system_generated/logs/transcript.jsonl",
     _jsonl_records, "no reader: post-hoc transcript, bound by the standing decision"),
]

#: WHY a store with a model has no reader, per CLI — the cell the acceptance criterion asks for by
#: name. Only CLIs that HAVE a model and no `FORMATS` entry need one; the rest are answered from the
#: measurement itself ("no model-shaped key at any depth") and must not be given prose.
_NO_READER = {
    "hermes": "its sessions are whole-file JSON, which the line-oriented reader returns ZERO "
              "records for (64 of 64) — the silent-zero case, now warned",
    "opencode": "it is a 247 MB SQLite store, not a file glob FORMATS can declare",
}

#: The eight the suite drives. `kimi-code` is a store, not a ninth CLI.
SUPPORTED_CLIS = ("claude", "codex", "opencode", "antigravity", "hermes", "grok", "kimi", "qwen")

#: Rows that are a SECOND store for a CLI already in the list above, surveyed because "the reader
#: exists and the model is not in it" is a different answer from "no reader" and both of those are
#: different from "a store the CLI writes has one". They are evidence, never a count of their own.
_SECOND_STORES = ("kimi-code", "hermes-request-dumps")


def reportable():
    """The CLIs whose model the PRODUCT can put on a pane row, read out of the product itself.

    THIS FUNCTION IS THE FIX FOR WHAT THIS SCRIPT GOT WRONG. It printed one number — "recordable
    from the declared store" — computed from whether a store contains a model, and that number
    (6 of 8, counting hermes and opencode) contradicted the product, which exposes a model callback
    for four. Two true facts, one label, and the executable evidence disagreeing with the page it
    was written to support is worse than either fact being missing.

    They are now two lines with two names, and this one is DERIVED FROM `FORMATS` rather than
    restated — the same rule the reader count already lives under. A store with a model and no
    reader is a CANDIDATE, not a capability.
    """
    from chat_history import vendor_ingest
    return sorted(cli for cli, fmt in vendor_ingest.FORMATS.items() if fmt.model)


def present_in_a_store(results):
    """The CLIs with a model SOMEWHERE in a store they write — the upper bound on the axis.

    A second store counts for its CLI: kimi's declared `~/.kimi/sessions` carries none in any of
    its 26 files, and the current kimi-code CLI writes one to `~/.kimi-code`. Saying "kimi has no
    model" would be as wrong as saying it is recordable today.
    """
    owners = {"kimi-code": "kimi", "hermes-request-dumps": "hermes"}
    found = set()
    for cli, row in results.items():
        if row["files_with_a_model"]:
            found.add(owners.get(cli, cli))
    return sorted(found & set(SUPPORTED_CLIS))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args()

    results = {}
    for cli, pattern, reader, note in STORES:
        row = _survey_files(pattern, reader)
        row["store"] = f"~/{pattern}"
        row["note"] = note
        # WHY NO READER, as its own field. It was being recovered by splitting `note` on a colon,
        # which produced "declared, reader landed" as kimi's REASON FOR HAVING NO READER — a
        # sentence that is not only wrong, it says the opposite of itself.
        row["no_reader"] = _NO_READER.get(cli, "")
        results[cli] = row
    results["opencode"] = _survey_sqlite(".local/share/opencode/opencode.db")
    results["opencode"]["store"] = "~/.local/share/opencode/opencode.db"

    # THE KNOWN-GOOD GATE. A table of zeroes from a broken walker looks exactly like a finding.
    good = results["claude"]
    if not good["files_with_a_model"]:
        print("INSTRUMENT FAILED: the walker found no model in claude's store, which demonstrably "
              "carries one at message.model. Every zero below is this probe, not the data.",
              file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(results, indent=2, sort_keys=True))
        return 0

    print(f"KNOWN-GOOD FIRST: claude, {good['files_with_a_model']} of {good['files']} files carry "
          f"a model at {sorted(good['paths'])}. The instrument works; the zeros below are data.\n")
    print(f"{'cli':<12} {'files':>6} {'with model':>11}  where / why")
    for cli in sorted(results):
        row = results[cli]
        where = ", ".join(sorted(row["paths"])) or row.get("note", "")
        tag = " (2nd store)" if cli in _SECOND_STORES else ""
        print(f"{cli:<12} {row['files']:>6} {row['files_with_a_model']:>11}  {where[:84]}{tag}")

    # TWO NUMBERS, TWO NAMES. See `reportable()`: one line conflating them is the defect this
    # section was rewritten to remove.
    present = present_in_a_store(results)
    can_report = reportable()
    print(f"\n(1) MODEL PRESENT in a store the CLI writes ....... {len(present)} of "
          f"{len(SUPPORTED_CLIS)} — {', '.join(present)}")
    print(f"(2) MODEL REPORTABLE by the product today ........ {len(can_report)} of "
          f"{len(SUPPORTED_CLIS)} — {', '.join(can_report)}")
    print("    (2) is read out of `vendor_ingest.FORMATS`, not out of this survey: a store with a "
          "model and no\n    reader is a CANDIDATE, not a capability. (1) is the upper bound (2) "
          "could reach without new formats.")

    print("\nWHY EACH CLI IS NOT IN (2), one line each — no cell left blank, and the three cases "
          "are\ndifferent answers rather than one word repeated:")
    owners = {"kimi-code": "kimi", "hermes-request-dumps": "hermes"}
    for cli in sorted(set(SUPPORTED_CLIS) - set(can_report)):
        row = results.get(cli, {})
        seconds = [name for name, owner in owners.items()
                   if owner == cli and results.get(name, {}).get("files_with_a_model")]
        if row.get("files_with_a_model"):
            why = (f"its OWN store has one ({row['files_with_a_model']} of {row['files']} "
                   f"files) — {row['no_reader']}")
        elif seconds:
            why = (f"its DECLARED store carries none in {row.get('files', 0)} files; "
                   f"{', '.join(seconds)} has one, and FORMATS does not read that store")
        else:
            why = f"no model-shaped key at ANY depth in {row.get('files', 0)} files — a real never"
        print(f"   {cli:<12} {why}")

    print("\nValues seen, per CLI:")
    for cli in sorted(results):
        if results[cli]["values"]:
            print(f"   {cli:<12} {list(results[cli]['values'])[:5]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
