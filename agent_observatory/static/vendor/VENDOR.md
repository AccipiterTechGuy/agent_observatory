# Vendored third-party assets

These files are bundled (no CDN, no npm) so the UI works offline / loopback-only.

| File | Library | Version | License | Upstream |
|------|---------|---------|---------|----------|
| `xterm.js`   | xterm.js              | 5.5.0  | MIT | https://github.com/xtermjs/xterm.js |
| `xterm.css`  | xterm.js (styles)     | 5.5.0  | MIT | https://github.com/xtermjs/xterm.js |
| `addon-fit.js` | @xterm/addon-fit    | 0.10.0 | MIT | https://github.com/xtermjs/xterm.js/tree/master/addons/addon-fit |
| `marked.min.js` | marked             | 14.0.0 | MIT | https://github.com/markedjs/marked |

xterm.js and its addons are MIT-licensed; the MIT terms permit redistribution
with attribution. This file is that attribution.

marked is MIT-licensed. It is used ONLY as a client-side markdown-to-HTML renderer
on the Research page; the page neutralizes untrusted HTML/links itself (see
`static/research.js`), since marked does not sanitize output.
