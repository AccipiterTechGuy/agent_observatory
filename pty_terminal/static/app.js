/*
 * pty_terminal renderer.
 *   - Left: live session list (polls /api/sessions).
 *   - Right: a real xterm.js terminal wired to /ws/{id} (raw PTY bytes both ways).
 *   - Full ANSI / alt-screen / scrollback fidelity — no tmux-capture truncation.
 *
 * Wiring: REST via /api/sessions* (proxied to ptyd); stream via WS /ws/{id}.
 * Control frames to the daemon are JSON text: {t:'i',d} input, {t:'r',cols,rows} resize.
 * Raw keystrokes from xterm go as binary frames (fast path).
 */
const $ = (s) => document.querySelector(s);
const enc = new TextEncoder();

let term, fit, ws = null;
let activeId = null;
let sessions = [];
let lastCols = 0, lastRows = 0;   // only resend {t:'r'} when the fitted size actually changes

function initTerm() {
  term = new Terminal({
    fontFamily: 'ui-monospace, "JetBrains Mono", Menlo, Consolas, monospace',
    fontSize: 13, cursorBlink: true, scrollback: 5000,
    theme: { background: '#0b0e14', foreground: '#cdd6f4', cursor: '#7aa2f7' },
  });
  fit = new FitAddon.FitAddon();
  term.loadAddon(fit);
  term.open($('#term'));
  fit.fit();
  // Raw keystrokes -> PTY (binary fast path).
  term.onData((d) => { if (ws && ws.readyState === 1) ws.send(enc.encode(d)); });
  window.addEventListener('resize', doFit);
}

// guard fit(): never fit a hidden/zero-size container (FitAddon throws / sends a bogus 1x1
// resize that corrupts a live TUI — same guard as agent_observatory's pty_grid.js safeFit());
// only send the resize control frame when cols/rows actually changed, so a reattach or a
// no-op viewport resize doesn't thrash the PTY with redundant SIGWINCHs.
function doFit() {
  if (!fit) return;
  const box = $('#term');
  if (!box || box.offsetParent === null || box.clientWidth < 5 || box.clientHeight < 5) return;
  try { fit.fit(); } catch (e) { return; }
  if (ws && ws.readyState === 1 && activeId && (term.cols !== lastCols || term.rows !== lastRows)) {
    lastCols = term.cols; lastRows = term.rows;
    ws.send(JSON.stringify({ t: 'r', cols: term.cols, rows: term.rows }));
  }
}

async function refresh() {
  try {
    const r = await fetch('/api/sessions');
    sessions = (await r.json()).sessions || [];
  } catch (e) { sessions = []; }
  renderList();
  const h = await fetch('/api/health').then(r => r.json()).catch(() => null);
  if (h) $('#cap').textContent = `${h.live}/${h.max} live` + (h.detach ? ' · detach' : '');
  // Auto-attach: a #<id> hash wins, else the first live session.
  if (!activeId) {
    const hashId = location.hash.replace('#', '');
    const target = sessions.find(s => s.id === hashId && s.alive)
                 || sessions.find(s => s.alive);
    if (target) attach(target.id);
  }
}

function renderList() {
  const list = $('#list');
  if (!sessions.length) { list.innerHTML = '<div class="empty">no sessions<br>spawn one ↑</div>'; return; }
  list.innerHTML = '';
  for (const s of sessions) {
    const el = document.createElement('div');
    el.className = 'sess' + (s.id === activeId ? ' active' : '');
    const argv = (s.argv || []).join(' ');
    el.innerHTML =
      `<div class="top"><span class="name">${esc(s.label)}</span>
        <span class="dot ${s.alive ? 'alive' : 'dead'}"></span></div>
       <div class="meta">${esc(argv)} · pid ${s.pid ?? '—'}${s.alive ? '' : ' · exit ' + s.exit_code}</div>`;
    el.onclick = () => attach(s.id);
    list.appendChild(el);
  }
}

function esc(s) { return String(s ?? '').replace(/[&<>]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' }[c])); }

function attach(id) {
  if (activeId === id && ws && ws.readyState === 1) return;
  if (ws) { try { ws.close(); } catch (e) {} ws = null; }
  activeId = id;
  const s = sessions.find(x => x.id === id);
  $('#title').textContent = s ? `${s.label}  ·  ${(s.argv || []).join(' ')}` : id;
  $('#status').textContent = 'connecting…';
  term.reset();
  lastCols = 0; lastRows = 0;   // new attach target — force doFit() to resize this session
  renderList();

  ws = new WebSocket(`ws://${location.host}/ws/${id}`);
  ws.binaryType = 'arraybuffer';
  ws.onopen = () => { $('#status').textContent = 'live'; doFit(); term.focus(); };
  ws.onmessage = (ev) => {
    if (typeof ev.data === 'string') {
      try {
        const m = JSON.parse(ev.data);
        if (m.type === 'exit') $('#status').textContent = `exited (${m.exit_code})`;
        else if (m.type === 'error') $('#status').textContent = 'error: ' + m.error;
      } catch (e) { term.write(ev.data); }
    } else {
      term.write(new Uint8Array(ev.data));
    }
  };
  ws.onclose = () => { if (activeId === id) $('#status').textContent = 'disconnected'; };
}

async function spawn(cmd, cwd) {
  const body = { argv: cmd, cols: term.cols || 80, rows: term.rows || 24 };
  if (cwd) body.cwd = cwd;
  const r = await fetch('/api/sessions', {
    method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(body),
  });
  const j = await r.json();
  if (!r.ok) { alert('spawn failed: ' + (j.error || r.status)); return; }
  await refresh();
  attach(j.id);
}

async function killActive() {
  if (!activeId) return;
  await fetch(`/api/sessions/${activeId}`, { method: 'DELETE' });
  setTimeout(refresh, 300);
}

function sendLine() {
  const box = $('#sendbox');
  if (ws && ws.readyState === 1) ws.send(enc.encode(box.value + '\n'));
  box.value = ''; term.focus();
}

function wire() {
  document.querySelectorAll('#spawn button[data-cmd]').forEach(b =>
    b.onclick = () => spawn(b.dataset.cmd, ($('#customcwd').value || '').trim() || null));
  $('#customcmd').addEventListener('keydown', e => {
    if (e.key === 'Enter' && e.target.value.trim())
      { spawn(e.target.value.trim(), ($('#customcwd').value || '').trim() || null); e.target.value = ''; }
  });
  $('#btn-kill').onclick = killActive;
  $('#btn-esc').onclick = () => { if (ws && ws.readyState === 1) ws.send(enc.encode('\x1b')); term.focus(); };
  $('#sendbtn').onclick = sendLine;
  $('#sendbox').addEventListener('keydown', e => { if (e.key === 'Enter') sendLine(); });
}

initTerm();
wire();
refresh();
setInterval(refresh, 2000);
