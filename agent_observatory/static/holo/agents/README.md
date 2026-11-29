# Legacy provider photos

These provider folders are rollback/final-fallback still-photo assets only. They are not
the active assignment or runtime-resolution model.

Active media lives below `static/holo/library/<set-id>/` and is referenced by
`gallery_store/data/gallery_manifest.json` schema v2. Each set has exactly these ordered
slots:

```text
thinking working waiting idle long_idle finished exited
```

Every slot has an independent `photo` and optional `video`; the resolved photo is always
the poster and fallback. Target-to-set assignments are manifest references, so one set can
be reused by multiple targets without copying it into provider folders.

