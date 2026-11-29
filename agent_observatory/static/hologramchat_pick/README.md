# HologramChat pick pictures

The two pictures in the pop-up that the **HologramChat** nav tab (and the Settings
"Open HologramChat" button) opens: *Heads* or *Station*. Drawn by
`static/hologramchat_tab.js`; shown at 54 px and 80×60 px, stored at 2× for sharp screens.
Each is about 2 KB, so the pop-up costs next to nothing to load.

| File | Size | Made from |
|---|---|---|
| `heads.webp` | 96×96 | `head_animator/heads/lumencore/preview.png` (a Blender render of the real LumenCore mesh, mouth closed), cropped square on black, resized |
| `station.webp` | 160×120 | a screenshot of the Station window, cropped to `(905, 0, 1655, 560)`, resized |

To remake them (Pillow):

```python
from PIL import Image
im = Image.open("head_animator/heads/lumencore/preview.png").convert("RGBA")
l, t, r, b = im.getchannel("A").getbbox()
side = int((b - t) * 1.04); cx, cy = (l + r) // 2, (t + b) // 2
x0, y0 = cx - side // 2, cy - side // 2
icon = Image.new("RGBA", (side, side), (0, 0, 0, 255))
icon.alpha_composite(im.crop((x0, y0, x0 + side, y0 + side)))
icon.convert("RGB").resize((96, 96), Image.LANCZOS) \
    .save("static/hologramchat_pick/heads.webp", "WEBP", quality=80, method=6)
Image.open("station_screenshot.jpg").convert("RGB") \
    .crop((905, 0, 1655, 560)).resize((160, 120), Image.LANCZOS) \
    .save("static/hologramchat_pick/station.webp", "WEBP", quality=72, method=6)
```
