#!/usr/bin/env python3
"""Dissect a design-platform __bundler export into readable source.

The live shell (lumencore_avatar.html) is an EXPORTED BUNDLE: three JSON blobs
(`__bundler/manifest`, `__bundler/ext_resources`, `__bundler/template`) plus a
runtime that, at mount, decodes every manifest asset (base64 + optional gzip)
into blob: URLs, substitutes each asset UUID into the template HTML string, and
replaceWith()s the document — reconstructing the original demo app. Every product
behaviour we ship is a monkey-patch fighting that reconstruction.

This tool does the reconstruction OFFLINE so we can read what actually mounts:
  - manifest  -> extracted/assets/<uuid>.<ext>   (one file per asset, decoded)
  - template  -> extracted/template.html         (de-JSON'd, UUID refs kept as-is)
  - a MANIFEST.md index naming each asset by sniffed type/first bytes.

Usage: extract_bundle.py <bundle.html> <out_dir>
"""
import sys, os, re, json, base64, gzip

def extract_blob(html, kind):
    """Pull the JSON textContent of <script type="__bundler/<kind>">...</script>."""
    m = re.search(r'<script type="__bundler/%s">(.*?)</script>' % re.escape(kind),
                  html, re.DOTALL)
    if not m:
        raise SystemExit("missing __bundler/%s block" % kind)
    return json.loads(m.group(1))

EXT_BY_MIME = {
    "application/javascript": "js", "text/javascript": "js",
    "text/css": "css", "text/html": "html", "application/json": "json",
    "font/woff2": "woff2", "font/woff": "woff", "font/ttf": "ttf",
    "image/png": "png", "image/jpeg": "jpg", "image/svg+xml": "svg",
    "image/webp": "webp", "model/gltf-binary": "glb",
}

def sniff(name, mime, data):
    """Best-effort one-line description of a decoded asset."""
    head = data[:4]
    if head[:4] == b"glTF": return "GLB 3D model"
    if head[:2] == b"\x89P": return "PNG image"
    if head[:4] == b"wOF2": return "woff2 font"
    if mime.startswith("application/javascript") or mime == "text/javascript":
        txt = data[:2000].decode("utf-8", "replace")
        if "React.createElement" in txt or "react.production" in txt or "__SECRET_INTERNALS" in txt:
            return "React runtime (react/react-dom)"
        if "@babel" in txt or "Babel" in txt or "transformScriptTags" in txt:
            return "Babel standalone"
        if "THREE" in txt or "WebGLRenderer" in txt or "three" in txt.lower():
            return "three.js"
        return "JavaScript module (%d bytes)" % len(data)
    return "%s (%d bytes)" % (mime, len(data))

def main():
    bundle, out = sys.argv[1], sys.argv[2]
    html = open(bundle, encoding="utf-8").read()
    manifest = extract_blob(html, "manifest")
    ext_resources = extract_blob(html, "ext_resources")
    template = extract_blob(html, "template")

    assets_dir = os.path.join(out, "assets")
    os.makedirs(assets_dir, exist_ok=True)

    index = []
    for uuid, entry in manifest.items():
        raw = base64.b64decode(entry["data"])
        if entry.get("compressed"):
            raw = gzip.decompress(raw)
        mime = entry.get("mime", "application/octet-stream")
        ext = EXT_BY_MIME.get(mime, "bin")
        path = os.path.join(assets_dir, "%s.%s" % (uuid, ext))
        with open(path, "wb") as f:
            f.write(raw)
        index.append((uuid, mime, len(raw), sniff(uuid, mime, raw), os.path.basename(path)))

    # De-JSON'd template — this is the actual HTML the bundler mounts. UUID refs
    # (asset ids) are left in place so they can be grep-matched to assets/.
    with open(os.path.join(out, "template.html"), "w", encoding="utf-8") as f:
        f.write(template)

    with open(os.path.join(out, "ext_resources.json"), "w", encoding="utf-8") as f:
        json.dump(ext_resources, f, indent=2)

    with open(os.path.join(out, "MANIFEST.md"), "w", encoding="utf-8") as f:
        f.write("# Extracted bundle assets\n\n")
        f.write("Source: `%s`\n\n" % os.path.relpath(bundle, out))
        f.write("`ext_resources`: %s (empty => template refers to asset UUIDs directly)\n\n"
                % ("empty" if not ext_resources else "%d entries" % len(ext_resources)))
        f.write("| uuid | mime | bytes | what |\n|---|---|---|---|\n")
        for uuid, mime, n, what, fn in sorted(index, key=lambda r: -r[2]):
            f.write("| `%s` | %s | %s | %s |\n" % (uuid[:8], mime, f"{n:,}", what))

    print("assets: %d" % len(index))
    print("template.html: %d bytes" % len(template))
    for uuid, mime, n, what, fn in sorted(index, key=lambda r: -r[2]):
        print("  %-9s %10s  %-24s %s" % (uuid[:8], f"{n:,}", mime, what))

if __name__ == "__main__":
    main()
