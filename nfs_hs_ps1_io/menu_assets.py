"""Blender import and export for frontend art, text and bitmap fonts."""

import hashlib
import json
import os
import struct
import tempfile
import uuid
from pathlib import Path

import bpy
import numpy as np
from bpy.props import (BoolProperty, CollectionProperty, EnumProperty, IntProperty,
                       IntVectorProperty, PointerProperty, StringProperty)
from bpy.types import Operator, Panel, PropertyGroup, UIList
from bpy_extras.io_utils import ExportHelper, ImportHelper

from . import menu_formats as formats
from . import menu_layout
from .viv_workflow import bigf_directory


_banks = []
_HD_KINDS = {"HD_BACKGROUND", "HD_CORNER", "HD_TV", "HD_GARAGE_TV", "HD_TITLE_FONT"}
_CONTROL_ESCAPES = {code: f"\\u{code:04x}" for code in range(0x7F, 0xA0)}
# The Blender file browser only applies glob entries that begin with an asterisk.
_MENU_FILE_FILTER = ";".join((
    "*ZZZFE.VIV", "*.PFN",
    *(f"*{stem}.{language}" for stem in ("ZTEXT", "ZPTEXT")
      for language in ("ENG", "FRE", "GER", "ITA", "SPA", "SWE")),
    "*ZPAUSE??.PSH", "*ZSHOW.PSH", "*ZHUD.PSH", "*ZBAR.PSH", "*ZLOAD?.PSH", "*ZLICENSE.PSH", "*ZLDIC.PSH",
    "*ZMAIN[0-5].PSH",
))
_GROUPS = (
    ("ALL", "All Images", "", 0),
    ("BACKGROUND", "Background", "", 1),
    ("TILES", "Background Tiles", "", 2),
    ("ANIMATIONS", "Button Animations", "", 3),
    ("WARNINGS", "Warnings", "", 4),
    ("CONTROLS", "Controller Icons", "", 5),
    ("SERIES", "Sprite Series", "", 6),
    ("SPRITES", "Other Sprites", "", 7),
)


def _show(context, editor, data):
    if bpy.app.background or context.window is None:
        return
    window_id = context.window.as_pointer()
    area_id = context.area.as_pointer() if context.area is not None else None
    name = data.name

    def open_editor():
        # A file browser or search popup can still reference the original editor
        # until its operator callback returns.
        manager = bpy.context.window_manager
        if manager is None:
            return
        window = next((item for item in manager.windows if item.as_pointer() == window_id), None)
        if window is None or window.screen is None:
            return
        areas = [area for area in window.screen.areas
                 if area.type not in {"FILE_BROWSER", "TOPBAR", "STATUSBAR"}]
        area = next((item for item in areas if item.as_pointer() == area_id), None)
        if area is None:
            area = max(areas, key=lambda item: (item.type == editor, item.width * item.height), default=None)
        collection = bpy.data.images if editor == "IMAGE_EDITOR" else bpy.data.texts
        asset = collection.get(name)
        if area is None or asset is None:
            return
        if area.type != editor:
            area.type = editor
        space = area.spaces.active
        if editor == "IMAGE_EDITOR":
            space.image = asset
        else:
            space.text = asset
        area.tag_redraw()

    bpy.app.timers.register(open_editor)


def _set_pixels(image, rgba):
    image.pixels.foreach_set(np.ascontiguousarray(rgba[::-1]).ravel())
    image.update()
    image.pack()


def _read_pixels(image):
    width, height = image.size
    result = np.empty(width * height * 4, dtype=np.float32)
    image.pixels.foreach_get(result)
    return result.reshape(height, width, 4)[::-1]


def _make_image(name, rgba, source, kind, **metadata):
    height, width = rgba.shape[:2]
    image = bpy.data.images.new(name, width, height, alpha=True)
    image.use_fake_user = True
    image["nfs_ui_source"] = str(source)
    image["nfs_ui_kind"] = kind
    for key, value in metadata.items():
        image["nfs_ui_" + key] = value
    _set_pixels(image, rgba)
    return image


def _make_table(name, title, rows):
    table = bpy.data.texts.new(name)
    table.use_fake_user = True
    lines = (json.dumps(row, ensure_ascii=False).translate(_CONTROL_ESCAPES) for row in rows)
    table.write("# " + title + "\n" + "\n".join(lines) + "\n")
    return table


def _rows(table, fields):
    rows = []
    for line in table.lines:
        body = line.body.strip()
        if not body or body.startswith("#"):
            continue
        row = json.loads(body)
        if not isinstance(row, list) or len(row) != fields:
            raise ValueError(f"{table.name}: expected {fields} fields in row {len(rows) + 1}")
        rows.append(row)
    return rows


def _font_threshold(source):
    return 8 if source.stem.casefold() == "zfont" else 4


def _import_font(source, data):
    font = formats.font_directory(data)
    rgba = formats.font_pixels(formats.read_font_pixels(data, font), _font_threshold(source))
    image = _make_image(source.name, rgba, source, "FONT")
    rows = [(code, chr(code) if code < 256 and chr(code).isprintable() else "", u, v, w, h, advance, x, y)
            for code, w, h, u, v, advance, x, y in font[-1]]
    table = _make_table(source.name + " Glyphs", "Code, glyph, U, V, width, height, advance, X offset, Y offset", rows)
    table["nfs_ui_kind"] = "GLYPHS"
    table["nfs_ui_atlas"] = image
    image["nfs_ui_glyphs"] = table
    return image


def _import_words(source, data):
    rows = [(index, x, y, string) for index, (x, y, string) in enumerate(formats.word_directory(data))]
    table = _make_table(source.name, "ID, X, Y, text. Keep the IDs and any formatting codes.", rows)
    table["nfs_ui_kind"] = "WORDS"
    table["nfs_ui_source"] = str(source)
    return table


def _render_background(images, indices, mirror_axis, bank):
    if bank.lower() == "zsti.psh":
        sprite = next(image for image in images if image.get("nfs_ui_index") == 0)
        return menu_layout.compose_trophy_info_background(_read_pixels(sprite)), {}
    tiles = []
    for image in images:
        index = image.get("nfs_ui_index")
        if index in indices:
            cx, cy = image.nfs_ui_pivot
            tiles.append((index, -cx, -cy, _read_pixels(image)))
    tiles.sort(key=lambda tile: tile[0])
    if menu_layout.garage_tv_tile_count(bank):
        return menu_layout.compose_garage_tv(tiles), {}
    if bank.lower() == "zpctrl.psh":
        # ScaleShapeExtended doubles each tile's width around its screen origin.
        tiles = [(index, x, y, np.repeat(rgba, 2, axis=1)) for index, x, y, rgba in tiles]
        # The foreground submits the last two tiles first, so they draw over the background.
        pixels, _ = menu_layout.compose_background(sorted(tiles, key=lambda tile: (tile[0] < 22, tile[0])), 0)
        return pixels, {}
    if bank.lower() == "zcarsb.psh":
        # The second player draws the same panel 105 pixels lower.
        lower = [(index, x, y + menu_layout.SPLIT_CAR_OFFSET, rgba) for index, x, y, rgba in tiles]
        pixels, _ = menu_layout.compose_background(lower + tiles, 0)
        return pixels, {}
    return menu_layout.compose_background(tiles, mirror_axis)


def _crop(pixels, rect):
    x, y, w, h = rect
    return pixels[y:y + h, x:x + w]


def _pixel_hash(pixels):
    normalized = np.rint(np.clip(pixels, 0, 1) * 255).astype(np.uint8)
    return hashlib.sha256(normalized.tobytes()).hexdigest()


def _remember_background(image, pixels, rectangles):
    image["nfs_ui_rectangles"] = {str(index): rect for index, rect in rectangles.items()}
    image["nfs_ui_tile_hashes"] = {str(index): _pixel_hash(_crop(pixels, rect))
                                 for index, rect in rectangles.items()}


def _background_edits(background, images):
    if background is None or not background.get("nfs_ui_rectangles"):
        return {}
    _same_size(background, menu_layout.WIDTH, menu_layout.HEIGHT)
    pixels = _read_pixels(background)
    old_hashes = background["nfs_ui_tile_hashes"]
    sprites = {image["nfs_ui_index"]: image for image in images if image["nfs_ui_kind"] == "SPRITE"}
    changed = {}
    for key, rect in background["nfs_ui_rectangles"].items():
        crop = _crop(pixels, rect)
        digest = _pixel_hash(crop)
        if digest == old_hashes[key]:
            continue
        image = sprites.get(int(key))
        if image is None:
            raise ValueError(f"Background tile {key} is missing")
        current = _pixel_hash(_read_pixels(image))
        if current != old_hashes[key] and current != digest:
            raise ValueError(f"Tile {key} and the background both changed. Apply one edit at a time.")
        changed[int(key)] = crop
    return changed


def _add_to_catalog(catalog, image, group, title):
    item = catalog.nfs_ui_items.add()
    item.name = title
    item.image = image
    item.group = group
    image["nfs_ui_catalog"] = catalog


def _import_sprites(source, member, data, tv_sample=None):
    stock, sprites = formats.psh_directory(data)
    if not sprites:
        raise ValueError("This PSH contains no sprites")
    decoded = [sprite.decode(data) for sprite in sprites]
    shadow = formats.shadow_image(data[stock:])
    bank = uuid.uuid4().hex
    label = member or source.name
    images = []
    for sprite, rgba in zip(sprites, decoded):
        image = _make_image(f"{label} {sprite.index:03d} {sprite.tag}", rgba, source, "SPRITE",
                            bank=bank, member=member, index=sprite.index, tag=sprite.tag)
        image.nfs_ui_pivot = struct.unpack_from("<hh", data, sprite.start + 8)
        images.append(image)
    if shadow is not None:
        images.append(_make_image(f"{label} shad HD", shadow, source, "SHADOW", bank=bank, member=member))
    layout = menu_layout.background_layout(label, len(sprites))
    indices = ()
    if layout is not None:
        indices, mirror_axis = layout
        pixels, rectangles = _render_background(images, indices, mirror_axis, label)
        garage_tv = menu_layout.garage_tv_tile_count(label) != 0
        title = "TV Picture" if garage_tv else "Background"
        background = _make_image(f"{label} — {title}", pixels, source, "BACKGROUND", bank=bank, member=member)
        _remember_background(background, _read_pixels(background), rectangles)
        catalog = background
        _add_to_catalog(catalog, background, "BACKGROUND", f"Assembled {title}")
        images.insert(0, background)
    else:
        catalog = images[0]
    if tv_sample is not None and layout is not None:
        _, screens = formats.psh_directory(tv_sample)
        if len(screens) == 16:
            tiles = []
            for screen in screens:
                cx, cy = struct.unpack_from("<hh", tv_sample, screen.start + 8)
                tiles.append((screen.index, -cx, -cy, screen.decode(tv_sample)))
            tv_pixels, _ = menu_layout.compose_background(tiles, 0)
            preview = np.where(pixels[..., 3:4] > 0, pixels, tv_pixels)
            sample = _make_image(f"{label} — TV Preview", preview, source, "BACKGROUND_SAMPLE", bank=bank, member=member)
            _add_to_catalog(catalog, sample, "BACKGROUND", "Background with TV Screens (Sample)")
    sprite_images = images[1:] if layout is not None else images
    for image, (group, title) in zip(sprite_images, menu_layout.sprite_labels(label, [sprite.tag for sprite in sprites], indices)):
        _add_to_catalog(catalog, image, group, title)
    if shadow is not None:
        _add_to_catalog(catalog, images[-1], "SPRITES", "Showroom HD Shadow")
    if layout is not None:
        catalog.nfs_ui_group = "BACKGROUND"
    return images


def _member(data, name):
    for member, offset, size, record in bigf_directory(data):
        if member == name:
            return data[offset:offset + size], offset, size, record
    raise ValueError(f"{name} is missing from this VIV")


def _replace_member(archive, offset, size, record, payload):
    result = bytearray(archive)
    if len(payload) > size:
        offset = (len(result) + 7) & ~7
        result.extend(bytes(offset - len(result)))
        result.extend(payload)
        struct.pack_into(">I", result, 4, len(result))
    else:
        result[offset:offset + len(payload)] = payload
    struct.pack_into(">II", result, record, offset, len(payload))
    return bytes(result)


def _same_size(image, width, height):
    if tuple(image.size) != (width, height):
        raise ValueError(f"{image.name}: this asset requires {width} × {height} pixels")


def _export_sprites(data, images):
    size, sprites = formats.psh_directory(data)
    original_trailer = data[size:]
    trailer = original_trailer
    edited = {}
    background = next((image for image in images if image["nfs_ui_kind"] == "BACKGROUND"), None)
    background_edits = _background_edits(background, images)
    for image in images:
        if image["nfs_ui_kind"] in {"BACKGROUND", "BACKGROUND_SAMPLE"} | _HD_KINDS:
            continue
        if image["nfs_ui_kind"] == "SHADOW":
            original = formats.shadow_image(original_trailer)
            if original is None:
                raise ValueError("The source PSH has no HD shadow")
            width, height = image.size
            if not 0 < width <= 1024 or not 0 < height <= 1024:
                raise ValueError("The HD shadow must fit within 1024 × 1024")
            alpha = np.rint(np.clip(_read_pixels(image)[..., 3], 0, 1) * 255).astype(np.uint8)
            extra = original_trailer[12 + original.shape[0] * original.shape[1]:]
            trailer = formats.SHADOW_MAGIC + struct.pack("<HH", width, height) + alpha.tobytes() + extra
            continue
        index = image["nfs_ui_index"]
        if not 0 <= index < len(sprites) or sprites[index].tag != image["nfs_ui_tag"]:
            raise ValueError(f"{image.name}: sprite does not match the source PSH")
        sprite = sprites[index]
        _same_size(image, sprite.width, sprite.height)
        pixels = background_edits[index] if index in background_edits else _read_pixels(image)
        block = sprite.encode(data, pixels, tuple(image.nfs_ui_pivot))
        if block != data[sprite.start:sprite.end]:
            edited[index] = block
    return formats.rebuild_psh(data, size, sprites, edited, trailer)


def _export_asset(asset, archive_output):
    kind = asset["nfs_ui_kind"]
    if kind in _HD_KINDS:
        width, height = asset.size
        catalog = asset.get("nfs_ui_catalog")
        _check_hd_size(kind, width, height, catalog.size if catalog is not None else None)
        pixels = _read_pixels(asset)
        if kind == "HD_TV" and width % menu_layout.WIDTH == 0:
            scale = width // menu_layout.WIDTH
            pixels = _crop(pixels, tuple(value * scale for value in menu_layout.TV_RECT))
        height, width = pixels.shape[:2]
        encoded = np.rint(np.clip(pixels, 0, 1) * 255).astype(np.uint8)
        magic = {"HD_BACKGROUND": b"NFS4HBG1", "HD_CORNER": b"NFS4HUI1", "HD_TV": b"NFS4HTV1",
                 "HD_GARAGE_TV": b"NFS4HTV1", "HD_TITLE_FONT": b"NFS4HFT1"}[kind]
        return magic + struct.pack("<HH", width, height) + encoded.tobytes()
    source = Path(asset["nfs_ui_source"])
    data = source.read_bytes()
    if kind == "WORDS":
        rows = _rows(asset, 4)
        if any(row[0] != index for index, row in enumerate(rows)):
            raise ValueError("Keep the original menu string IDs in order")
        return formats.edit_words(data, [row[1:] for row in rows])
    if kind == "FONT":
        font = formats.font_directory(data)
        _same_size(asset, *font[:2])
        rows = _rows(asset["nfs_ui_glyphs"], 9)
        glyphs = [(code, w, h, u, v, advance, x, y) for code, _, u, v, w, h, advance, x, y in rows]
        return formats.edit_font(data, font, _read_pixels(asset), glyphs, _font_threshold(source))
    images = [image for image in bpy.data.images if image.get("nfs_ui_bank") == asset["nfs_ui_bank"]]
    member = asset["nfs_ui_member"]
    if not member:
        return _export_sprites(data, images)
    stock, offset, size, record = _member(data, member)
    payload = _export_sprites(stock, images)
    if not archive_output:
        return payload
    if payload == stock:
        return data
    return _replace_member(data, offset, size, record, payload)


def _write_atomic(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
        except OSError:
            stream.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _bank_choices(_operator, _context):
    return _banks


class NFS_OT_MenuBank(Operator):
    bl_idname = "nfs.menu_bank"
    bl_label = "Choose Menu Texture Bank"
    bl_property = "member"

    filepath: StringProperty(options={"HIDDEN"})
    member: EnumProperty(name="Texture Bank", items=_bank_choices)

    def invoke(self, context, _event):
        context.window_manager.invoke_search_popup(self)
        return {"FINISHED"}

    def execute(self, context):
        try:
            source = Path(self.filepath).resolve()
            archive = source.read_bytes()
            data, *_ = _member(archive, self.member)
            tv_sample = None
            if self.member.lower() in menu_layout.MAIN_BANKS:
                tv_entry = next(((offset, size) for name, offset, size, _ in bigf_directory(archive)
                                 if name.lower() == "zyvid00.psh"), None)
                if tv_entry is not None:
                    offset, size = tv_entry
                    tv_sample = archive[offset:offset + size]
            images = _import_sprites(source, self.member, data, tv_sample)
            _show(context, "IMAGE_EDITOR", images[0])
        except (OSError, ValueError, IndexError, struct.error) as error:
            self.report({"ERROR"}, str(error))
            return {"CANCELLED"}
        self.report({"INFO"}, f"Imported {self.member}")
        return {"FINISHED"}


class NFS_OT_ImportMenuAssets(Operator, ImportHelper):
    bl_idname = "import_scene.nfs_menu_assets"
    bl_label = "NFS High Stakes PS1 Menu and Fonts"

    filter_glob: StringProperty(
        default=_MENU_FILE_FILTER,
        options={"HIDDEN", "SKIP_SAVE"},
    )
    use_filter: BoolProperty(default=True, options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        try:
            source = Path(self.filepath).resolve()
            ext = source.suffix.lower()
            data = source.read_bytes()
            if ext == ".viv":
                banks = [(name, name, "") for name, _, _, _ in bigf_directory(data)
                         if name.lower().endswith(".psh")]
                if not banks:
                    raise ValueError(f"{source.name} has no PSH texture banks. Select ZZZFE.VIV from DATA.")
                _banks[:] = sorted(banks, key=lambda bank: bank[0].lower())
                return bpy.ops.nfs.menu_bank("INVOKE_DEFAULT", filepath=str(source))
            if ext == ".pfn":
                _show(context, "IMAGE_EDITOR", _import_font(source, data))
            elif ext == ".psh":
                images = _import_sprites(source, "", data)
                _show(context, "IMAGE_EDITOR", images[0])
                self.report({"INFO"}, f"Imported {len(images)} images from {source.name}")
            elif source.stem.lower() in {"ztext", "zptext"}:
                _show(context, "TEXT_EDITOR", _import_words(source, data))
            else:
                raise ValueError("Choose a menu VIV, PSH, PFN or ZTEXT/ZPTEXT language file")
        except (OSError, ValueError, IndexError, struct.error) as error:
            self.report({"ERROR"}, str(error))
            return {"CANCELLED"}
        return {"FINISHED"}


def _current_asset(context):
    space = context.space_data
    if space is not None and space.type == "IMAGE_EDITOR":
        return space.image
    if space is not None and space.type == "TEXT_EDITOR":
        return space.text
    return None


class NFS_OT_ExportMenuAssets(Operator, ExportHelper):
    bl_idname = "export_scene.nfs_menu_assets"
    bl_label = "Export NFS Menu Asset"
    check_extension = False

    asset_name: StringProperty(options={"HIDDEN"})
    asset_kind: StringProperty(options={"HIDDEN"})
    output: EnumProperty(
        name="Output",
        items=[("VIV", "Full VIV", "Replace this bank in a copy of the complete archive"),
               ("PSH", "Loose PSH", "Save only this texture bank")],
    )

    def _asset(self):
        collection = bpy.data.texts if self.asset_kind == "WORDS" else bpy.data.images
        return collection.get(self.asset_name)

    def _output_name(self, asset):
        source = Path(asset["nfs_ui_source"])
        if asset["nfs_ui_kind"] == "HD_TITLE_FONT":
            return "ZTITLE.HFT"
        if asset["nfs_ui_kind"] == "HD_CORNER":
            return "ZPERM030.HUI"
        if asset["nfs_ui_kind"] in {"HD_BACKGROUND", "HD_TV", "HD_GARAGE_TV"}:
            bank = asset["nfs_ui_member"] or source.name
            suffix = ".HBG" if asset["nfs_ui_kind"] == "HD_BACKGROUND" else ".HTV"
            return Path(bank).stem.upper() + suffix
        if self.output == "PSH" and asset.get("nfs_ui_member"):
            return Path(asset["nfs_ui_member"]).name
        return source.name

    def invoke(self, context, event):
        active = _current_asset(context)
        if active is not None and active.get("nfs_ui_kind") == "GLYPHS":
            active = active.get("nfs_ui_atlas")
        if active is None or not active.get("nfs_ui_source"):
            self.report({"ERROR"}, "Open an imported image or text table in its editor first")
            return {"CANCELLED"}
        self.asset_name = active.name
        self.asset_kind = active["nfs_ui_kind"]
        source = Path(active["nfs_ui_source"])
        self.filepath = str(source.parent / self._output_name(active))
        return super().invoke(context, event)

    def check(self, _context):
        asset = self._asset()
        if asset is None:
            return False
        name = self._output_name(asset)
        path = Path(self.filepath)
        if path.suffix.casefold() == Path(name).suffix.casefold():
            return False
        self.filepath = str(path.with_name(name))
        return True

    def draw(self, _context):
        asset = self._asset()
        if asset is not None and asset.get("nfs_ui_member") and asset["nfs_ui_kind"] not in _HD_KINDS:
            self.layout.label(text=asset["nfs_ui_member"])
            self.layout.prop(self, "output")

    def execute(self, _context):
        asset = self._asset()
        if asset is None:
            self.report({"ERROR"}, "The imported menu asset is no longer available")
            return {"CANCELLED"}
        try:
            path = Path(self.filepath).resolve()
            required_suffix = Path(self._output_name(asset)).suffix
            if path.suffix.casefold() != required_suffix.casefold():
                raise ValueError(f"Use the {required_suffix} extension")
            if asset["nfs_ui_kind"] in _HD_KINDS and path.name.casefold() != self._output_name(asset).casefold():
                raise ValueError(f"Use {self._output_name(asset)} for this menu asset")
            data = _export_asset(asset, self.output == "VIV")
            source = Path(asset["nfs_ui_source"])
            if path.exists() and path.read_bytes() == data:
                self.report({"INFO"}, f"{path.name} already matches the export")
                return {"FINISHED"}
            if path == source:
                backup = path.with_name(path.name + ".bak")
                if not backup.exists():
                    with backup.open("xb") as stream:
                        stream.write(source.read_bytes())
            _write_atomic(path, data)
        except (OSError, ValueError, KeyError, IndexError, TypeError, struct.error) as error:
            self.report({"ERROR"}, str(error))
            return {"CANCELLED"}
        self.report({"INFO"}, f"Exported {path.name}")
        return {"FINISHED"}


def _check_hd_size(kind, width, height, base_size=None):
    if kind == "HD_GARAGE_TV":
        if base_size is None:
            raise ValueError("Reimport the car texture bank to enable HD artwork")
        base_width, base_height = base_size
        sizes = [(base_width * scale, base_height * scale) for scale in (2, 3, 4)]
        if (width, height) not in sizes:
            options = ", ".join(f"{w} × {h}" for w, h in sizes)
            raise ValueError(f"Use one of these sizes for this TV picture: {options}")
        return
    if kind == "HD_TITLE_FONT":
        if not (512 <= width <= 2048 and width % 256 == 0 and height * 2 == width):
            raise ValueError("Use a 2× to 8× integer upscale of the 256 × 128 title atlas")
        return
    if kind == "HD_CORNER":
        if not (12 < width <= 512 and width == height):
            raise ValueError("Use a square HD corner image between 13 × 13 and 512 × 512 pixels")
        return
    if kind == "HD_TV":
        _, _, tv_width, tv_height = menu_layout.TV_RECT
        sizes = {(w * scale, h * scale) for scale in (2, 3, 4)
                 for w, h in ((tv_width, tv_height), (menu_layout.WIDTH, menu_layout.HEIGHT))}
        if (width, height) not in sizes:
            raise ValueError("Use a 2×, 3× or 4× upscale of the 512 × 256 canvas or the 320 × 168 TV area")
    elif width not in (1024, 1536, 2048) or width != height * 2:
        raise ValueError("Use a 1024 × 512, 1536 × 768 or 2048 × 1024 menu background")


def _replace_hd_image(context, destination, rgba, kind):
    height, width = rgba.shape[:2]
    catalog = destination.get("nfs_ui_catalog")
    if catalog is None:
        raise ValueError("Reimport the texture bank to enable HD artwork")
    _check_hd_size(kind, width, height, catalog.size)
    image = next((item.image for item in catalog.nfs_ui_items if item.image and
                  item.image.get("nfs_ui_kind") == kind), None)
    if image is None:
        title = {"HD_BACKGROUND": "HD Background", "HD_CORNER": "HD Corner (030 crnr)", "HD_TV": "HD TV Picture", "HD_GARAGE_TV": "HD TV Picture"}[kind]
        image = _make_image(f"{catalog.name} — {title}", rgba, catalog["nfs_ui_source"], kind,
                            member=catalog["nfs_ui_member"], bank=catalog["nfs_ui_bank"])
        _add_to_catalog(catalog, image, "SPRITES" if kind == "HD_CORNER" else "BACKGROUND", title)
    else:
        if tuple(image.size) != (width, height):
            image.scale(width, height)
        _set_pixels(image, rgba)
    _show(context, "IMAGE_EDITOR", image)


def _supports_garage_tv(image):
    bank = image.get("nfs_ui_member") or Path(image["nfs_ui_source"]).name
    return bool(menu_layout.garage_tv_tile_count(bank))


def _supports_hd_background(image):
    bank = (image.get("nfs_ui_member") or Path(image["nfs_ui_source"]).name).lower()
    return (bank in menu_layout.MAIN_BANKS or bank in menu_layout.USER_BANKS or
            bank in {"ztrack.psh", "zrec.psh", "ztourn.psh", "zinfo.psh", "zcars.psh", "ztrophy.psh",
                     "zsti.psh", "zcarsb.psh", "zaudio.psh", "zdsply.psh", "zpctrl.psh", "ztrnstd.psh", "ztrnst1.psh",
                     "ztitle.psh"})


class NFS_OT_ReplaceMenuImage(Operator, ImportHelper):
    bl_idname = "nfs.replace_menu_image"
    bl_label = "Replace Artwork from File"

    image_name: StringProperty(options={"HIDDEN"})
    filter_glob: StringProperty(default="*.png;*.tga;*.bmp;*.jpg;*.jpeg", options={"HIDDEN"})

    def execute(self, context):
        destination = bpy.data.images.get(self.image_name)
        if destination is None:
            self.report({"ERROR"}, "The imported image is no longer available")
            return {"CANCELLED"}
        replacement = None
        try:
            kind = destination["nfs_ui_kind"]
            replacement = bpy.data.images.load(self.filepath, check_existing=False)
            width, height = replacement.size
            bank = destination.get("nfs_ui_member") or Path(destination["nfs_ui_source"]).name
            hd_kind = kind if kind in _HD_KINDS else None
            if (width, height) != tuple(destination.size):
                if kind == "FONT" and bank.casefold() == "ztitle.pfn":
                    hd_kind = "HD_TITLE_FONT"
                elif kind == "BACKGROUND" and _supports_garage_tv(destination):
                    hd_kind = "HD_GARAGE_TV"
                elif kind == "BACKGROUND" and _supports_hd_background(destination):
                    hd_kind = "HD_BACKGROUND"
                elif kind == "BACKGROUND" and bank.lower() in menu_layout.TV_BANKS:
                    hd_kind = "HD_TV"
                elif (kind == "SPRITE" and bank.lower() == "zperm.psh"
                      and destination.get("nfs_ui_index") == 30 and destination.get("nfs_ui_tag") == "crnr"):
                    hd_kind = "HD_CORNER"
            if hd_kind == "HD_TITLE_FONT":
                _check_hd_size(hd_kind, width, height)
                source = destination["nfs_ui_source"]
                image = destination
                if kind != hd_kind:
                    image = _make_image("ZTITLE — HD Atlas", _read_pixels(replacement), source, hd_kind)
                else:
                    if tuple(image.size) != (width, height):
                        image.scale(width, height)
                    _set_pixels(image, _read_pixels(replacement))
                _show(context, "IMAGE_EDITOR", image)
                return {"FINISHED"}
            if hd_kind:
                _replace_hd_image(context, destination, _read_pixels(replacement), hd_kind)
                return {"FINISHED"}
            if kind == "BACKGROUND_SAMPLE" or (kind == "BACKGROUND" and not destination.get("nfs_ui_rectangles")):
                raise ValueError("This background is a preview. Edit the individual background tiles.")
            if kind == "SHADOW":
                if not 0 < width <= 1024 or not 0 < height <= 1024:
                    raise ValueError("The HD shadow must fit within 1024 × 1024")
                if tuple(destination.size) != (width, height):
                    destination.scale(width, height)
            else:
                _same_size(replacement, *destination.size)
            _set_pixels(destination, _read_pixels(replacement))
        except (OSError, RuntimeError, ValueError) as error:
            self.report({"ERROR"}, str(error))
            return {"CANCELLED"}
        finally:
            if replacement is not None:
                bpy.data.images.remove(replacement)
        return {"FINISHED"}


class NFS_OT_MenuEditor(Operator):
    bl_idname = "nfs.menu_editor"
    bl_label = "Switch Atlas / Glyph Metrics"

    def execute(self, context):
        asset = _current_asset(context)
        if context.space_data.type == "IMAGE_EDITOR":
            _show(context, "TEXT_EDITOR", asset["nfs_ui_glyphs"])
        else:
            _show(context, "IMAGE_EDITOR", asset["nfs_ui_atlas"])
        return {"FINISHED"}


class NFSMenuImageItem(PropertyGroup):
    image: PointerProperty(type=bpy.types.Image)
    group: StringProperty()


def _catalog_groups(catalog, _context):
    present = {item.group for item in catalog.nfs_ui_items if item.image is not None}
    return [entry for entry in _GROUPS if entry[0] == "ALL" or entry[0] in present]


def _select_catalog_image(catalog, context):
    space = context.space_data
    index = catalog.nfs_ui_selection
    if space is not None and space.type == "IMAGE_EDITOR" and index < len(catalog.nfs_ui_items):
        image = catalog.nfs_ui_items[index].image
        if image is not None:
            space.image = image


class NFS_UL_BankImages(UIList):
    def draw_item(self, _context, layout, _data, item, _icon, _active_data, _active_property, _index):
        if item.image is not None:
            layout.label(text=item.name, icon="IMAGE_DATA")

    def filter_items(self, _context, data, property_name):
        items = getattr(data, property_name)
        group = data.nfs_ui_group
        matches = self.filter_name.casefold()
        flags = [self.bitflag_filter_item if item.image is not None
                 and (group == "ALL" or item.group == group)
                 and matches in item.name.casefold() else 0 for item in items]
        return flags, []


class NFS_OT_UpdateMenuBackground(Operator):
    bl_idname = "nfs.update_menu_background"
    bl_label = "Update Menu Background"

    background: StringProperty(options={"HIDDEN"})
    apply_to_tiles: BoolProperty(options={"HIDDEN"})

    def execute(self, _context):
        background = bpy.data.images.get(self.background)
        if background is None:
            return {"CANCELLED"}
        images = [item.image for item in background.nfs_ui_items if item.image is not None]
        label = background["nfs_ui_member"] or Path(background["nfs_ui_source"]).name
        indices = tuple(image["nfs_ui_index"] for image in images if image["nfs_ui_kind"] == "SPRITE")
        layout = menu_layout.background_layout(label, max(indices, default=-1) + 1)
        if layout is None or any(index not in indices for index in layout[0]):
            self.report({"ERROR"}, "One or more background tiles are missing")
            return {"CANCELLED"}
        try:
            changes = _background_edits(background, images)
            if changes and not self.apply_to_tiles:
                raise ValueError("Apply Background to Tiles before refreshing")
            for image in images:
                if image.get("nfs_ui_index") in changes:
                    _set_pixels(image, changes[image["nfs_ui_index"]])
            pixels, rectangles = _render_background(images, *layout, label)
            _set_pixels(background, pixels)
            _remember_background(background, _read_pixels(background), rectangles)
        except ValueError as error:
            self.report({"ERROR"}, str(error))
            return {"CANCELLED"}
        return {"FINISHED"}


class NFS_PT_MenuImage(Panel):
    bl_space_type = "IMAGE_EDITOR"
    bl_region_type = "UI"
    bl_category = "NFS4"
    bl_label = "Menu and Fonts"

    @classmethod
    def poll(cls, context):
        image = context.space_data.image
        return image is not None and bool(image.get("nfs_ui_kind"))

    def draw(self, context):
        image = context.space_data.image
        kind = image["nfs_ui_kind"]
        catalog = image.get("nfs_ui_catalog")
        if catalog is not None:
            self.layout.prop(catalog, "nfs_ui_group")
            self.layout.template_list(NFS_UL_BankImages.__name__, "", catalog, "nfs_ui_items",
                                      catalog, "nfs_ui_selection", rows=7)
        if (kind not in {"BACKGROUND", "BACKGROUND_SAMPLE"} or image.get("nfs_ui_rectangles")
                or (kind == "BACKGROUND" and (_supports_hd_background(image) or _supports_garage_tv(image)))):
            self.layout.operator(NFS_OT_ReplaceMenuImage.bl_idname).image_name = image.name
        if kind == "SPRITE":
            self.layout.prop(image, "nfs_ui_pivot")
        elif kind == "FONT":
            self.layout.operator(NFS_OT_MenuEditor.bl_idname, text="Edit Glyph Metrics")
        elif kind == "BACKGROUND":
            if image.get("nfs_ui_rectangles"):
                apply = self.layout.operator(NFS_OT_UpdateMenuBackground.bl_idname, text="Apply Background to Tiles")
                apply.background = image.name
                apply.apply_to_tiles = True
            elif not (_supports_hd_background(image) or _supports_garage_tv(image)):
                self.layout.label(text="Preview. Edit the background tiles.")
            self.layout.operator(NFS_OT_UpdateMenuBackground.bl_idname, text="Refresh from Tiles").background = image.name
        elif kind == "BACKGROUND_SAMPLE":
            self.layout.label(text="TV artwork comes from zyVid00.psh.")
        label = {"HD_BACKGROUND": "Export HD Background (.HBG)", "HD_CORNER": "Export HD Corner (.HUI)",
                 "HD_TV": "Export HD TV Picture (.HTV)", "HD_GARAGE_TV": "Export HD TV Picture (.HTV)",
                 "HD_TITLE_FONT": "Export HD Title Font (.HFT)"}
        self.layout.operator(NFS_OT_ExportMenuAssets.bl_idname, text=label.get(kind, "Export NFS Menu Asset"))


class NFS_PT_MenuText(Panel):
    bl_space_type = "TEXT_EDITOR"
    bl_region_type = "UI"
    bl_category = "NFS4"
    bl_label = "Menu and Fonts"

    @classmethod
    def poll(cls, context):
        table = context.space_data.text
        return table is not None and bool(table.get("nfs_ui_kind"))

    def draw(self, context):
        if context.space_data.text["nfs_ui_kind"] == "GLYPHS":
            self.layout.operator(NFS_OT_MenuEditor.bl_idname, text="View Font Atlas")
        self.layout.operator(NFS_OT_ExportMenuAssets.bl_idname)


def _import_menu(self, _context):
    self.layout.operator(NFS_OT_ImportMenuAssets.bl_idname, text="NFS High Stakes PS1 Menu and Fonts")


_CLASSES = (NFSMenuImageItem, NFS_UL_BankImages, NFS_OT_MenuBank, NFS_OT_ImportMenuAssets,
            NFS_OT_ExportMenuAssets, NFS_OT_ReplaceMenuImage, NFS_OT_MenuEditor,
            NFS_OT_UpdateMenuBackground, NFS_PT_MenuImage, NFS_PT_MenuText)


def register():
    for cls in _CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.Image.nfs_ui_pivot = IntVectorProperty(name="Sprite Origin X/Y", size=2, min=-32768, max=32767)
    bpy.types.Image.nfs_ui_items = CollectionProperty(type=NFSMenuImageItem)
    bpy.types.Image.nfs_ui_group = EnumProperty(name="Group", items=_catalog_groups)
    bpy.types.Image.nfs_ui_selection = IntProperty(min=0, update=_select_catalog_image)
    bpy.types.TOPBAR_MT_file_import.append(_import_menu)


def unregister():
    bpy.types.TOPBAR_MT_file_import.remove(_import_menu)
    del bpy.types.Image.nfs_ui_selection
    del bpy.types.Image.nfs_ui_group
    del bpy.types.Image.nfs_ui_items
    del bpy.types.Image.nfs_ui_pivot
    for cls in reversed(_CLASSES):
        bpy.utils.unregister_class(cls)
