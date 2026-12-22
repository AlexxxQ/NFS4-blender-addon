"""Import the track's horizon ring and sky dome as editable inward-facing geometry."""

import math
import hashlib
import struct
from pathlib import Path

import bpy
import numpy as np
from bpy.props import BoolProperty, EnumProperty, FloatProperty, FloatVectorProperty, StringProperty
from bpy_extras.io_utils import ExportHelper, ImportHelper, axis_conversion
from mathutils import Matrix, Vector

from .import_nfshs_ps1_tracks import _read_shape_rects, _read_track_psh_atlas


SKY_PRESETS = (
    ('0', 'Clear day', ''),
    ('1', 'Clear night', ''),
    ('2', 'Wet day', ''),
    ('3', 'Wet night', ''),
)


_MODES = [
        ('ORIGINAL', "Original", "Use the mesh Sky tint attribute"),
        ('OFF', "Off", "Use the texture without a color multiplier"),
        ('CUSTOM', "Custom", "Replace the original multiplier with one RGB color")]
_SCOPES = [
        ('ALL', "Horizon and sky", "All textured faces on the horizon mesh"),
        ('RING', "Horizon only", "Only the horizon ring"),
        ('SKY', "Sky only", "Only the textured sky dome")]


class _HorizonTint:
    tint_mode: EnumProperty(name="Texture tint", default='ORIGINAL', options={'SKIP_SAVE'}, items=_MODES)
    tint_scope: EnumProperty(name="Apply to", default='ALL', options={'SKIP_SAVE'}, items=_SCOPES)
    tint_rgb: FloatVectorProperty(name="Tint RGB / Hex", subtype='COLOR_GAMMA',
        size=3, min=0, max=1, default=(1, 1, 1), options={'SKIP_SAVE'},
        description="Click to enter RGB or Hex. White leaves the texture unchanged")

    def draw_tint(self):
        box = self.layout.box()
        box.prop(self, "tint_mode")
        if self.tint_mode != 'ORIGINAL':
            box.prop(self, "tint_scope")
        if self.tint_mode == 'CUSTOM':
            box.prop(self, "tint_rgb")
            box.label(text="#%02X%02X%02X" % tuple(round(c * 255) for c in self.tint_rgb))


def _tint_override(mode, scope, rgb, ring):
    if mode == 'ORIGINAL' or (scope != 'ALL' and (scope == 'RING') != bool(ring)):
        return None
    return (1.0, 1.0, 1.0) if mode == 'OFF' else tuple(rgb)


def _preview_nodes(mat):
    if not mat or not mat.use_nodes or not mat.node_tree:
        return None
    nodes = mat.node_tree.nodes
    tint = next((node for node in nodes if node.type == 'VERTEX_COLOR'
                 and node.layer_name == "Sky tint"), None)
    if tint is None:
        return None
    for node in nodes:
        if node.type != 'MIX_RGB' or node.blend_type != 'MULTIPLY':
            continue
        if not node.inputs[1].is_linked or node.inputs[1].links[0].from_node.type != 'TEX_IMAGE':
            continue
        socket = node.inputs[2]
        if not socket.is_linked or socket.links[0].from_node == tint:
            return tint, socket
    return None


def _refresh_tint(obj):
    if obj.type != 'MESH' or "nfs_horizon_source" not in obj:
        return
    mesh = obj.data
    layers = mesh.attributes.get("NFS horizon layer")
    ring_slots = {}
    if layers and layers.domain == 'FACE':
        for face in mesh.polygons:
            ring_slots[face.material_index] = bool(layers.data[face.index].value)
    for index, slot in enumerate(obj.material_slots):
        mat = slot.material
        pair = _preview_nodes(mat)
        if not pair:
            continue
        tile = mat.name.split('.')[0].removeprefix("Horizon tile ")
        ring = ring_slots.get(index, tile.isdecimal() and int(tile) < 8)
        rgb = _tint_override(obj.get("nfs_tint_mode", "ORIGINAL"), obj.get("nfs_tint_scope", "ALL"),
                             obj.get("nfs_tint_rgb", (1, 1, 1)), ring)
        tint, socket = pair
        if rgb is None and socket.is_linked:
            continue
        # A duplicated horizon must not recolor the original material.
        if mat.users > 1 or (slot.link == 'DATA' and mesh.users > 1):
            mat = mat.copy()
            slot.link = 'OBJECT'
            slot.material = mat
            tint, socket = _preview_nodes(mat)
        links = mat.node_tree.links
        if rgb is None:
            links.new(tint.outputs["Color"], socket)
        else:
            if socket.is_linked:
                links.remove(socket.links[0])
            socket.default_value = (*rgb, 1.0)


def _live_enum(label, key, items):
    ids = tuple(item[0] for item in items)

    def get(self):
        value = self.id_data.get(key)
        return ids.index(value) if value in ids else 0

    def set_value(self, value):
        self.id_data[key] = ids[value]
        _refresh_tint(self.id_data)

    return EnumProperty(name=label, items=items, get=get, set=set_value, options=set())


class NFS_HorizonSettings(bpy.types.PropertyGroup):
    mode: _live_enum("Texture tint", "nfs_tint_mode", _MODES)
    scope: _live_enum("Apply to", "nfs_tint_scope", _SCOPES)

    def get_rgb(self):
        return tuple(self.id_data.get("nfs_tint_rgb", (1, 1, 1)))

    def set_rgb(self, value):
        self.id_data["nfs_tint_rgb"] = list(value)
        _refresh_tint(self.id_data)

    rgb: FloatVectorProperty(name="Tint RGB / Hex", subtype='COLOR_GAMMA', size=3, min=0, max=1,
                             get=get_rgb, set=set_rgb, options=set())


class NFS_PT_horizon_tint(bpy.types.Panel):
    bl_label = "Horizon Tint"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "NFS4"

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj and obj.type == 'MESH' and "nfs_horizon_source" in obj

    def draw(self, context):
        settings = context.active_object.nfs_horizon_settings
        layout = self.layout
        obj = context.active_object
        if obj.get("nfs_panorama") and obj.active_material and obj.active_material.use_nodes:
            tex = next((node for node in obj.active_material.node_tree.nodes if node.type == 'TEX_IMAGE'), None)
            if tex:
                layout.label(text="Panorama 2:1")
                layout.template_ID(tex, "image", open="image.open")
        layout.prop(settings, "mode")
        if settings.mode != 'ORIGINAL':
            layout.prop(settings, "scope")
        if settings.mode == 'CUSTOM':
            layout.prop(settings, "rgb")
            layout.label(text="#%02X%02X%02X" % tuple(round(c * 255) for c in settings.rgb))
        if context.space_data.shading.type not in {'MATERIAL', 'RENDERED'}:
            layout.label(text="Use Material Preview or Rendered", icon='INFO')
        layout.operator("export_scene.nfshs_ps1_horizon", text="Export Horizon (.SKY)", icon='EXPORT')


def _track_axis():
    return Matrix.Diagonal((-1.0, 1.0, 1.0, 1.0)) @ axis_conversion(
        from_forward='Z', from_up='Y', to_forward='-Y', to_up='Z').to_4x4()


def _material(name, image, override=None):
    mat = bpy.data.materials.new(name)
    mat.use_nodes = True
    nodes = mat.node_tree.nodes
    links = mat.node_tree.links
    nodes.clear()
    output = nodes.new("ShaderNodeOutputMaterial")
    emission = nodes.new("ShaderNodeEmission")
    tint = nodes.new("ShaderNodeVertexColor")
    tint.layer_name = "Sky tint"
    if image is None:
        links.new(tint.outputs["Color"], emission.inputs["Color"])
        links.new(emission.outputs[0], output.inputs["Surface"])
    else:
        tex = nodes.new("ShaderNodeTexImage")
        tex.image = image
        tex.interpolation = 'Linear'
        multiply = nodes.new("ShaderNodeMixRGB")
        multiply.blend_type = 'MULTIPLY'
        multiply.inputs[0].default_value = 1
        links.new(tex.outputs["Color"], multiply.inputs[1])
        if override is None:
            links.new(tint.outputs["Color"], multiply.inputs[2])
        else:
            multiply.inputs[2].default_value = (*override, 1.0)
        links.new(multiply.outputs[0], emission.inputs["Color"])
        mix = nodes.new("ShaderNodeMixShader")
        links.new(tex.outputs["Alpha"], mix.inputs[0])
        links.new(nodes.new("ShaderNodeBsdfTransparent").outputs[0], mix.inputs[1])
        links.new(emission.outputs[0], mix.inputs[2])
        links.new(mix.outputs[0], output.inputs["Surface"])
    return mat


def _ps1_random_samples(value):
    mask = 0xffffffff
    words = [(value + initial) & mask for initial in (
        0xF22D0E56, 0x883126E9, 0xC624DD2F, 0x0702C49C, 0x9E353F7D, 0x6FDF3B64)]
    while True:
        carry = 0
        for i in range(4, -1, -1):
            total = words[i] + words[i + 1] + carry
            words[i], carry = total & mask, total >> 32
        for i in range(5, -1, -1):
            words[i] = (words[i] + 1) & mask
            if words[i]:
                break
        yield words[0]


def _sprite_key(image):
    return hashlib.sha256(np.asarray(image.pixels[:], dtype=np.float32).tobytes()).hexdigest()


def _celestial_image(folder, sun, spec):
    psh = next((p for p in folder.iterdir() if p.name.casefold() == "zsfx.psh"), None)
    if psh is None:
        return None
    # Effect shapes share VRAM positions and are uploaded on demand
    moon = _read_track_psh_atlas(str(psh), shape_name=b"FLR0" if sun else b"MONF")
    if sun and moon is not None:
        # The PSX modulates FLR0 by the track halo color, with 128 as neutral.
        pixels = np.array(moon.pixels[:], dtype=np.float32).reshape(-1, 4)
        pixels[:, :3] *= np.array(tuple(spec[188:191])) / 128.0
        image = bpy.data.images.new("NFS Sunset FLR0", *moon.size, alpha=True)
        image.pixels.foreach_set(np.clip(pixels, 0, 1).ravel())
        image.update()
        image.pack()
        image["nfs_stock_sunset"] = _sprite_key(image)
        bpy.data.images.remove(moon)
        return image
    if moon is not None:
        moon.name = "NFS Moon MONF"
    return moon


def _celestial_preview(collection, parent, name, quads, image=None):
    vertices, faces, shades = [], [], []
    for center, size, brightness in quads:
        right = Vector((center.y, -center.x, 0)).normalized()
        if right.length_squared == 0:
            right = Vector((1, 0, 0))
        up = right.cross(center).normalized()
        first = len(vertices)
        vertices.extend(center + size * (u * right + v * up)
                        for u, v in ((-1, -1), (1, -1), (1, 1), (-1, 1)))
        faces.append(tuple(range(first, first + 4)))
        shades.extend(((brightness,) * 3 + (1.0,),) * 4)
    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata(vertices, [], faces)
    mesh.update()
    tint = mesh.color_attributes.new(name="Sky tint", type='FLOAT_COLOR', domain='CORNER')
    tint.data.foreach_set("color", np.asarray(shades, dtype=np.float32).ravel())
    if image is not None:
        uv = mesh.uv_layers.new(name="UVMap")
        for corner, position in zip(uv.data, ((0, 0), (1, 0), (1, 1), (0, 1))):
            corner.uv = position
    mesh.materials.append(_material(name, image))
    preview = bpy.data.objects.new(name, mesh)
    preview.parent = parent
    collection.objects.link(preview)
    return preview


def _import_celestial(context, parent, spec, folder, axis, radius, flags, weather, force_moon):
    turns = math.tau / 65536
    distance = radius * .96
    if flags & 0x10:
        count, low, high, dim, bright = struct.unpack_from('<5i', spec, 156)
        if 0 < count <= 4096 and high > low and bright > dim:
            samples = _ps1_random_samples(struct.unpack_from('<I', spec, 180)[0])
            stars = []
            for _ in range(count):
                azimuth = (next(samples) & 0xffff) * turns
                height = (low + next(samples) % (high - low)) * turns
                intensity = (dim + next(samples) % (bright - dim)) / 255.0
                horizontal = math.cos(height)
                direction = Vector((math.sin(azimuth) * horizontal, math.sin(height),
                                    math.cos(azimuth) * horizontal))
                stars.append((axis @ (direction * distance), distance * .0016, intensity))
            _celestial_preview(context.collection, parent, "NFS Stars (Preview)", stars)
    sun = not force_moon and (flags & 0x104) == 0x104
    if not force_moon and flags & 4 and not sun:
        # Procedural daytime sun has no texture. Use a transformable marker.
        azimuth, height = struct.unpack_from('<2i', spec, 140)
        height += struct.unpack_from('<i', spec, 192)[0]
        angle = azimuth * turns
        direction = Vector((math.cos(angle), height / 1000, math.sin(angle)))
        marker = bpy.data.objects.new("NFS Sun (Direction)", None)
        marker.parent = parent
        marker.empty_display_type = 'SPHERE'
        marker.empty_display_size = distance * .055
        marker.location = axis @ (direction.normalized() * distance)
        marker["nfs_horizon_sun"] = True
        marker["nfs_initial_sun"] = list(marker.location)
        context.collection.objects.link(marker)
    if force_moon or (not weather and (flags & 0x08 or sun)):
        moon = _celestial_image(folder, sun, spec)
        if moon is None and force_moon:
            raise ValueError("Moon preview requires ZSFX.PSH with MONF next to the track BIN")
        if moon is not None:
            azimuth, height = struct.unpack_from('<2i', spec, 140 if sun else 148)
            height += struct.unpack_from('<i', spec, 192)[0]
            angle = azimuth * turns
            direction = Vector((math.cos(angle), height / 1000, math.sin(angle)))
            center = axis @ (direction.normalized() * distance)
            preview = _celestial_preview(context.collection, parent, "NFS Sunset (Preview)" if sun else "NFS Moon (Preview)",
                                         [(center, distance * .055, 1.0)], moon)
            preview["nfs_horizon_sun" if sun else "nfs_horizon_moon"] = True
            if sun:
                preview["nfs_initial_sun"] = list(center)


def _panorama_mesh(name, radius, override):
    columns, rows = 128, 64
    verts = [(0, 0, -radius)]
    for j in range(1, rows):
        elevation = math.pi * (j / rows - .5)
        r = radius * math.cos(elevation)
        for i in range(columns):
            angle = math.tau * (i / columns - .5)
            verts.append((r * math.sin(angle), r * math.cos(angle), radius * math.sin(elevation)))
    verts.append((0, 0, radius))

    def vertex(i, j):
        if j == 0 or j == rows:
            return 0 if j == 0 else len(verts) - 1
        return 1 + (j - 1) * columns + i % columns

    # Share seam vertices but keep separate U=0 and U=1 corners.
    faces, uvs = [], []
    for j in range(rows):
        for i in range(columns):
            corners = [(i, j), (i+1, j), (i+1, j+1), (i, j+1)]
            if j == 0:
                del corners[1]
            elif j == rows - 1:
                corners.pop()
            faces.append(tuple(vertex(x, y) for x, y in corners))
            for x, y in corners:
                u = i + .5 if y in (0, rows) else x
                uvs.extend((u / columns, y / rows))

    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata(verts, [], faces)
    mesh.update()
    uv = mesh.uv_layers.new(name="UVMap")
    uv.data.foreach_set("uv", np.asarray(uvs, dtype=np.float32))
    colors = mesh.color_attributes.new(name="Sky tint", type='FLOAT_COLOR', domain='CORNER')
    colors.data.foreach_set("color", np.ones(len(mesh.loops) * 4, dtype=np.float32))
    mesh.attributes.new(name="NFS horizon layer", type='INT', domain='FACE')
    image = bpy.data.images.new(name + " - replace with panorama", width=1024, height=512, alpha=False)
    image.generated_type = 'COLOR_GRID'
    mat = _material("Panorama 2:1", image, override)
    nodes = mat.node_tree.nodes
    tex = next(node for node in nodes if node.type == 'TEX_IMAGE')
    tex.location = (-600, 300)
    nodes.active = tex
    mesh.materials.append(mat)
    return mesh


def _stock_mesh(path, variant, spec, radius, name, axis, tint_mode, tint_scope, tint_rgb):
    _, _, horizon_on, sky_on = struct.unpack_from('<4h', spec)
    _, angle, bottom, height = struct.unpack_from('<4i', spec, 40)
    ring = spec[72:88]
    sky_type, flags = struct.unpack_from('<2i', spec, 88)
    sun_angle = struct.unpack_from('<i', spec, 140)[0]
    sky_offset = struct.unpack_from('<i', spec, 192)[0] / 1000
    cloud_indices = spec[196:216]
    turns = math.tau / 65536
    latitudes = struct.unpack_from('<5i', spec, 216) if flags & 0x80 else [
        i * (2048 if flags & 2 and i < 4 else 4096) for i in range(5)]
    suffix = ('0', 'N0', 'W0', 'S0')[int(variant)]
    wanted = (path.stem + suffix + '.PSH').casefold()
    psh = next((p for p in path.parent.iterdir() if p.name.casefold() == wanted), None)
    if psh is None:
        raise ValueError("Missing companion texture page: " + path.stem + suffix + ".PSH")
    rects = _read_shape_rects(str(psh))
    needed = {i & 7 for i in ring if i < 16} if horizon_on else set()
    if sky_on and sky_type == 1:
        needed.update(8 + (i & 3) for i in cloud_indices[:16])
    if not needed <= rects.keys():
        raise ValueError("The PSH is missing horizon or cloud texture tiles")
    image = _read_track_psh_atlas(str(psh)) if needed else None
    if needed and image is None:
        raise ValueError("Could not decode the horizon PSH")
    verts, faces, face_data = [], [], []

    def point(a, y, scale=1):
        horizontal = math.sqrt(max(0, 1 - y*y))
        return (radius*scale*math.sin(a)*horizontal, radius*scale*y,
                radius*scale*math.cos(a)*horizontal)

    def quad(points, tile, colors, flip=False, indices=None):
        if indices is None:
            first = len(verts)
            verts.extend(points)
            indices = (first, first+1, first+2, first+3)
        faces.append(indices)
        uv = [(0, 0), (1, 0), (1, 1), (0, 1)]
        if tile is not None:
            x,y,w,h = rects[tile]
            aw,ah = image.size
            uv = [((x+0.5+(1-u if flip else u)*(w-1))/aw,
                   1-(y+0.5+(1-v)*(h-1))/ah) for u,v in uv]
        face_data.append((tile, uv, colors))

    def tint(front, back, column, textured):
        weight = min(column, 16-column)
        scale = 128.0 if textured else 255.0
        return tuple(max(0, (a + int((b-a)/8)*weight)/scale)
                     for a,b in zip(spec[front:front+3],spec[back:back+3])) + (1.0,)

    if sky_on:
        for i in range(4):
            low, high = (math.sin(math.atan2(math.sin(latitudes[k]*turns)+sky_offset,
                                            math.cos(latitudes[k]*turns))) for k in (i,i+1))
            for j in range(16):
                a,b = ((k*4096-sun_angle+16384)*turns for k in (j,j+1))
                def sky_color(row,col):
                    if sky_type == 1 and not flags & 0x20:
                        row,col = 0,0
                    return tint(96+row*4,116+row*4,col,sky_type == 1)
                cloud = cloud_indices[i*4+j%4]
                tile = 8+(cloud&3) if sky_type == 1 else None
                quad([point(a,low),point(b,low),point(b,high),point(a,high)],tile,
                     [sky_color(i,j),sky_color(i,j+1),sky_color(i+1,j+1),sky_color(i+1,j)],cloud>=4)
    if horizon_on:
        low = math.sin(math.atan2(bottom, 32000))
        high = math.sin(math.atan2(bottom + height, 32000))
        first = len(verts)
        for j in range(16):
            azimuth = (angle + j * 4096) * turns
            verts.extend((point(azimuth, low, .995), point(azimuth, high, .995)))
        for j,i in enumerate(ring):
            if i>=16:
                continue
            tile=i&7
            left = first + j * 2
            right = first + ((j + 1) % 16) * 2
            quad(None, tile, [tint(56,64,j,True),tint(56,64,j+1,True),
                             tint(60,68,j+1,True),tint(60,68,j,True)], i>=8,
                 (left, right, right + 1, left + 1))
    if not faces:
        raise ValueError("The selected preset disables both the horizon and sky")
    mesh=bpy.data.meshes.new(name)
    mesh.from_pydata(verts,[],faces)
    mesh.transform(axis)
    mesh.update()
    uv_layer=mesh.uv_layers.new(name="UVMap")
    colors=mesh.color_attributes.new(name="Sky tint",type='FLOAT_COLOR',domain='CORNER')
    layers=mesh.attributes.new(name="NFS horizon layer",type='INT',domain='FACE')
    slots={}
    for polygon,(tile,coords,shade) in zip(mesh.polygons,face_data):
        if tile not in slots:
            slots[tile]=len(mesh.materials)
            # Keep the original attribute intact so Original can be restored at export.
            override = _tint_override(tint_mode, tint_scope, tint_rgb, tile is not None and tile < 8)
            mesh.materials.append(_material("Sky gradient" if tile is None else f"Horizon tile {tile:02d}",
                                            image if tile is not None else None, override))
        polygon.material_index=slots[tile]
        layers.data[polygon.index].value = int(tile is not None and tile < 8)
        for loop,corner in zip(polygon.loop_indices,range(4)):
            uv_layer.data[loop].uv=coords[corner]
            colors.data[loop].color=shade[corner]
    return mesh


def import_horizon(context, filepath, variant, radius, night_disk="ORIGINAL",
                   tint_mode="ORIGINAL", tint_scope="ALL", tint_rgb=(1, 1, 1), panorama=False):
    path = Path(filepath)
    data = path.read_bytes()
    base = 8 + int(variant) * 0x108
    if len(data) < base + 0x108 or struct.unpack_from('<I', data, 4)[0] <= int(variant):
        raise ValueError("This BIN does not contain the selected track sky preset")
    spec = data[base:base + 0x108]
    _, weather, _, sky_on = struct.unpack_from('<4h', spec)
    name = path.stem.upper() + " Horizon"
    axis = _track_axis()
    flags = struct.unpack_from('<i', spec, 92)[0]
    if panorama:
        mesh = _panorama_mesh(name, radius, _tint_override(tint_mode, tint_scope, tint_rgb, False))
    else:
        mesh = _stock_mesh(path, variant, spec, radius, name, axis, tint_mode, tint_scope, tint_rgb)
    obj=bpy.data.objects.new(name,mesh)
    context.collection.objects.link(obj)
    obj["nfs_horizon_source"]=str(path)
    obj["nfs_horizon_preset"]=int(variant)
    obj["nfs_tint_mode"] = tint_mode
    obj["nfs_tint_scope"] = tint_scope
    obj["nfs_tint_rgb"] = list(tint_rgb)
    force_moon = int(variant) in (1, 3) and night_disk == "MOON"
    if sky_on:
        _import_celestial(context, obj, spec, path.parent, axis, radius, flags, weather, force_moon)
    if panorama:
        obj["nfs_panorama"] = True
        obj.select_set(True)
        context.view_layer.objects.active = obj
    return obj


def _sun_direction(obj, depsgraph):
    suns = [child for child in obj.children if child.get("nfs_horizon_sun")]
    if not suns:
        return None
    if len(suns) > 1:
        raise ValueError("Keep only one sun under the horizon")
    sun = suns[0].evaluated_get(depsgraph)
    center = Vector((0, 0, 0))
    if sun.type == 'MESH':
        if not sun.data.vertices:
            raise ValueError("Empty sun mesh")
        center = sum((v.co for v in sun.data.vertices), center) / len(sun.data.vertices)
    # Older sunset previews store their initial position in the quad vertices.
    initial = Vector(sun.get("nfs_initial_sun", center))
    position = sun.matrix_world @ center
    if position.length < 1e-5:
        raise ValueError("Move the sun away from the sky origin")
    if (position.normalized() - initial.normalized()).length < 1e-5:
        return None
    direction = _track_axis().inverted().to_3x3() @ position.normalized()
    return tuple(round(component * 1000) for component in direction)


def _extended_sky_tint(obj, mesh, layers, transform):
    # Rebuild the five original latitude bands over the edited dome.
    source = Path(obj.get("nfs_horizon_source", ""))
    if not source.is_file():
        return {}
    base = 8 + int(obj.get("nfs_horizon_preset", 0)) * 0x108
    spec = source.read_bytes()[base:base + 0x108]
    if len(spec) < 0x108:
        return {}
    kind, flags = struct.unpack_from("<2i", spec, 88)
    turns = math.tau / 65536
    sun = struct.unpack_from("<i", spec, 140)[0] * turns
    offset = struct.unpack_from("<i", spec, 192)[0] / 1000
    angles = struct.unpack_from("<5i", spec, 216) if flags & 0x80 else [
        i * (2048 if flags & 2 and i < 4 else 4096) for i in range(5)]
    bands = [math.asin(math.sin(math.atan2(math.sin(a*turns)+offset,
                                           math.cos(a*turns)))) for a in angles]
    if any(b <= a for a, b in zip(bands, bands[1:])):
        return {}
    directions = {}
    for face in mesh.polygons:
        if layers and layers.domain == 'FACE' and layers.data[face.index].value:
            continue
        for index in face.vertices:
            if index not in directions:
                x, y, z = transform @ mesh.vertices[index].co
                directions[index] = (math.atan2(y, math.hypot(x, z)), math.atan2(x, z))
    if not directions:
        return {}
    low = min(v[0] for v in directions.values())
    high = max(v[0] for v in directions.values())
    if high-low < 1e-5 or (low >= bands[0]-1e-5 and high <= bands[-1]+1e-5):
        return {}
    def row_color(row, weight):
        if kind == 1 and not flags & 0x20:
            row, weight = 0, 0
        start = 96 + 4*row
        scale = 128 if kind == 1 else 255
        return [(spec[k] + int((spec[k+20]-spec[k])/8)*weight)/scale
                for k in range(start, start+3)]
    result = {}
    for index, (latitude, longitude) in directions.items():
        lat = bands[0] + (latitude-low)/(high-low)*(bands[-1]-bands[0])
        row = next((i for i in range(3) if lat <= bands[i+1]), 3)
        fraction = (lat-bands[row])/(bands[row+1]-bands[row])
        col = ((longitude+sun-math.pi/2)*16/math.tau) % 16
        weight = min(col, 16-col)
        if abs(math.cos(latitude)) < 1e-5:
            weight = 4
        result[index] = tuple(a+(b-a)*fraction for a,b in
                              zip(row_color(row, weight), row_color(row+1, weight)))
    return result


def export_horizon(obj, depsgraph, destination, tint_mode=None, tint_scope=None, tint_rgb=None):
    if tint_mode is None:
        tint_mode = obj.get("nfs_tint_mode", "ORIGINAL")
    if tint_scope is None:
        tint_scope = obj.get("nfs_tint_scope", "ALL")
    if tint_rgb is None:
        tint_rgb = obj.get("nfs_tint_rgb", (1, 1, 1))
    evaluated = obj.evaluated_get(depsgraph)
    mesh = evaluated.to_mesh()
    if mesh is None:
        raise ValueError("The selected object has no exportable mesh")
    try:
        mesh.calc_loop_triangles()
        if not 0 < len(mesh.loop_triangles) <= 100000:
            raise ValueError("The sky mesh must contain 1 to 100000 triangles")
        uv = mesh.uv_layers.active
        if uv is None:
            raise ValueError("The sky mesh needs an active UV map")
        tints = mesh.color_attributes.get("Sky tint")
        layers = mesh.attributes.get("NFS horizon layer")
        transform = _track_axis().inverted() @ evaluated.matrix_world
        projected = _extended_sky_tint(obj, mesh, layers, transform) if tint_mode == "ORIGINAL" else {}
        images, image_ids, material_info = [], {}, {}

        def image_index(image):
            if image is None:
                return 0xffffffff
            if image not in image_ids:
                if len(images) >= 16:
                    raise ValueError("The horizon supports up to 16 different images")
                image_ids[image] = len(images)
                images.append(image)
            return image_ids[image]

        vertices, spans = bytearray(), []
        for tri in mesh.loop_triangles:
            slot = tri.material_index
            if slot not in material_info:
                mat = mesh.materials[slot] if slot < len(mesh.materials) else None
                nodes = mat.node_tree.nodes if mat and mat.use_nodes and mat.node_tree else ()
                sources = {n.image for n in nodes if n.type == 'TEX_IMAGE' and n.image}
                if len(sources) > 1:
                    raise ValueError(f"{mat.name}: use one Image Texture per horizon material")
                image = next(iter(sources), None)
                # Compatibility with horizons imported before the face attribute existed.
                name = mat.name.split('.')[0] if mat else ""
                tile = name.removeprefix("Horizon tile ")
                material_info[slot] = (
                    image_index(image),
                    int(tile.isdecimal() and int(tile) < 8),
                    tuple(mat.diffuse_color) if mat else (1, 1, 1, 1),
                )
            image_id, fallback_layer, color = material_info[slot]
            layer = int(bool(layers.data[tri.polygon_index].value)) if layers and layers.domain == 'FACE' else fallback_layer
            if spans and spans[-1][2:] == [image_id, layer]:
                spans[-1][1] += 3
            else:
                spans.append([len(vertices) // 40, 3, image_id, layer])
            # An untextured sky uses vertex RGB as its actual gradient.
            override = None if image_id == 0xffffffff else _tint_override(tint_mode, tint_scope, tint_rgb, layer)
            for li in tri.loops:
                position = transform @ mesh.vertices[mesh.loops[li].vertex_index].co
                shade = tints.data[li].color if tints and tints.domain == 'CORNER' else color
                if projected and not layer and image_id != 0xffffffff:
                    override = projected.get(mesh.loops[li].vertex_index)
                if override is not None:
                    shade = (*override, shade[3])
                values = (*position, 1.0, *uv.data[li].uv, *shade)
                if not all(math.isfinite(x) and abs(x) <= 1e6 for x in values):
                    raise ValueError("The sky mesh contains invalid coordinates, UVs or colors")
                vertices.extend(struct.pack('<10f', *values))
        direction = _sun_direction(obj, depsgraph)
        moon_sources = set()
        sun = False
        for child in obj.children:
            if child.type != 'MESH' or not (child.get("nfs_horizon_sun") or child.get("nfs_horizon_moon")
                                           or child.name.split('.', 1)[0] == "NFS Moon (Preview)"):
                continue
            sun = sun or bool(child.get("nfs_horizon_sun"))
            for slot in child.material_slots:
                mat = slot.material
                if mat and mat.use_nodes and mat.node_tree:
                    moon_sources.update(n.image for n in mat.node_tree.nodes if n.type == 'TEX_IMAGE' and n.image)
        if len(moon_sources) > 1:
            raise ValueError("Use one Image Texture for the celestial object")
        sprite = next(iter(moon_sources), None)
        # Keep the original PSX blend and tint until the sunset is edited.
        if sun and sprite and sprite.get("nfs_stock_sunset") == _sprite_key(sprite):
            sprite = None
        moon_index = image_index(sprite)

        total_bytes = 0
        for image in images:
            width, height = image.size
            total_bytes += width * height * 4
            if not (1 <= width <= 4096 and 1 <= height <= 4096) or total_bytes > 96 * 1024**2:
                raise ValueError("Horizon images must be at most 4096Р В РІР‚СљР Р†Р вЂљРІР‚Сњ4096 and 96 MiB total")
        temp = destination.with_name(destination.name + ".tmp")
        try:
            with temp.open('wb') as stream:
                magic = b'NFSSKY1\0' if moon_index == 0xffffffff else (b'NFSSKY3\0' if sun else b'NFSSKY2\0')
                if direction is not None:
                    if any(c.get("nfs_horizon_moon") for c in obj.children):
                        raise ValueError("Choose either a moon or a moved sun")
                    magic = b'NFSSKY4\0'
                stream.write(struct.pack('<8sIII', magic, len(vertices)//40, len(spans), len(images)))
                if direction is not None:
                    stream.write(struct.pack('<I3i', moon_index, *direction))
                elif moon_index != 0xffffffff:
                    stream.write(struct.pack('<I', moon_index))
                stream.write(vertices)
                for span in spans:
                    stream.write(struct.pack('<4I', *span))
                for image in images:
                    width, height = image.size
                    pixels = np.empty(width * height * 4, dtype=np.float32)
                    image.pixels.foreach_get(pixels)
                    stream.write(struct.pack('<2I', width, height))
                    stream.write(np.rint(np.clip(pixels, 0, 1) * 255).astype(np.uint8).tobytes())
            temp.replace(destination)
        finally:
            if temp.exists():
                temp.unlink()
    finally:
        evaluated.to_mesh_clear()


class IMPORT_OT_nfshs_ps1_horizon(bpy.types.Operator, ImportHelper, _HorizonTint):
    bl_idname="import_scene.nfshs_ps1_horizon"
    bl_label="Import NFS HS PS1 Horizon"
    bl_options={'UNDO'}
    filename_ext=".bin"
    filter_glob: StringProperty(default="*.bin;*.BIN",options={'HIDDEN'})
    variant: EnumProperty(name="Sky preset", items=SKY_PRESETS)
    night_disk: EnumProperty(name="Night sky", default="ORIGINAL", options={'SKIP_SAVE'}, items=[
        ("ORIGINAL", "Original track", "Use the track sunset, moon or empty sky"),
        ("MOON", "Moon", "Use the moon instead of the original night disc")])
    panorama: BoolProperty(name="Full sphere (2:1 panorama)", default=False, options={'SKIP_SAVE'},
        description="Replace the dome and horizon ring with a UV sphere for one equirectangular image")
    radius: FloatProperty(name="Radius",default=320,min=1,soft_max=2000)

    def draw(self, context):
        self.layout.prop(self, "variant")
        self.layout.prop(self, "night_disk")
        self.layout.prop(self, "radius")
        self.layout.prop(self, "panorama")
        self.draw_tint()

    def execute(self, context):
        try:
            import_horizon(context, self.filepath, self.variant, self.radius, self.night_disk,
                           self.tint_mode, self.tint_scope, self.tint_rgb, self.panorama)
        except (OSError,ValueError,struct.error) as error:
            self.report({'ERROR'},str(error))
            return {'CANCELLED'}
        return {'FINISHED'}


class EXPORT_OT_nfshs_ps1_horizon(bpy.types.Operator, ExportHelper, _HorizonTint):
    bl_idname = "export_scene.nfshs_ps1_horizon"
    bl_label = "Export NFS HS PS1 Horizon"
    filename_ext = ".SKY"
    filter_glob: StringProperty(default="*.SKY;*.sky", options={'HIDDEN'})
    variant: EnumProperty(
        name="Sky preset",
        description="Select the game's destination preset for the selected mesh",
        items=SKY_PRESETS,
    )

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == 'MESH' and "nfs_horizon_source" in obj

    def destination(self, context):
        obj = context.active_object
        source = Path(obj["nfs_horizon_source"])
        variant = self.variant if self.properties.is_property_set("variant") else str(obj.get("nfs_horizon_preset", 0))
        folder = Path(self.filepath).parent if self.filepath else source.parent
        return folder / f"{source.stem.upper()}_{variant}.SKY"

    def invoke(self, context, event):
        preset = str(context.active_object.get("nfs_horizon_preset", 0))
        if not self.properties.is_property_set("variant"):
            self.variant = preset if preset in {item[0] for item in SKY_PRESETS} else '0'
        obj = context.active_object
        for key in ("tint_mode", "tint_scope", "tint_rgb"):
            if not self.properties.is_property_set(key) and "nfs_" + key in obj:
                setattr(self, key, obj["nfs_" + key])
        self.filepath = ""
        self.filepath = str(self.destination(context))
        return ExportHelper.invoke(self, context, event)

    def draw(self, context):
        self.layout.prop(self, "variant")
        self.draw_tint()

    def check(self, context):
        if not self.poll(context):
            return False
        destination = str(self.destination(context))
        if self.filepath == destination:
            return False
        self.filepath = destination
        return True

    def execute(self, context):
        destination = self.destination(context)
        if Path(self.filepath).name.casefold() != destination.name.casefold():
            self.report({'ERROR'}, f"Use {destination.name} for the selected sky preset")
            return {'CANCELLED'}
        try:
            obj = context.active_object
            settings = {key: getattr(self, key) for key in ("tint_mode", "tint_scope", "tint_rgb")
                        if self.properties.is_property_set(key)}
            export_horizon(obj, context.evaluated_depsgraph_get(), Path(self.filepath), **settings)
            changed = any(key != "tint_rgb" and obj.get("nfs_" + key) != value
                          for key, value in settings.items())
            if "tint_rgb" in settings:
                changed |= tuple(obj.get("nfs_tint_rgb", (1, 1, 1))) != tuple(settings["tint_rgb"])
            for key, value in settings.items():
                obj["nfs_" + key] = list(value) if key == "tint_rgb" else value
            if changed:
                _refresh_tint(obj)
        except (OSError, ValueError, RuntimeError, struct.error) as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}
        self.report({'INFO'}, f"Exported horizon to {destination.name}")
        return {'FINISHED'}


def menu_import(self, context):
    self.layout.operator(IMPORT_OT_nfshs_ps1_horizon.bl_idname,text="NFS HS PS1 Horizon (.BIN)")


def menu_export(self, context):
    self.layout.operator(EXPORT_OT_nfshs_ps1_horizon.bl_idname, text="NFS HS PS1 Horizon (.SKY)")


def register():
    bpy.utils.register_class(NFS_HorizonSettings)
    bpy.types.Object.nfs_horizon_settings = bpy.props.PointerProperty(type=NFS_HorizonSettings)
    bpy.utils.register_class(NFS_PT_horizon_tint)
    bpy.utils.register_class(IMPORT_OT_nfshs_ps1_horizon)
    bpy.utils.register_class(EXPORT_OT_nfshs_ps1_horizon)
    bpy.types.TOPBAR_MT_file_import.append(menu_import)
    bpy.types.TOPBAR_MT_file_export.append(menu_export)


def unregister():
    bpy.utils.unregister_class(NFS_PT_horizon_tint)
    del bpy.types.Object.nfs_horizon_settings
    bpy.utils.unregister_class(NFS_HorizonSettings)
    bpy.types.TOPBAR_MT_file_export.remove(menu_export)
    bpy.types.TOPBAR_MT_file_import.remove(menu_import)
    bpy.utils.unregister_class(EXPORT_OT_nfshs_ps1_horizon)
    bpy.utils.unregister_class(IMPORT_OT_nfshs_ps1_horizon)
