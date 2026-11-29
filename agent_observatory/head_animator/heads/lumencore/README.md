# LumenCore — talking head

Drop the meshes in this folder:
- `model.glb` — main talking head (mouth half-open)
- `sleeping.glb` — sleeping / **long_idle** mesh (optional; avatar falls back to motion if absent)

Settings live in `head.json`. Load `model.glb` into the avatar via Settings → Load model.
State names use the observatory's words (`long_idle`, not `sleeping`) — see `head.json`.
