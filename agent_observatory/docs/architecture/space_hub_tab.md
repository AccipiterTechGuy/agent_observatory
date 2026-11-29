# The Space Hub tab

How `/space-hub` decides what to show, how the Start button works, and where to look when it
misbehaves. The observatory is the public GPL program. Space Hub is a paid add-on in the gitignored
`space_hub/` folder, and may be absent.

## The boundary

```
  Browser
     |
     | GET /space-hub, POST /space-hub/start
     v
+------------------------------------+
| Agent Observatory  :8131           |
|                                    |
|  api/space_hub.py      routes      |
|  runtime/space_hub.py  discovery   |
|  templates/space_hub.html          |
|  static/observatory_art/           |
|    space_hub_ship.webp             |
+---+----------+----------+----------+
    |          |          |
    | file     | process  | HTTP on loopback
    | check    | spawn    | /health and /
    v          v          v
+------------------------------------+
| Space Hub add-on  space_hub/       |
|                                    |
|  Spaceship HUD.dc.html  marker     |
|  bin/hubctl             CLI door   |
|  bridge  127.0.0.1:8787 serves HUD |
+------------------------------------+
```

The observatory never imports add-on code. It only checks one file, spawns one process and makes
HTTP requests. That process boundary is what keeps the add-on outside the GPL, so see
`space_hub/LICENSING.md` before changing the wiring.

The ship image is the one piece of add-on art the main repo carries, so the tab can show it to
everyone. All other art stays in the add-on.

## What GET /space-hub shows

```
            GET /space-hub
                  |
                  v
       marker file on disk? ---- no ----> "absent" page
                  |                       (ship, link to website)
                 yes
                  |
                  v
       bridge answers as ours? -- no ---> "offline" page
                  |                       (ship, Start button)
                 yes
                  |
                  v
         302 to the HUD on :8787
```

"Answers as ours" means `/health` returns exactly `{"ok": true}` and `/` returns this install's HUD
file byte for byte. Another program on port 8787 therefore does not count.

## What the Start button does

```
  Browser                     Observatory                       Add-on
     |                             |                               |
     | click Start                 |                               |
     | page shows "starting"       |                               |
     |---- POST /space-hub/start ->|                               |
     |                             |---- spawn start command ----->|
     |                             |                               | bridge
     |                             |<--- poll every 0.25s, up to --| starts
     |                             |     8 seconds                 |
     |                             |                               |
     |    answered in time:        |                               |
     |<--- 302 /space-hub ---------|  GET then redirects to the HUD
     |                             |
     |    no answer in time, or the spawn failed:
     |<--- 200 page with error ----|  page shows "failed"
```

The form is a normal HTML post, so it works without JavaScript. The script only draws the
"starting" state while the browser waits. The `absent` page has no form and no Start script.

## Page states

Every page without the HUD is the same ship stage. `data-state` on `<main id="hub-stage">` selects
the look:

| State      | Set by             | Ship               | Shows                                |
|------------|--------------------|--------------------|--------------------------------------|
| `offline`  | server, by default | dim, slow light    | Start button                         |
| `starting` | script, on submit  | lights stern to bow | waiting message, disabled button    |
| `failed`   | server, on error   | dim, no light      | error box, Try again, command        |
| `absent`   | server, no add-on  | dim, slow light    | formation names, website link        |

## Mac, Windows and Linux

`bin/hubctl` is an `sh` script that runs `python3 -m engines.common.hubctl`. Windows cannot exec an
`sh` script (WinError 193), so `runtime/space_hub.py` picks the launch per OS:

| OS            | Spawned process                                 | Working directory | Command shown after a failed start                            |
|---------------|-------------------------------------------------|-------------------|---------------------------------------------------------------|
| Linux, macOS  | `space_hub/bin/hubctl serve start`              | suite root        | `space_hub/bin/hubctl serve start`                            |
| Windows       | `<python> -m engines.common.hubctl serve start` | `space_hub/`      | `cd space_hub; python -m engines.common.hubctl serve start`   |

Keep all OS decisions in `space_hub_start_spawn()` and `space_hub_start_command()`. The page itself
is plain HTML, CSS and script, with no OS-specific code.

## Debugging

| Symptom                                  | Check                                                                                                     |
|------------------------------------------|-----------------------------------------------------------------------------------------------------------|
| Absent page, but the add-on is installed | Does `space_hub/Spaceship HUD.dc.html` exist? That file alone decides.                                     |
| Need to see the absent page              | Move that file aside and reload, then move it back. It is checked on every request, so no restart.        |
| Offline page, but the bridge is running  | Run `space_hub/bin/hubctl serve status`. Something else may hold port 8787, or the HUD file may differ.    |
| "did not answer within 8 seconds"        | Run the shown command in a terminal to see the error. The bridge log is `space_hub/runs/hud-bridge-8787.out`. |
| "Automatic start failed: ..."            | The process never started. The text is the OS error. It is also in the observatory log.                    |
| Page looks wrong while the bridge is up  | The tab redirects to the HUD, so stop the bridge to see this page: `space_hub/bin/hubctl serve stop`.      |
| Ship image missing                       | Open `/static/observatory_art/space_hub_ship.webp` directly.                                               |

The Start button discards the spawned process's output, so the terminal command is the way to see
its error text. That is why the page shows the command only in the `failed` state: until a start
has failed, the button does the same job.

Tests: `tests/test_space_hub_connector.py` and `tests/test_space_hub_bridge_probe.py`.
