"""BIGF VIV vehicle import/export helpers for the NFS HS PS1 add-on."""

import json
import os
import struct
from collections import Counter
import tempfile

import bpy
import numpy as np
from bpy.types import Operator
from bpy.props import StringProperty, EnumProperty, BoolProperty, IntProperty
from bpy_extras.io_utils import ImportHelper, ExportHelper, axis_conversion

from . import import_nfshs_ps1_models as geo_import
from . import export_nfshs_ps1_models as geo_export


def default_geo_matrix():
    return axis_conversion(from_forward='Z', from_up='Y', to_forward='-Y', to_up='Z').to_4x4()


def bigf_directory(data):
    if len(data) < 16 or data[:4] != b"BIGF":
        raise ValueError("Unsupported VIV archive (expected BIGF)")
    count = struct.unpack_from(">I", data, 8)[0]
    table_end = struct.unpack_from(">I", data, 12)[0]
    if count > 10000 or table_end < 16 or table_end > len(data):
        raise ValueError("Invalid BIGF directory")
    pos = 16
    for _ in range(count):
        if pos + 8 > table_end:
            raise ValueError("Truncated BIGF directory")
        offset, size = struct.unpack_from(">II", data, pos)
        end = data.find(b"\0", pos + 8, table_end)
        if end < 0:
            raise ValueError("Invalid BIGF filename")
        name = data[pos + 8:end].decode("ascii", "replace")
        if offset + size > len(data):
            raise ValueError("BIGF member extends past archive")
        yield name, offset, size, pos
        pos = end + 1


def read_bigf(path):
    with open(path, "rb") as stream:
        data = stream.read()
    return data, [(name, data[offset:offset + size]) for name, offset, size, _ in bigf_directory(data)]


def write_bigf(entries):
    directory_size = sum(9 + len(name.encode("ascii", "replace")) for name, _ in entries)
    data_offset = 16 + directory_size
    table, payloads, offset = bytearray(), [], data_offset
    for name, payload in entries:
        encoded = name.encode("ascii", "replace")[:255]
        table += struct.pack(">II", offset, len(payload)) + encoded + b"\0"
        payloads.append(payload)
        offset += len(payload)
    return b"BIGF" + struct.pack(">III", offset, len(entries), data_offset) + table + b"".join(payloads)


# GEO material IDs shared by the vehicle renderer. Only the first overlay
# represents the active lamp. Other entries (including sirens) stay untouched.
REAR_LAMPS = (
    (24, 30, "rear_brake_v_offset", "Brake lights"),
    (25, 31, "side_brake_v_offset", "Secondary brake lights"),
    (28, 34, "rear_signal_v_offset", "Rear turn signal"),
)


def _rear_pairs(geo):
    if len(geo) < 588:
        return
    for base, lit, prop, label in REAR_LAMPS:
        pos = 57 * 4 + base * 12
        delta, u, v = struct.unpack_from("<hBb", geo, pos)
        if base + delta == lit:
            yield base, lit, prop, label, pos, v


def _lamp_settings(materials, geo, images):
    for base, lit, prop, label, pos, v in _rear_pairs(geo):
        image = images.get(base)
        if base not in materials or image is None:
            continue
        scale = max(2, image.size[1] // 256)
        yield prop, label, base, lit, scale, v * scale


def _bind_rear_lamps(geo, slots, colors, heights, overrides):
    data = bytearray(geo)
    for base, lit, prop, label, pos, v in _rear_pairs(geo):
        slot = slots[base]
        if slot >= 6 or slot not in heights or slots[lit] not in (slot, 255):
            continue
        slots[lit], colors[lit] = slot, colors[base]
        if prop not in overrides:
            continue
        scale = heights[slot] // 256
        pixels = overrides[prop]
        if pixels % scale or not -128 * scale <= pixels <= 127 * scale:
            raise ValueError("%s V offset must be a multiple of %d px from %d to %d for this atlas."
                             % (label, scale, -128 * scale, 127 * scale))
        data[pos + 3] = (pixels // scale) & 255
    return bytes(data)


def _add_lamp_previews(coll, geo):
    # These are unused slots, not duplicate geometry. Keep the off material on the faces.
    materials = _collection_materials(coll)
    for base, lit, prop, label, pos, v in _rear_pairs(geo):
        source = materials.get(base)
        if source is None or lit in materials or _atlas_texture_node(source) is None:
            continue
        targets = [obj.data for obj in coll.objects if obj.type == 'MESH'
                   and source.name in obj.data.materials
                   and any(obj.data.materials[p.material_index] == source for p in obj.data.polygons)
                   and not any(m and m.get("nfs_lamp_preview") == base for m in obj.data.materials)]
        if not targets:
            continue
        preview = source.copy()
        preview.name = str(lit)
        preview["nfs_lamp_preview"] = base
        node = _atlas_texture_node(preview)
        tree = preview.node_tree
        uv = tree.nodes.new("ShaderNodeTexCoord")
        shift = tree.nodes.new("ShaderNodeVectorMath")
        shift.operation = 'ADD'
        shift.name = "NFS lamp offset"
        shift.label = label + " ON"
        shift.inputs[1].default_value = (geo[pos + 2] / 256, -v / 256, 0)
        uv.location = (node.location.x - 460, node.location.y)
        shift.location = (node.location.x - 230, node.location.y)
        tree.links.new(uv.outputs["UV"], shift.inputs[0])
        tree.links.new(shift.outputs[0], node.inputs["Vector"])
        for mesh in targets:
            if preview.name not in mesh.materials:
                mesh.materials.append(preview)


def _image_png_payload(image):
    """Encode a Blender image as PNG bytes without changing its saved path."""
    old_path = image.filepath_raw
    old_format = image.file_format
    with tempfile.TemporaryDirectory(prefix="nfshs_hd_texture_") as temp:
        path = os.path.join(temp, "atlas.png")
        try:
            image.filepath_raw = path
            image.file_format = "PNG"
            image.save()
            with open(path, "rb") as f:
                payload = f.read()
        finally:
            image.filepath_raw = old_path
            image.file_format = old_format
    if not payload.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("Blender did not produce a valid PNG texture")
    return payload


def _hd_png_payload(image):
    if tuple(image.size) in {(512, 512), (1024, 1024)}:
        return _image_png_payload(image)
    pixels = np.empty(256 * 256 * 4, dtype=np.float32)
    image.pixels.foreach_get(pixels)
    pixels = pixels.reshape(256, 256, 4).repeat(2, axis=0).repeat(2, axis=1)
    atlas = bpy.data.images.new("NFS HD export", width=512, height=512, alpha=True,
                                float_buffer=image.is_float)
    try:
        atlas.colorspace_settings.name = image.colorspace_settings.name
        atlas.alpha_mode = image.alpha_mode
        atlas.pixels.foreach_set(pixels.ravel())
        atlas.update()
        return _image_png_payload(atlas)
    finally:
        bpy.data.images.remove(atlas)


def _collection_materials(collection):
    """Return texture-index materials belonging to this vehicle only."""
    materials = {}
    for obj in collection.all_objects:
        if obj.type != 'MESH':
            continue
        for material in obj.data.materials:
            if material is None or "nfs_lamp_preview" in material:
                continue
            try:
                key = material.name.split('.', 1)[0]
                if key.casefold() == "top":
                    materials.setdefault(4, material)
                    continue
                texture_index = int(key)
            except (TypeError, ValueError):
                continue
            if 0 <= texture_index < 51:
                if texture_index == 4 and materials.get(4) and materials[4].name.split('.', 1)[0].casefold() == "top":
                    materials[4] = material
                else:
                    materials.setdefault(texture_index, material)
    return materials


def _atlas_texture_node(material):
    if material is None or not material.use_nodes or material.node_tree is None:
        return None
    nodes = material.node_tree.nodes
    for node in nodes:
        if node.type == "BSDF_PRINCIPLED":
            for link in node.inputs["Base Color"].links:
                if link.from_node.type == "TEX_IMAGE":
                    return link.from_node
    for node in nodes:
        if node.type == "TEX_IMAGE" and node.label == "NFS PS1 texture page":
            return node
    return next((node for node in nodes if node.type == "TEX_IMAGE" and node.image is not None), None)


def _replacement_image(material, include_256):
    node = _atlas_texture_node(material)
    if node is None or node.image is None:
        return None
    image = node.image
    size = tuple(image.size)
    if size in {(512, 512), (1024, 1024)} or (include_256 and size == (256, 256) and
                              (image.is_dirty or not image.get("nfs_psh_source_file"))):
        return image
    return None


def _stock_psh_image(material, source_file):
    if not material.use_nodes:
        return None
    for node in material.node_tree.nodes:
        if node.type != "BSDF_PRINCIPLED":
            continue
        for link in node.inputs["Base Color"].links:
            texture = link.from_node
            image = texture.image if texture.type == "TEX_IMAGE" else None
            if (image is not None and tuple(image.size) == (256, 256)
                    and not image.is_dirty and image.get("nfs_psh_source_file") == source_file):
                return image
    return None


def _psh_name(material):
    return os.path.basename(material.get("nfs_psh_source_file", "")).lower()


def _imported_atlas(image, psh_name):
    if image.is_dirty:
        return False
    if os.path.basename(image.get("nfs_psh_source_file", "")).lower() == psh_name:
        return True
    # Older saved scenes kept the packed HD image but lacked its source property.
    return (image.packed_file is not None
            and os.path.basename(image.filepath.replace("\\", "/")).lower() == psh_name + ".hd.png"
            and (image.name.lower() == psh_name + ".hd" or image.name.lower().startswith(psh_name + ".hd.")))


def _atlas_candidates(collection, materials, include_256):
    groups = {}
    images = {}
    previous_atlases = collection.get("nfs_viv_shared_atlases", {})
    for texture_index, material in materials.items():
        image = _replacement_image(material, include_256)
        if image is None:
            continue
        images[texture_index] = image
        psh = _psh_name(material)
        if psh:
            imported, edited = groups.setdefault(psh, ({}, {}))
            previous = previous_atlases.get(psh)
            unchanged = (image == previous and not image.is_dirty) or _imported_atlas(image, psh)
            candidates = imported if unchanged else edited
            candidates.setdefault(image, texture_index)
    return groups, images


def vehicle_geos(entries):
    return [(name, payload) for name, payload in entries if name.lower().endswith(".geo")]


VEHICLE_NAMES = {
    "MSLK": "Mercedes-Benz SLK", "BMWZ": "BMW Z3", "HSVT": "Holden HSVT",
    "FORD": "Ford Falcon", "CMRO": "Chevrolet Camaro", "TRAM": "Pontiac Trans Am",
    "ADB7": "Aston Martin DB7", "JXKR": "Jaguar XKR", "BMWM": "BMW M5",
    "CORV": "Chevrolet Corvette", "F550": "Ferrari 550", "P993": "Porsche 911",
    "F375": "Ferrari F50", "DIAB": "Lamborghini Diablo SV", "MCLK": "Mercedes-Benz CLK",
    "MCF1": "McLaren F1", "X993": "Experimental Porsche 911", "X375": "Experimental Ferrari F50",
    "XCF1": "Experimental McLaren F1", "BNS1": "Bonus car 1", "BNS2": "Bonus car 2",
    "CCPR": "Chevrolet Caprice police car", "CHSV": "Holden HSVT police car",
    "CBMW": "BMW M5 police car", "CCOV": "Corvette police car", "CCMR": "Porsche police car",
    "CDBL": "Diablo police car", "CHOP": "Police helicopter", "GUAT": "Audi A4 traffic car",
    "BMW5": "BMW 530i traffic car", "MERC": "Mercedes-Benz 500SL traffic car",
    "WOLW": "Volvo wagon traffic car", "SBUS": "School bus", "SAND": "Toyota Land Cruiser",
    "RIAT": "Mazda Miata", "ARMY": "Army truck", "COMC": "Jeep Comanche",
    "TON1": "One-ton truck", "TON2": "One-ton truck (alternate)", "VAN": "Mercedes-Benz van",
    "BEEP": "Jeep Cherokee", "PKUP": "Pickup truck", "F500": "Ferrari 500",
    "CUCA": "Barracuda", "TAXI": "Taxi", "TBUS": "Tour bus", "LOGT": "Logging truck",
    "CBUS": "Transit bus",
}
_ENUM_ITEMS_CACHE = {}


def display_vehicle_name(geo_name):
    """Turn internal GEO stems such as zzbmwzh.geo into a readable model label."""
    code = os.path.splitext(os.path.basename(geo_name))[0].upper()
    if code.startswith("ZZ"):
        code = code[2:]
    variant = ""
    if code.endswith("H"):
        code, variant = code[:-1], " (H variant)"
    elif code.endswith("S"):
        code, variant = code[:-1], " (S variant)"
    return VEHICLE_NAMES.get(code, "Vehicle %s" % code) + variant


def read_bigf_names(path):
    """Read just the directory from a BIGF archive for the all-cars menu."""
    with open(path, "rb") as f:
        header = f.read(16)
        if len(header) < 16 or header[:4] != b"BIGF":
            return []
        count = struct.unpack_from(">I", header, 8)[0]
        directory_end = struct.unpack_from(">I", header, 12)[0]
        if count > 10000 or directory_end < 16 or directory_end > os.path.getsize(path):
            return []
        directory = f.read(directory_end - 16)
    names, pos = [], 0
    for _ in range(count):
        if pos + 8 > len(directory):
            return []
        end = directory.find(b"\0", pos + 8)
        if end < 0:
            return []
        names.append(directory[pos + 8:end].decode("ascii", "replace"))
        pos = end + 1
    return names


def enum_geos(self, context):
    try:
        directory = os.path.dirname(os.path.abspath(self.filepath or self.directory))
        records = []
        for entry in os.scandir(directory):
            if not entry.is_file() or not entry.name.lower().endswith(".viv"):
                continue
            try:
                for name in read_bigf_names(entry.path):
                    if name.lower().endswith(".geo"):
                        records.append((entry.name, name, display_vehicle_name(name)))
            except OSError:
                continue
        counts = Counter(label for _, _, label in records)
        records.sort(key=lambda row: (row[2].casefold(), row[0].casefold(), row[1].casefold()))
        items = []
        for i, (archive, geo, label) in enumerate(records):
            if counts[label] > 1:
                label = "%s — %s" % (label, archive)
            identifier = "%s::%s" % (archive, geo)
            description = "Archive: %s | GEO: %s" % (archive, geo)
            items.append((identifier, label, description, i))
        items = items or [("", "No vehicle GEO files found in this folder", "", 0)]
        _ENUM_ITEMS_CACHE[self.as_pointer()] = items
        return items
    except Exception:
        items = [("", "Select a valid BIGF VIV archive", "", 0)]
        _ENUM_ITEMS_CACHE[self.as_pointer()] = items
        return items


class ImportNFSVIV(Operator, ImportHelper):
    bl_idname = "import_nfshsps1.viv"
    bl_label = "Import vehicle from VIV"
    filename_ext = ".viv"
    filter_glob: StringProperty(default="*.viv", options={"HIDDEN"})
    directory: StringProperty(subtype="DIR_PATH", options={"HIDDEN"})
    vehicle: EnumProperty(name="Vehicle", items=enum_geos)
    clear_scene: BoolProperty(name="Clear scene", default=True)
    mirror_left_right: BoolProperty(name="Mirror left/right", default=True)
    level2_stripes: BoolProperty(
        name="Level 2 stripes",
        description="Preview the Level 2 body palette from the original PSH",
        default=False,
    )
    car_color: EnumProperty(
        name="Color",
        description="Select the game's indexed vehicle paint color",
        items=[(str(i), "Color %d" % (i + 1), "Game color slot %d" % (i + 1)) for i in range(16)],
        default="0",
    )
    choose_vehicle: BoolProperty(default=False, options={"HIDDEN"})

    def invoke(self, context, event):
        return ImportHelper.invoke(self, context, event)

    def execute(self, context):
        if not self.choose_vehicle:
            self.choose_vehicle = True
            return context.window_manager.invoke_props_dialog(self, width=480)
        if not self.vehicle:
            self.report({"ERROR"}, "VIV contains no GEO vehicles")
            return {"CANCELLED"}
        try:
            archive_name, selected = self.vehicle.split("::", 1)
            archive_path = os.path.join(self.directory or os.path.dirname(self.filepath), archive_name)
            _, entries = read_bigf(archive_path)
            if selected is None:
                self.report({"ERROR"}, "Selected GEO was not found in this archive")
                return {"CANCELLED"}
            if not any(name == selected for name, _ in vehicle_geos(entries)):
                self.report({"ERROR"}, "Selected GEO was not found in its VIV archive")
                return {"CANCELLED"}
            hd_map = next((data for name, data in entries if name.lower() == "nfs4_hd_map.bin"), b"")
            members = dict(entries)
            geo = members.get(selected + ".hd", members[selected])
            is_traffic = geo_import.detect_geo_traffic(geo)
            with tempfile.TemporaryDirectory(prefix="nfshs_viv_") as temp:
                for name, payload in entries:
                    lower_name = name.lower()
                    if name == selected or lower_name.endswith(".psh") or lower_name.endswith(".psh.hd.png"):
                        with open(os.path.join(temp, os.path.basename(name)), "wb") as f:
                            f.write(geo if name == selected else payload)
                geo_path = os.path.join(temp, os.path.basename(selected))
                status = geo_import.main(context, geo_path, is_traffic, self.clear_scene,
                                         default_geo_matrix(), self.mirror_left_right,
                                         int(self.car_color), self.level2_stripes, hd_map)
            if status == {"CANCELLED"}:
                return status
            coll = bpy.data.collections.get(os.path.basename(selected))
            if coll:
                coll["nfs_viv_source"] = os.path.abspath(archive_path)
                coll["nfs_viv_geo_member"] = selected
                coll["nfs_viv_members"] = json.dumps([n for n, _ in entries])
                if not is_traffic:
                    _add_lamp_previews(coll, geo)
            self.report({"INFO"}, "Imported %s from VIV" % os.path.basename(selected))
            return {"FINISHED"}
        except Exception as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}

    def draw(self, context):
        self.layout.prop(self, "vehicle", text="Vehicle in archive")
        self.layout.prop(self, "clear_scene")
        self.layout.prop(self, "mirror_left_right")
        self.layout.prop(self, "car_color")
        self.layout.prop(self, "level2_stripes")


def _initialize_hd_color_options(collection, materials):
    if collection.get("nfs_hd_independent_color"):
        return
    bmw_z3 = collection.get("nfs_viv_geo_member", "").lower() in {
        "zzbmwz.geo", "zzbmwzh.geo", "zzbmwzs.geo",
    }
    for index, material in materials.items():
        # Older scenes used one checkbox to restrict other materials in the same atlas.
        # Give paint-dependent materials their own default and retain the BMW trim choice.
        if index <= 18 and material.get("nfs_psh_palette_color") and not (bmw_z3 and index == 17):
            material["nfs_hd_color_specific"] = True
        elif "nfs_hd_color_specific" not in material:
            material["nfs_hd_color_specific"] = False
    collection["nfs_hd_independent_color"] = True


def _body_mask(entries, hd_images, hd_map, source_slots, mode, path, slot):
    """Keep paint overlays independent from base atlases and the rim palette."""
    if mode == "KEEP":
        return
    if mode == "REMOVE":
        entries[:] = [(n, b) for n, b in entries if not n.lower().endswith(".psh.tune.png")]
        return
    pages = {}
    for name, data in hd_images.values():
        stem = os.path.basename(name).lower()[:-len(".psh.hd.png")]
        page = source_slots.get(stem[-1:], 5)
        if page in hd_map[:19]:
            pages[page] = (name, data)
    if not pages:
        raise ValueError("A tuning mask requires an HD atlas assigned to body materials 0-18.")
    if slot == "AUTO":
        # top1 is the stock stripe surface on the F50.
        target = next((hd_map[i] for i in (3, 4, 2, 0, 1) if hd_map[i] in pages), next(iter(pages)))
    else:
        target = int(slot)
    if target not in pages:
        raise ValueError("Selected atlas has no HD body materials. Try Auto.")
    name, base = pages[target]
    size = struct.unpack_from(">II", base, 16)
    if not path:
        raise ValueError("Choose a transparent PNG for the body tuning mask.")
    filename = bpy.path.abspath(path)
    with open(filename, "rb") as stream:
        png = stream.read()
    if (len(png) < 33 or not png.startswith(b"\x89PNG\r\n\x1a\n") or png[24:26] != b"\x08\x06"):
        raise ValueError("Export an 8-bit RGB PNG with transparency (RGBA) from Photoshop.")
    if struct.unpack_from(">II", png, 16) != size:
        raise ValueError("Mask for %s must be %d x %d pixels." % (name, *size))
    check = bpy.data.images.load(filename, check_existing=False)
    try:
        if tuple(check.size) != size:
            raise ValueError("Cannot decode tuning mask.")
    finally:
        bpy.data.images.remove(check)
    member = name[:-len(".hd.png")] + ".tune.png"
    entries[:] = [(n, b) for n, b in entries if n.lower() != member.lower()]
    entries.append((member, png))


def _pick_tuning_png(current):
    # Blender already owns the VIV file selector. Use an owned Win32 dialog
    # without starting a second Blender file browser or changing the cwd.
    import ctypes as ct
    from ctypes import wintypes as w

    class OpenFileName(ct.Structure):
        _fields_ = [
            ("size", w.DWORD), ("owner", w.HWND), ("instance", w.HINSTANCE),
            ("filter", w.LPCWSTR), ("custom", w.LPWSTR), ("max_custom", w.DWORD),
            ("index", w.DWORD), ("file", w.LPWSTR), ("capacity", w.DWORD),
            ("file_title", w.LPWSTR), ("title_size", w.DWORD), ("directory", w.LPCWSTR),
            ("title", w.LPCWSTR), ("flags", w.DWORD), ("offset", w.WORD),
            ("extension", w.WORD), ("default_ext", w.LPCWSTR), ("data", ct.c_ssize_t),
            ("hook", ct.c_void_p), ("template", w.LPCWSTR), ("reserved", ct.c_void_p),
            ("reserved2", w.DWORD), ("flags_ex", w.DWORD)]

    user = ct.WinDLL("user32")
    user.GetActiveWindow.restype = w.HWND
    api = ct.WinDLL("comdlg32")
    api.GetOpenFileNameW.argtypes = [ct.POINTER(OpenFileName)]
    buf = ct.create_unicode_buffer(32768)
    if current and os.path.isfile(bpy.path.abspath(current)):
        buf.value = os.path.basename(bpy.path.abspath(current))
    info = OpenFileName()
    info.size = ct.sizeof(info)
    info.owner = user.GetActiveWindow()
    info.filter = "PNG (*.png)\0*.png\0\0"
    info.index = 1
    info.file = ct.cast(buf, w.LPWSTR)
    info.capacity = len(buf)
    info.title = "Select HD body tuning PNG"
    folder = os.path.dirname(bpy.path.abspath(current)) if current else ""
    if not os.path.isdir(folder):
        folder = os.path.dirname(bpy.data.filepath)
        sibling = os.path.join(os.path.dirname(folder), "HD Tuning Masks")
        if os.path.isdir(sibling):
            folder = sibling
    info.directory = folder or None
    info.flags = 0x80000 | 0x1000 | 0x800 | 0x8 | 0x4  # Explorer, existing file/path, no chdir, hide read-only
    if api.GetOpenFileNameW(ct.byref(info)):
        return buf.value
    error = api.CommDlgExtendedError()
    if error:
        raise OSError("PNG picker failed (0x%X)" % error)
    return None


class BrowseBodyMask(Operator):
    bl_idname = "nfshsps1.browse_body_mask"
    bl_label = "Choose tuning PNG"
    bl_options = {'INTERNAL'}

    def execute(self, context):
        export = getattr(context.space_data, "active_operator", None)
        props = getattr(export, "properties", export)
        if not hasattr(props, "tuning_png"):
            self.report({'ERROR'}, "Open the VIV export window first")
            return {'CANCELLED'}
        try:
            path = _pick_tuning_png(props.tuning_png)
        except OSError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        if not path:
            return {'CANCELLED'}
        props.tuning_png = path
        context.area.tag_redraw()
        return {'FINISHED'}


class ExportNFSVIV(Operator, ExportHelper):
    bl_idname = "export_nfshsps1.viv"
    bl_label = "Export edited vehicle to VIV"
    filename_ext = ".viv"
    filter_glob: StringProperty(default="*.viv", options={"HIDDEN"})
    export_geometry: BoolProperty(
        name="Export geometry and UVs",
        description="Required to save changed mesh geometry and UV coordinates into the GEO",
        default=False,
    )
    export_psh_edits: BoolProperty(
        name="Include edited 256x256 images in HD mode",
        description="Store edited 256x256 images as separate HD atlases and preserve original PSH pages",
        default=False,
    )
    tuning_mode: EnumProperty(name="Body tuning", options={'SKIP_SAVE'}, items=[
        ("KEEP", "Keep embedded", "Keep tuning masks from the source VIV"),
        ("PNG", "Use PNG", "Read the external PNG again on every export"),
        ("REMOVE", "Restore stock stripes", "Remove all body masks from the exported VIV")])
    tuning_png: StringProperty(name="Mask PNG", options={'SKIP_SAVE'})
    tuning_slot: EnumProperty(name="Atlas", options={'SKIP_SAVE'}, items=[
        ("AUTO", "Auto", "Use the HD body atlas, preferring top1"),
        ("2", "L", "Light paint"), ("3", "D", "Dark paint"),
        ("0", "H", "High"), ("1", "I", "Interior"), ("4", "G", "G"), ("5", "Base", "No suffix")])
    lamp_fields: StringProperty(default="[]", options={'HIDDEN', 'SKIP_SAVE'})
    rear_brake_v_offset: IntProperty(
        name="Brake light V offset (HD px)", default=44, min=-512, max=508, options={'SKIP_SAVE'},
        description="Material 24 to 30. Positive values move downward in the HD atlas")
    side_brake_v_offset: IntProperty(
        name="Secondary brake V offset (HD px)", default=44, min=-512, max=508, options={'SKIP_SAVE'},
        description="Material 25 to 31. Positive values move downward in the HD atlas")
    rear_signal_v_offset: IntProperty(
        name="Rear turn signal V offset (HD px)", default=176, min=-512, max=508, options={'SKIP_SAVE'},
        description="Material 28 to 34. Positive values move downward in the HD atlas")
    hd_palette_color: EnumProperty(
        name="HD color for palette textures",
        description="Limit HD palette-based pages to one paint color",
        items=[("IMPORTED", "Imported vehicle color", "Use the color selected when the VIV was imported"),
               ("ALL", "All colors", "Use the HD page for every paint color")] +
              [(str(i), "Color %d" % (i + 1), "Use this game paint color") for i in range(16)],
        default="IMPORTED",
    )

    def invoke(self, context, event):
        coll = context.collection
        if coll and coll.get("nfs_viv_source"):
            self.filepath = os.path.splitext(os.path.basename(coll["nfs_viv_source"]))[0] + "_edited.viv"
            materials = _collection_materials(coll)
            _initialize_hd_color_options(coll, materials)
            self.tuning_mode = coll.get("nfs_tuning_mode", "KEEP")
            self.tuning_png = coll.get("nfs_tuning_png", "")
            self.tuning_slot = coll.get("nfs_tuning_slot", "AUTO")
            if "nfs_export_geometry" in coll:
                self.export_geometry = bool(coll["nfs_export_geometry"])
            try:
                entries = dict(read_bigf(coll["nfs_viv_source"])[1])
                name = coll["nfs_viv_geo_member"]
                geo = entries.get(name + ".hd", entries[name])
                groups, images = _atlas_candidates(coll, materials, self.export_psh_edits)
                for base, mat in materials.items():
                    group = groups.get(_psh_name(mat))
                    if group and group[1]:
                        images[base] = next(iter(group[1]))
                fields = [] if geo_import.detect_geo_traffic(geo) else list(_lamp_settings(materials, geo, images))
                self.lamp_fields = json.dumps(fields)
                for prop, _, _, _, scale, pixels in fields:
                    setattr(self, prop, coll.get("nfs_" + prop, pixels // scale) * scale)
            except (OSError, KeyError, ValueError) as exc:
                self.report({"ERROR"}, str(exc))
                return {"CANCELLED"}
        return ExportHelper.invoke(self, context, event)

    def execute(self, context):
        coll = context.collection
        if not coll or not coll.get("nfs_viv_source"):
            self.report({"ERROR"}, "Select the imported vehicle collection first")
            return {"CANCELLED"}
        source = coll["nfs_viv_source"]
        geo_member = coll["nfs_viv_geo_member"]
        materials = _collection_materials(coll)
        _initialize_hd_color_options(coll, materials)
        try:
            _, entries = read_bigf(source)
            original_geo = dict(entries).get(geo_member)
            if original_geo is None:
                raise ValueError("Original GEO member not found in source archive")
            groups, material_images = _atlas_candidates(coll, materials, self.export_psh_edits)
            atlases = {}
            edited_atlases = {}
            for name, _ in entries:
                psh = os.path.basename(name).lower()
                if psh not in groups:
                    continue
                imported, edited = groups[psh]
                candidates = edited or imported
                if len(candidates) > 1:
                    (first, first_index), (second, second_index) = list(candidates.items())[:2]
                    raise ValueError(
                        "%s: materials %d and %d specify different atlas images (%s and %s). "
                        "Use one edited atlas per PSH."
                        % (name, first_index, second_index, first.name, second.name)
                    )
                image = next(iter(candidates))
                atlases[name] = image
                if edited:
                    edited_atlases[psh] = image
            shared_images = {
                index: edited_atlases[psh] for index, material in materials.items()
                if (psh := _psh_name(material)) in edited_atlases
            }
            material_images.update(shared_images)
            lamp_materials = {base for base, *_ in _rear_pairs(original_geo) if base in material_images}
            with tempfile.TemporaryDirectory(prefix="nfshs_viv_export_") as temp:
                new_geo = None
                if self.export_geometry:
                    is_traffic = geo_import.detect_geo_traffic(original_geo)
                    reference = None
                    if lamp_materials and not is_traffic:
                        original_path = os.path.join(temp, "stock.geo")
                        with open(original_path, "wb") as stream:
                            stream.write(original_geo)
                        reference = geo_import.read_Transformer_zScene(original_path, False)[2]
                        os.remove(original_path)
                    geo_status = geo_export.main(context, temp, is_traffic, default_geo_matrix(), [coll],
                                                rear_lamps=lamp_materials, reference=reference)
                    if geo_status != {"FINISHED"}:
                        raise ValueError("GEO export was cancelled. Check the Blender console for the mesh name and error. HD GEO supports up to 65535 vertices and 65535 triangles per mesh.")
                    exported = os.path.join(temp, coll.name)
                    if not os.path.isfile(exported):
                        candidates = [os.path.join(temp, n) for n in os.listdir(temp) if n.lower().endswith(".geo")]
                        if not candidates:
                            raise ValueError("GEO exporter did not produce a file")
                        exported = candidates[0]
                    new_geo = open(exported, "rb").read()
            hd_geo_member = geo_member + ".hd"
            rebuilt = []
            hd_images = {}
            hd_members = {}
            existing_map = b""
            for name, payload in entries:
                lower_name = name.lower()
                if lower_name.endswith(".psh.hd.png"):
                    hd_images[lower_name] = (name, payload)
                    continue
                if lower_name == "nfs4_hd_map.bin":
                    existing_map = payload
                    continue
                if name == hd_geo_member and new_geo is not None:
                    continue
                rebuilt.append((name, payload))
            if new_geo is not None:
                rebuilt.append((hd_geo_member, new_geo))
            for name, image in atlases.items():
                hd_member = name + ".hd.png"
                hd_images[hd_member.lower()] = (hd_member, _hd_png_payload(image))
                hd_members[os.path.basename(name).lower()] = hd_member
            source_slots = {"h": 0, "i": 1, "l": 2, "d": 3, "g": 4, "": 5}
            hd_map = bytearray([255] * 51)
            hd_colors = bytearray([255] * 51)
            if len(existing_map) >= 51:
                hd_map[:] = existing_map[:51]
            if len(existing_map) >= 102:
                hd_colors[:] = existing_map[51:102]
            imported_color = int(coll.get("nfs_viv_color", 255))
            if self.hd_palette_color == "IMPORTED":
                target_color = imported_color
            elif self.hd_palette_color == "ALL":
                target_color = 255
            else:
                target_color = int(self.hd_palette_color)
            has_color_specific_hd = False
            for texture_index in range(len(hd_map)):
                material = materials.get(texture_index)
                source_file = material.get("nfs_psh_source_file") if material is not None else None
                if not source_file:
                    continue
                if texture_index not in material_images:
                    # The scene may have reverted this material to its imported PSH
                    # while the VIV on disk still has an older HD override.
                    if (hd_map[texture_index] < 6
                            and (hd_colors[texture_index] >= 16 or hd_colors[texture_index] == imported_color)
                            and _stock_psh_image(material, source_file)):
                        for base, lit, *_ in _rear_pairs(original_geo):
                            if base == texture_index and lit not in materials and hd_map[lit] == hd_map[base]:
                                hd_map[lit] = hd_colors[lit] = 255
                        hd_map[texture_index] = 255
                        hd_colors[texture_index] = 255
                    continue
                if _psh_name(material) not in hd_members:
                    continue
                stem = os.path.splitext(source_file)[0].lower()
                suffix = stem[-1:] if stem and stem[-1:] in source_slots else ""
                if suffix in source_slots:
                    hd_map[texture_index] = source_slots[suffix]
                    hd_colors[texture_index] = 255
                    restrict_to_color = (
                        self.hd_palette_color != "ALL" and material.get("nfs_hd_color_specific")
                    )
                    if restrict_to_color:
                        has_color_specific_hd = True
                        if 0 <= target_color < 16:
                            hd_colors[texture_index] = target_color
            if has_color_specific_hd and not 0 <= target_color < 16:
                raise ValueError("This collection has no saved paint color. Choose a color in HD color for palette textures.")
            geo = dict(rebuilt).get(hd_geo_member, original_geo)
            previous = dict(entries).get(hd_geo_member, original_geo)
            heights = {}
            for name, payload in hd_images.values():
                stem = os.path.basename(name).lower()[:-len(".psh.hd.png")]
                slot = source_slots.get(stem[-1:], 5)
                height = struct.unpack_from(">I", payload, 20)[0]
                if height in (512, 1024):
                    heights[slot] = height
            overrides = {}
            # Resetting a field in Blender can clear its RNA "set" flag while
            # the dialog still displays the default. Always use visible fields.
            dialog_offsets = {field[0] for field in json.loads(self.lamp_fields)}
            if not geo_import.detect_geo_traffic(original_geo):
                for base, lit, prop, _, _, v in _rear_pairs(previous):
                    slot = hd_map[base]
                    if slot not in heights or hd_map[lit] not in (slot, 255):
                        continue
                    scale = heights[slot] // 256
                    if prop in dialog_offsets or self.properties.is_property_set(prop):
                        overrides[prop] = getattr(self, prop)
                    else:
                        # Scripted export without a dialog or explicit override.
                        overrides[prop] = coll.get("nfs_" + prop, v) * scale
                updated = _bind_rear_lamps(geo, hd_map, hd_colors, heights, overrides)
                if updated != geo:
                    rebuilt = [(name, payload) for name, payload in rebuilt if name != hd_geo_member]
                    rebuilt.append((hd_geo_member, updated))
                geo = updated
            if any(value != 255 for value in hd_map):
                rebuilt.append(("NFS4_HD_MAP.BIN", bytes(hd_map + hd_colors)))
            rebuilt.extend(hd_images.values())
            saved_offsets = {}
            for base, _, prop, label, _, value in _rear_pairs(geo):
                if prop in overrides:
                    pixels = value * (heights[hd_map[base]] // 256)
                    if pixels == overrides[prop]:
                        saved_offsets[prop] = "%s %d px" % (label, pixels)
            missing = dialog_offsets.union(overrides).difference(saved_offsets)
            if missing:
                labels = [label for _, _, prop, label in REAR_LAMPS if prop in missing]
                raise ValueError("Cannot write HD lamp offsets for %s. Check the atlas and material bindings."
                                 % ", ".join(labels))
            _body_mask(rebuilt, hd_images, hd_map, source_slots, self.tuning_mode,
                       self.tuning_png, self.tuning_slot)
            output = write_bigf(rebuilt)
            with open(self.filepath, "wb") as f:
                f.write(output)
            coll["nfs_tuning_mode"] = self.tuning_mode
            coll["nfs_tuning_png"] = self.tuning_png
            coll["nfs_tuning_slot"] = self.tuning_slot
            if overrides:
                coll["nfs_export_geometry"] = self.export_geometry
                _add_lamp_previews(coll, geo)
            for base, _, prop, _, _, v in _rear_pairs(geo):
                if prop not in overrides:
                    continue
                coll["nfs_" + prop] = v
                for obj in coll.objects:
                    if obj.type != 'MESH':
                        continue
                    for mat in obj.data.materials:
                        if mat and mat.get("nfs_lamp_preview") == base and mat.node_tree and mat.is_editable:
                            shift = mat.node_tree.nodes.get("NFS lamp offset")
                            if shift:
                                shift.inputs[1].default_value[1] = -v / 256
                            node = _atlas_texture_node(mat)
                            if node and base in material_images:
                                node.image = material_images[base]
            for index, image in shared_images.items():
                material = materials[index]
                if not material.is_editable:
                    continue
                node = _atlas_texture_node(material)
                if node is not None and node.image != image and not node.is_property_readonly("image"):
                    node.image = image
            if edited_atlases:
                previous_atlases = dict(coll.get("nfs_viv_shared_atlases", {}).items())
                previous_atlases.update(edited_atlases)
                coll["nfs_viv_shared_atlases"] = previous_atlases
            message = "Preserved original GEO and PSH; saved %d HD atlas(es)%s" % (
                len(hd_images), " and HD geometry" if new_geo is not None else "")
            if saved_offsets:
                message = "VIV saved. " + ", ".join(saved_offsets.values())
            if self.tuning_mode == "PNG":
                message += " | HD body mask saved"
            self.report({"INFO"}, message)
            return {"FINISHED"}
        except Exception as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}

    def draw(self, context):
        coll = context.collection
        if coll and coll.get("nfs_viv_source"):
            self.layout.label(text="Source archive: %s" % os.path.basename(coll["nfs_viv_source"]))
            self.layout.label(text="Source GEO: %s" % coll.get("nfs_viv_geo_member", "unknown"))
            self.layout.label(text="Install into the matching vehicle variant VIV.")
        self.layout.prop(self, "export_geometry")
        self.layout.label(text="Original GEO and PSH are preserved. Export mesh and UV changes for HD mode.")
        self.layout.prop(self, "export_psh_edits")
        self.layout.prop(self, "hd_palette_color")
        box = self.layout.box()
        box.prop(self, "tuning_mode")
        if self.tuning_mode == "PNG":
            row = box.row(align=True)
            row.prop(self, "tuning_png")
            if os.name == "nt":
                row.operator(BrowseBodyMask.bl_idname, text="", icon='FILE_FOLDER')
            box.prop(self, "tuning_slot")
            box.label(text="RGBA 8-bit, same size as HD body atlas")
            box.label(text="Transparent = base paint. Opaque = artwork.")
        fields = json.loads(self.lamp_fields)
        if fields:
            box = self.layout.box()
            box.label(text="Rear lamps - vertical offset in HD pixels")
            for prop, label, base, lit, scale, _ in fields:
                box.label(text="%s %d > %d" % (label, base, lit))
                box.prop(self, prop, text="V offset (step %d px)" % scale)
            box.label(text="Positive shifts down. Enable geometry for edited UVs.")
        if coll and coll.get("nfs_viv_source"):
            palette_materials = []
            materials = _collection_materials(coll)
            groups, images = _atlas_candidates(coll, materials, self.export_psh_edits)
            edited_pages = {psh for psh, (_, edited) in groups.items() if edited}
            for index, material in sorted(materials.items()):
                if (index in images or _psh_name(material) in edited_pages) and "nfs_hd_color_specific" in material:
                    palette_materials.append((index, material))
            if palette_materials:
                box = self.layout.box()
                box.label(text="HD color restriction per material")
                box.label(text="Each material has its own restriction")
                for index, material in palette_materials:
                    row = box.row(align=True)
                    row.label(text="%d — %s" % (index, material.name))
                    row.prop(material, '["nfs_hd_color_specific"]', text="Only selected color")


def menu_import(self, context):
    self.layout.operator(ImportNFSVIV.bl_idname, text="NFS High Stakes PS1 vehicle archive (.viv)")


def menu_export(self, context):
    self.layout.operator(ExportNFSVIV.bl_idname, text="NFS High Stakes PS1 vehicle archive (.viv)")


CLASSES = (ImportNFSVIV, BrowseBodyMask, ExportNFSVIV)


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.TOPBAR_MT_file_import.append(menu_import)
    bpy.types.TOPBAR_MT_file_export.append(menu_export)


def unregister():
    bpy.types.TOPBAR_MT_file_import.remove(menu_import)
    bpy.types.TOPBAR_MT_file_export.remove(menu_export)
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
