# Vendored third-party assets — shell lab 3D viewer

These files are bundled (no CDN, no npm) so the head shell lab works offline /
loopback-only, matching the convention in `agent_observatory/static/vendor/`.

| File | Library | Version | License | Upstream |
|------|---------|---------|---------|----------|
| `three.min.js`   | three.js                    | r128 | MIT | https://github.com/mrdoob/three.js |
| `GLTFLoader.js`  | three.js `examples/js/loaders` | r128 | MIT | https://github.com/mrdoob/three.js/blob/r128/examples/js/loaders/GLTFLoader.js |

`LICENSE.three.js` is the verbatim MIT licence from the r128 tag. MIT requires that
"the above copyright notice **and this permission notice**" be included, so a
comment header alone is not enough — the full text has to travel with the files.

## Provenance

Both files are byte-identical to upstream r128, verified by SHA-256:

```
9274bbcec8d96168626c732b5d31c775aa8cfb7eaa0599bec0c175908a2c1ce2  three.min.js   (as vendored)
5c15967ba830918a9caea6338712c994c354bccd4edc4569bde411c3ec06a3e6  GLTFLoader.js  (as fetched upstream)
```

The revision was confirmed three ways: the minified bundle sets `THREE.REVISION`
via `const e="128"`, the byte-identical hashes above match the r128 tag, and the
`( function () { … } )()` wrapper is the auto-generated `examples/js` UMD build,
which upstream removed after r147.

**`GLTFLoader.js` no longer matches that hash**, because a licence header was added
here. Upstream ships `examples/js` files with no per-file header at all — the
licence lives only in the repo-root LICENSE — so the header is clearly marked as
added by this repository rather than presented as upstream text. `three.min.js` is
untouched; it already carries its own upstream banner.

Keep the copyright range as **2010-2021**: that is what upstream's own r128 banner
says, and modernising it would misstate the release.
