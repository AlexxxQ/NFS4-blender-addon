"""Import the track's horizon ring and sky dome as editable inward-facing geometry."""

import math
import struct
from pathlib import Path

import bpy
import numpy as np
from bpy.props import EnumProperty, FloatProperty, StringProperty
from bpy_extras.io_utils import ExportHelper, ImportHelper, axis_conversion
from mathutils import Matrix, Vector

from .import_nfshs_ps1_tracks import _read_shape_rects, _read_track_psh_atlas


SKY_PRESETS = (
    ('0', 'Clear day', ''),
    ('1', 'Clear night', ''),
    ('2', 'Wet day', ''),
    ('3', 'Wet night', ''),
)


def _track_axis():
    return Matrix.Diagonal((-1.0, 1.0, 1.0, 1.0)) @ axis_conversion(
        from_forward='Z', from_up='Y', to_forward='-Y', to_up='Z').to_4x4()


def _material(name, image):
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
        links.new(tint.outputs["Color"], multiply.inputs[2])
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


def _moon_image(folder):
    psh = next((p for p in folder.iterdir() if p.name.casefold() == "zsfx.psh"), None)
    if psh is None:
        return None
    # Effect shapes share VRAM positions and are uploaded on demand
    moon = _read_track_psh_atlas(str(psh), shape_name=b"MONF")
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


def _import_celestial(context, parent, spec, folder, axis, radius, flags, weather):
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
    if flags & 0x08 and not weather:
        moon = _moon_image(folder)
        if moon is not None:
            azimuth, height = struct.unpack_from('<2i', spec, 148)
            height += struct.unpack_from('<i', spec, 192)[0]
            angle = azimuth * turns
            direction = Vector((math.cos(angle), height / 1000, math.sin(angle)))
            center = axis @ (direction.normalized() * distance)
            preview = _celestial_preview(context.collection, parent, "NFS Moon (Preview)",
                                         [(center, distance * .055, 1.0)], moon)
            preview["nfs_horizon_moon"] = True


def import_horizon(context, filepath, variant, radius):
    path = Path(filepath)
    data = path.read_bytes()
    base = 8 + int(variant) * 0x108
    if len(data) < base + 0x108 or struct.unpack_from('<I', data, 4)[0] <= int(variant):
        raise ValueError("This BIN does not contain the selected track sky preset")
    spec = data[base:base + 0x108]
    _, weather, horizon_on, sky_on = struct.unpack_from('<4h', spec)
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
    name = path.stem.upper() + " Horizon"
    axis = _track_axis()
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
            mesh.materials.append(_material("Sky gradient" if tile is None else f"Horizon tile {tile:02d}",image if tile is not None else None))
        polygon.material_index=slots[tile]
        layers.data[polygon.index].value = int(tile is not None and tile < 8)
        for loop,corner in zip(polygon.loop_indices,range(4)):
            uv_layer.data[loop].uv=coords[corner]
            colors.data[loop].color=shade[corner]
    obj=bpy.data.objects.new(name,mesh)
    context.collection.objects.link(obj)
    obj["nfs_horizon_source"]=str(path)
    obj["nfs_horizon_preset"]=int(variant)
    if sky_on and flags & 0x18:
        _import_celestial(context, obj, spec, path.parent, axis, radius, flags, weather)
    return obj


def export_horizon(obj, depsgraph, destination):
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
            for li in tri.loops:
                position = transform @ mesh.vertices[mesh.loops[li].vertex_index].co
                shade = tints.data[li].color if tints and tints.domain == 'CORNER' else color
                values = (*position, 1.0, *uv.data[li].uv, *shade)
                if not all(math.isfinite(x) and abs(x) <= 1e6 for x in values):
                    raise ValueError("The sky mesh contains invalid coordinates, UVs or colors")
                vertices.extend(struct.pack('<10f', *values))
        moon_sources = set()
        for child in obj.children:
            if child.type != 'MESH' or not (child.get("nfs_horizon_moon")
                                           or child.name.split('.', 1)[0] == "NFS Moon (Preview)"):
                continue
            for slot in child.material_slots:
                mat = slot.material
                if mat and mat.use_nodes and mat.node_tree:
                    moon_sources.update(n.image for n in mat.node_tree.nodes if n.type == 'TEX_IMAGE' and n.image)
        if len(moon_sources) > 1:
            raise ValueError("Use one Image Texture for the moon object")
        moon_index = image_index(next(iter(moon_sources), None))

        total_bytes = 0
        for image in images:
            width, height = image.size
            total_bytes += width * height * 4
            if not (1 <= width <= 4096 and 1 <= height <= 4096) or total_bytes > 96 * 1024**2:
                raise ValueError("Horizon images must be at most 4096×4096 and 96 MiB total")
        temp = destination.with_name(destination.name + ".tmp")
        try:
            with temp.open('wb') as stream:
                magic = b'NFSSKY1\0' if moon_index == 0xffffffff else b'NFSSKY2\0'
                stream.write(struct.pack('<8sIII', magic, len(vertices)//40, len(spans), len(images)))
                if moon_index != 0xffffffff:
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


class IMPORT_OT_nfshs_ps1_horizon(bpy.types.Operator, ImportHelper):
    bl_idname="import_scene.nfshs_ps1_horizon"
    bl_label="Import NFS HS PS1 Horizon"
    bl_options={'UNDO'}
    filename_ext=".bin"
    filter_glob: StringProperty(default="*.bin;*.BIN",options={'HIDDEN'})
    variant: EnumProperty(name="Sky preset", items=SKY_PRESETS)
    radius: FloatProperty(name="Radius",default=320,min=1,soft_max=2000)

    def execute(self, context):
        try:
            import_horizon(context,self.filepath,self.variant,self.radius)
        except (OSError,ValueError,struct.error) as error:
            self.report({'ERROR'},str(error))
            return {'CANCELLED'}
        return {'FINISHED'}


class EXPORT_OT_nfshs_ps1_horizon(bpy.types.Operator, ExportHelper):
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
        self.filepath = ""
        self.filepath = str(self.destination(context))
        return ExportHelper.invoke(self, context, event)

    def draw(self, context):
        self.layout.prop(self, "variant")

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
            export_horizon(context.active_object, context.evaluated_depsgraph_get(), Path(self.filepath))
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
    bpy.utils.register_class(IMPORT_OT_nfshs_ps1_horizon)
    bpy.utils.register_class(EXPORT_OT_nfshs_ps1_horizon)
    bpy.types.TOPBAR_MT_file_import.append(menu_import)
    bpy.types.TOPBAR_MT_file_export.append(menu_export)


def unregister():
    bpy.types.TOPBAR_MT_file_export.remove(menu_export)
    bpy.types.TOPBAR_MT_file_import.remove(menu_import)
    bpy.utils.unregister_class(EXPORT_OT_nfshs_ps1_horizon)
    bpy.utils.unregister_class(IMPORT_OT_nfshs_ps1_horizon)
