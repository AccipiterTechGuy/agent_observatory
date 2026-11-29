# The GCF tab (Gamecraft Foundry)

How `/gcf` decides what to show, and where to look when it misbehaves. The observatory is the
public GPL program. Gamecraft Foundry is a separate add-on in the gitignored `gamecraft_foundry/`
folder, and may be absent. The tab is short on purpose: `GCF`, with the full name as its tooltip.

## The boundary

```
  Browser
     |
     | GET /gcf
     v
+----------------------------------------+
| Agent Observatory  :8131               |
|                                        |
|  api/gamecraft_foundry.py      route   |
|  runtime/gamecraft_foundry.py  finds it|
|  templates/gamecraft_foundry.html      |
|  templates/_navbar.html        the tab |
+---+----------------------+-------------+
    |                      |
    | file check           | HTTP on loopback
    | (one marker file)    | /health and the display page
    v                      v
+----------------------------------------+
| Gamecraft Foundry add-on               |
|   gamecraft_foundry/                   |
|                                        |
|  Gamecraft Foundry.dc.html   marker    |
|  foundryctl.py               CLI door  |
|  bridge  127.0.0.1:8099   serves pages |
+----------------------------------------+
```

The observatory never imports add-on code, never writes into the add-on's folder and, unlike the
Space Hub tab, never starts a process: it checks one file and makes two HTTP requests. The page
carries no add-on art.

## What GET /gcf shows

```
               GET /gcf
                  |
                  v
       marker file on disk? ---- no ----> "absent" page
                  |                       "Gamecraft Foundry is coming soon."
                 yes
                  |
                  v
       bridge answers as ours? -- no ---> "offline" page
                  |                       the command that starts it, Try again
                 yes
                  |
                  v
     302 to the Foundry's HOME page
     http://127.0.0.1:8099/home.html
```

"Answers as ours" is the same identity test as the Space Hub tab: `GET /health` returns exactly
`{"ok": true}` AND the bridge serves this install's `Gamecraft Foundry.dc.html` byte for byte.
Anything else on port 8099 is not the Foundry, and nobody is sent to it.

Every decision is made on each request. Dropping the add-on's folder in, or taking it out, needs no
restart; the tab's `data-gcf-installed` attribute follows the disk too.

## Page states

| `data-state` | When                          | The page says                                        |
|--------------|-------------------------------|------------------------------------------------------|
| `absent`     | no marker file                | coming soon, a thank-you, "nothing is broken"        |
| `offline`    | marker file, bridge not ours  | installed, not running; the start command; Try again |
| (redirect)   | marker file, bridge is ours   | nothing: the browser goes to the Foundry             |

The `absent` page never shows the bridge's address or a command: nothing on it can start, or point
at, an add-on that is not on the disk.

## Mac, Windows and Linux

The page is plain HTML and CSS, with no script of its own and no OS-specific code. The one OS
decision is the command text, in `gamecraft_foundry_start_command()`:

| OS            | Command shown on the offline page                      |
|---------------|--------------------------------------------------------|
| Linux, macOS  | `python3 gamecraft_foundry/foundryctl.py serve start`  |
| Windows       | `python gamecraft_foundry\foundryctl.py serve start`   |

Both are typed from the Agent Observatory directory.

## Debugging

| Symptom                                       | Check                                                                                   |
|-----------------------------------------------|-----------------------------------------------------------------------------------------|
| "Coming soon", but the add-on is installed    | Does `gamecraft_foundry/Gamecraft Foundry.dc.html` exist? That file alone decides.      |
| Need to see the coming-soon page              | Move that file aside and reload, then move it back. It is checked on every request.     |
| Offline page, but the Foundry is running      | `python3 gamecraft_foundry/foundryctl.py serve status`. Is it on port 8099?             |
| Offline page, the bridge is on 8099           | Open `http://127.0.0.1:8099/health`: it must be exactly `{"ok": true}`.                 |
| Still offline                                 | The bridge serves another copy's display page (a second checkout): start THIS one.     |
| The tab is missing on one page                | That page must include `templates/_navbar.html` (`tests/test_navbar_partial.py`).       |
| The tab opens the Foundry, the page is wanted | Stop the bridge: `python3 gamecraft_foundry/foundryctl.py serve stop`.                  |

Tests: `tests/test_gamecraft_foundry_tab.py` (states, redirect, the probe, the boundary) and
`tests/test_navbar_partial.py` (the tab on every page).
