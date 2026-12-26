# The Möbius logo

A person and a robot drawing each other: `logo.svg` is the original, everything else is made from it.

| File | What it is |
|---|---|
| `logo.svg` | The full logo, transparent background |
| `export.py` | Writes the app's images from `logo.svg` |
| `drawing/` | The scripts that draw `logo.svg` and the white notification symbol |

## Change it

Install what the scripts need, ideally in a virtual environment:

```bash
pip install cairosvg numpy opencv-python-headless pillow scipy shapely
```

- **Edit `logo.svg` in a vector editor**, then run `python assets/logo/export.py`. It rewrites `moebius.png`,
  `apple-touch-icon.png`, `icons/icon-192.png`, `icons/icon-512.png` and `icons/mark-512.png` in
  `frontend/public/`.
- **Change the drawing itself**, such as a colour in `drawing/draw.py`: run `python assets/logo/drawing/draw.py`,
  then the export. This replaces `logo.svg`, including any edits made to it by hand, and rewrites
  `icons/notification-badge.svg` and `.png`.

The notification symbol is one flat white shape shown at about 24 pixels, so it is drawn with a simpler robot
arm and without fine lines. It is made from the drawing, not from `logo.svg`.

## How it is drawn

The canvas is 2000 × 2000. The sleeve, forearm, pencil and stylus are written out as shapes in `draw.py`. The two
hands are traced from a picture: `reference.png` holds its shading and `regions.png` numbers its parts, and
`hands.py` turns those into flat shapes. `behind.py` adds what shows behind the robot's thumb and index,
`bend.py` rounds the back of the human hand, `simple.py` thins the arm for the notification symbol and
`badge.py` turns that into one white shape.
