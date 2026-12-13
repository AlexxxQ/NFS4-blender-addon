"""Screen-space layouts used by the PS1 frontend's static backgrounds."""

import re
from collections import Counter

import numpy as np


WIDTH, HEIGHT = 512, 256
MAIN_BANKS = frozenset(f"zmain{language}.psh" for language in range(6))
TV_BANKS = frozenset(f"zyvid{picture:02d}.psh" for picture in range(31))
TV_RECT = (163, 42, 320, 168)
USER_BANKS = frozenset(f"zuser{language}.psh" for language in range(6))
SPLIT_CAR_OFFSET = 105

# DrawBackgroundImage(start, count, shapes, flip_axis) in frontend/common.
_BACKGROUNDS = {
    "zcars": (0, 28, 150),
    "zcarsb": (0, 12, 0),
    "zaudio": (6, 32, 0),
    "zdsply": (11, 32, 0),
    "zpctrl": (10, 14, 0),
    "ztrack": (0, 28, 150),
    "zinfo": (0, 33, 0),
    "ztourn": (0, 34, 0),
    "ztrophy": (0, 24, 0),
    "zsti": (0, 1, 0),
    "zrec": (11, 27, 0),
    "ztrnstd": (10, 29, 0),
    "ztrnst1": (10, 29, 0),
    "ztrnst3": (10, 29, 0),
}

# Ten animation frames per menu item, in the order used by femenudefs.cpp.
_MAIN_BUTTONS = (
    "One Player", "Two Player", "Trophy Room", "Options", "Single Race", "Hot Pursuit",
    "Tournament", "Special Event", "Solo", "Duel", "Full Grid", "Beginner", "Intermediate",
    "Expert", "Pink Slips", "Select", "Discard", "Continue", "Memory Card", "User",
    "Credits", "Test Drive",
)


def garage_tv_tile_count(bank):
    match = re.fullmatch(r"zz[a-z0-9]{4}([12])\.psh", bank.lower())
    if match is None:
        return 0
    return 10 if match[1] == "1" else 5


def background_layout(bank, sprite_count):
    stem = bank.lower().removesuffix(".psh")
    garage_tiles = garage_tv_tile_count(bank)
    if garage_tiles:
        layout = (0, garage_tiles, 0)
    elif bank.lower() in MAIN_BANKS:
        layout = (2, 28, 0)
    elif bank.lower() in USER_BANKS:
        layout = (0, 32, 0)
    elif bank.lower() in TV_BANKS:
        layout = (0, 16, 0)  # InitTV places these tiles by their PSH origins.
    elif stem == "ztitle" or re.fullmatch(r"zttl[0-5]", stem):
        layout = (0, 1, 0)  # DoTitleScreen draws its single full-screen texture.
    else:
        layout = _BACKGROUNDS.get(stem)
    if layout is None:
        return None
    start, count, axis = layout
    return (range(start, start + count), axis) if start + count <= sprite_count else None


def sprite_labels(bank, tags, background_indices):
    counts = Counter(tags)
    is_main = bank.lower() in MAIN_BANKS
    for index, tag in enumerate(tags):
        label = f"{index:03d} · {tag or 'Unnamed'}"
        if index in background_indices:
            yield "TILES", label
        elif is_main and 30 <= index < 250:
            button, frame = divmod(index - 30, 10)
            yield "ANIMATIONS", f"{_MAIN_BUTTONS[button]} / {frame + 1:02d} · {label}"
        elif is_main and 250 <= index <= 266:
            yield "WARNINGS", label
        elif bank.lower() == "zperm.psh" and 12 <= index <= 29:
            yield "CONTROLS", label
        else:
            yield ("SERIES" if counts[tag] > 1 else "SPRITES"), label


def compose_background(tiles, mirror_axis):
    """Return the composite and a map of crop rectangles when it can be split."""
    canvas = np.zeros((HEIGHT, WIDTH, 4), dtype=np.float32)
    coordinates = {}
    coverage = np.zeros((HEIGHT, WIDTH), dtype=bool)
    editable = not mirror_axis
    for index, x, y, rgba in tiles:
        h, w = rgba.shape[:2]
        if x < 0 or y < 0 or x + w > WIDTH or y + h > HEIGHT:
            editable = False
            continue
        area = coverage[y:y + h, x:x + w]
        if area.any():
            editable = False
        area[:] = True
        coordinates[index] = (x, y, w, h)

    if editable:
        for index, x, y, rgba in tiles:
            _, _, w, h = coordinates[index]
            canvas[y:y + h, x:x + w] = rgba
        return canvas, coordinates

    # Menu primitives on the same ordering-table entry draw in reverse order.
    for _, x, y, rgba in reversed(tiles):
        h = rgba.shape[0]
        if mirror_axis:
            reflected_y = 2 * mirror_axis - (y + h) + 1
            fade_top = max(0, 1 - abs(mirror_axis - reflected_y + 1) / 64)
            fade_bottom = max(0, 1 - abs(mirror_axis - (reflected_y + h) + 1) / 64)
            intensity = fade_top + (fade_bottom - fade_top) * (np.arange(h) + .5) / h
            reflected = rgba[::-1].copy()
            reflected[..., :3] *= intensity[:, None, None]
            _draw_tile(canvas, x, reflected_y, reflected)
        _draw_tile(canvas, x, y, rgba)
    return canvas, {}


def compose_garage_tv(tiles):
    left = min(x for _, x, _, _ in tiles)
    top = min(y for _, _, y, _ in tiles)
    right = max(x + pixels.shape[1] for _, x, _, pixels in tiles)
    bottom = max(y + pixels.shape[0] for _, _, y, pixels in tiles)
    canvas = np.zeros((bottom - top, right - left, 4), dtype=np.float32)
    # The ordering table draws tiles in reverse submission order.
    for _, x, y, pixels in reversed(tiles):
        _draw_tile(canvas, x - left, y - top, pixels)
    return canvas


def compose_trophy_info_background(banner):
    """Assemble the Trophy Info stripes with the gold trophy tint."""
    canvas = np.zeros((HEIGHT, WIDTH, 4), dtype=np.float32)
    canvas[..., 3] = 1
    stripe = banner.copy()
    stripe[..., :3] *= np.array([68, 62, 0], dtype=np.float32) / 128
    for indices in (range(1, 30), range(34, 63)):
        for index in indices:
            if index % 3:
                _draw_tile(canvas, 41 + index * 2, 0, stripe)
    return canvas


def _draw_tile(canvas, x, y, pixels):
    height, width = pixels.shape[:2]
    left, top = max(x, 0), max(y, 0)
    canvas_height, canvas_width = canvas.shape[:2]
    right, bottom = min(x + width, canvas_width), min(y + height, canvas_height)
    if left >= right or top >= bottom:
        return
    clipped = pixels[top - y:bottom - y, left - x:right - x]
    region = canvas[top:bottom, left:right]
    visible = clipped[..., 3] > 0
    region[visible, :3] = clipped[visible, :3]
    region[visible, 3] = 1
