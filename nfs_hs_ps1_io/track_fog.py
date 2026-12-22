"""Track fog in the four weather records of ZTRxx.BIN."""
from pathlib import Path
import re
import struct

import bpy
from bpy.props import EnumProperty, BoolProperty, FloatProperty, FloatVectorProperty, IntProperty, PointerProperty, StringProperty
from bpy_extras.io_utils import ExportHelper

from . import track_lighting
from .menu_assets import _write_atomic

TREE = 'nfs_fog_preview'
ORIGINAL = 'nfs_fog_imported'
KEYS = 'nfs_fog_keys'
VARIANTS = ('Clear day', 'Clear night', 'Wet day', 'Wet night')


def location(root):
    path = Path(root['nfs_track_source'])
    match = re.fullmatch(r'(ZTR[0-9]{2})([NWS]?)', path.stem.upper())
    if not match:
        raise ValueError('Expected ZTRxx, ZTRxxN, ZTRxxW or ZTRxxS')
    return path.with_name(match[1] + '.BIN'), ('', 'N', 'W', 'S').index(match[2])


def record(data, variant):
    if len(data) < 8:
        raise ValueError('Truncated track BIN')
    version, count = struct.unpack_from('<ii', data)
    if version != 108 or not variant < count or len(data) < 8 + count * 264:
        raise ValueError('Unsupported or incomplete track BIN')
    offset = 8 + variant * 264
    enabled, = struct.unpack_from('<h', data, offset)
    values = struct.unpack_from('<i3Bxii', data, offset + 16)
    return offset, (enabled, *values)


def values(root):
    s = root.nfs_track_fog
    raw = root[ORIGINAL]
    # Some disabled night presets store 1000. The game masks the shift to 5 bits.
    exponent = raw[6] if s.falloff == (raw[6] & 31) else s.falloff
    return (int(s.enabled), round(s.density * 65536), *(round(c*255) for c in s.color),
            raw[5] if KEYS in root else s.start, exponent)


PROFILE = 'nfs_fog_distances'
BACKUP = 'nfs_fog_backup'
START = 'nfs_fog_chunk_start'


def interpolate(keys, count, pos):
    # Fog::Update uses integer division towards zero, including the lap wrap.
    pairs = sorted(zip(keys[::2], keys[1::2]))
    for (a, x), (b, y) in zip(pairs, pairs[1:] + [(pairs[0][0]+count, pairs[0][1])]):
        at = pos + count if pos < pairs[0][0] else pos
        if a <= at < b:
            return x + int((at-a)*(y-x)/(b-a))
    raise ValueError('Invalid fog key positions')


def add_profile(root):
    from . import import_nfshs_ps1_tracks as track
    from mathutils import Matrix, Vector
    from mathutils.kdtree import KDTree
    data = Path(root['nfs_track_source']).read_bytes()
    persistent = track._first(list(track._groups(data, 0, len(data))), 0x21)
    group = track._first(track._children(data, persistent), 15) if persistent else None
    if not group or group[3] <= 0 or group[2] < 16 + 32*group[3]:
        return
    count = group[3]
    scale = root['nfs_track_scale']
    axes = root['nfs_track_axes']
    matrix = Matrix([axes[j:j+4] for j in range(0,16,4)])
    nearest = KDTree(count)
    chunks = {}
    for i in range(count):
        x,y,z,chunk = struct.unpack_from('<3i16xB', data, group[1]+16+32*i)
        nearest.insert(matrix @ (Vector((x,y,z)) * (scale/1024)), i)
        chunks.setdefault(chunk, []).append(i)
    nearest.balance()
    keys = list(root[KEYS])
    profile = [interpolate(keys, count, i) for i in range(count)]
    for obj in root.all_objects:
        if obj.type != 'MESH':
            continue
        indices = chunks.get(obj.get('nfs_track_chunk'))
        i = indices[len(indices)//2] if indices else nearest.find(obj.matrix_world.translation)[1]
        obj['nfs_fog_slice'] = i
        obj[START] = float(max(0, profile[i]) * scale * 8)
    root[PROFILE] = profile
    tree = root[TREE]
    attr = tree.nodes.new('ShaderNodeAttribute')
    attr.attribute_type = 'OBJECT'
    attr.attribute_name = START
    attr.location = (-1120, 610)
    mix = tree.nodes.new('ShaderNodeMixRGB')
    mix.name = 'Chunk distance'
    mix.location = (-860, 610)
    tree.links.new(attr.outputs['Fac'], mix.inputs[2])
    tree.links.new(mix.outputs[0], tree.nodes['Start'].inputs[1])


def init_preview(root):
    path, variant = location(root)
    backup = path.with_suffix('.BIN.pre-fog.bak')
    if backup.is_file():
        try:
            root[BACKUP] = list(record(backup.read_bytes(), variant)[1])
        except (ValueError, OSError):
            pass
    if KEYS in root and PROFILE not in root:
        add_profile(root)
    root['nfs_fog_profile_ready'] = True
    refresh(root.nfs_track_fog, None)


def preview_start(s):
    root = s.id_data
    keys = root.get(KEYS)
    if not keys:
        return root[BACKUP][5] if s.backup and BACKUP in root else s.start
    if PROFILE in root and s.mode == 'SLICE':
        return root[PROFILE][min(s.road_slice, len(root[PROFILE])-1)]
    return keys[min(s.section, len(keys)//2-1)*2+1]


def refresh(s, context):
    root = s.id_data
    tree = root.get(TREE)
    if not tree:
        return
    start = max(0, preview_start(s)) * 8 * root['nfs_track_scale']
    nodes = tree.nodes
    if 'Chunk distance' in nodes:
        mix = nodes['Chunk distance']
        mix.inputs[0].default_value = float(s.mode == 'CHUNKS')
        mix.inputs[1].default_value = (start, start, start, 1)
    else:
        nodes['Start'].inputs[1].default_value = start
    density, color, power = s.density if s.enabled else 0, s.color, s.falloff
    if s.backup and BACKUP in root:
        enabled, amount, r,g,b, _, exponent = root[BACKUP]
        density = amount/65536 if enabled else 0
        color = (r/255, g/255, b/255)
        power = exponent & 31
    nodes['Slope'].inputs[1].default_value = 16 / (120 * (1 << power) * root['nfs_track_scale'])
    nodes['Density'].inputs[1].default_value = density
    nodes['Fog mix'].inputs[2].default_value = (*color, 1)


def slice_changed(s, context):
    limit = len(s.id_data.get(PROFILE, (0,))) - 1
    if s.road_slice > limit:
        s.road_slice = limit
    else:
        refresh(s, context)


def section_changed(s, context):
    keys = s.id_data.get(KEYS)
    if keys and s.section >= len(keys)//2:
        s.section = len(keys)//2-1
    else:
        refresh(s, context)


def enable(s, context):
    if s.enabled and s.density == 0:
        s.density = .5
    refresh(s, context)


class NFS_TrackFog(bpy.types.PropertyGroup):
    enabled: BoolProperty(name="Enable Fog", update=enable)
    color: FloatVectorProperty(name="Fog Color", size=3, subtype='COLOR_GAMMA', min=0, max=1, update=refresh)
    density: FloatProperty(name="Density", min=0, max=1, precision=4, update=refresh,
                           description="Maximum fraction of fog color at long range")
    start: IntProperty(name="Start Distance", min=0, max=32767, update=refresh,
                       description="Game distance units. One unit equals eight track coordinates")
    falloff: IntProperty(name="Falloff Exponent", min=0, max=31, soft_min=6, soft_max=13, update=refresh,
                         description="Increase by one to double the distance to maximum density")
    backup: BoolProperty(name="Preview Pre-export Fog", update=refresh,
                         description="Compare with the first BIN backup without changing export settings")
    mode: EnumProperty(name="Preview", default='CHUNKS', update=refresh, items=[
        ('CHUNKS', "Per Chunk", "Show each chunk with the start distance at its middle road slice"),
        ('SLICE', "Camera Slice", "Apply the camera road slice to the entire view as in game"),
        ('KEY', "Manual Key", "Apply one FOG key to the entire view")])
    road_slice: IntProperty(name="Camera Slice", min=0, update=slice_changed)
    section: IntProperty(name="Preview Key", min=0, max=30, update=section_changed)


def shader(root):
    tree = bpy.data.node_groups.new(root.name + ' Fog', 'ShaderNodeTree')
    root[TREE] = tree
    for direction in ('INPUT', 'OUTPUT'):
        tree.interface.new_socket(name='Color', in_out=direction, socket_type='NodeSocketColor')
    def node(kind, x, y):
        n = tree.nodes.new(kind)
        n.location = (x, y)
        return n
    link = tree.links.new
    distance = node('ShaderNodeCameraData', -850, 300).outputs['View Distance']
    # HD_FOG_BODY_GLSL clamps the distance ramp before applying contrast.
    for i, (name, operation) in enumerate((('Start','SUBTRACT'), ('Slope','MULTIPLY'), ('Density','MULTIPLY'))):
        n = node('ShaderNodeMath', -620+i*190, 300)
        n.operation = operation
        n.name = name
        n.use_clamp = name == 'Slope'
        link(distance, n.inputs[0])
        distance = n.outputs[0]
    # Blend in encoded RGB like the game, then return to Blender's linear space.
    encode = node('ShaderNodeGamma', -240, 20)
    encode.inputs[1].default_value = 1/2.2
    link(node('NodeGroupInput', -460, 20).outputs[0], encode.inputs[0])
    mix = node('ShaderNodeMixRGB', 0, 220)
    mix.name = 'Fog mix'
    link(distance, mix.inputs[0])
    link(encode.outputs[0], mix.inputs[1])
    decode = node('ShaderNodeGamma', 210, 220)
    decode.inputs[1].default_value = 2.2
    link(mix.outputs[0], decode.inputs[0])
    link(decode.outputs[0], node('NodeGroupOutput', 420, 220).inputs[0])
    return tree


def reset(root):
    enabled, contrast, r, g, b, start, exponent = root[ORIGINAL]
    s = root.nfs_track_fog
    s.enabled = bool(enabled)
    s.density = contrast / 65536
    s.color = (r/255, g/255, b/255)
    s.start = start
    s.falloff = exponent & 31
    s.section = 0


def setup(root, materials):
    path, variant = location(root)
    _, original = record(path.read_bytes(), variant)
    root[ORIGINAL] = list(original)
    keyfile = Path(root['nfs_track_source']).with_suffix('.FOG')
    if keyfile.is_file():
        data = keyfile.read_bytes()
        count = int.from_bytes(data[:4], 'little')
        if 1 < count < 32 and len(data) >= 4 + 8*count:
            root[KEYS] = list(struct.unpack_from(f'<{2*count}i', data, 4))
    tree = shader(root)
    reset(root)
    init_preview(root)
    for mat in materials:
        if not mat or not mat.node_tree:
            continue
        nodes = mat.node_tree.nodes
        if not any(n.type == 'GROUP' and n.node_tree == root[track_lighting.GROUP] for n in nodes):
            continue
        emission = next((n for n in nodes if n.type == 'EMISSION'), None)
        if not emission or not emission.inputs[0].is_linked:
            continue
        old = emission.inputs[0].links[0].from_socket
        fog = nodes.new('ShaderNodeGroup')
        fog.node_tree = tree
        fog.location = emission.location.copy()
        for n in nodes:
            if n != fog and n.location.x >= fog.location.x:
                n.location.x += 220
        mat.node_tree.links.new(old, fog.inputs[0])
        mat.node_tree.links.new(fog.outputs[0], emission.inputs[0])


def prepare(root, destination, explicit=False):
    if ORIGINAL not in root:
        return
    src, variant = location(root)
    path = destination.with_name(src.name)
    desired = values(root)
    original = tuple(root[ORIGINAL])
    last = tuple(root.get('nfs_fog_last', original))
    if not explicit and desired == original == last:
        return
    exists = path.is_file()
    before = (path if exists else src).read_bytes()
    offset, current = record(before, variant)
    if exists and current == desired:
        return
    if not explicit and current not in (original, last, desired):
        raise ValueError(f'{path.name}: fog changed externally. Reimport or use Export Fog Only to replace it.')
    data = bytearray(before)
    struct.pack_into('<h', data, offset, desired[0])
    # Preserve the fourth CVECTOR byte and the other presets, including extra records.
    struct.pack_into('<i3B', data, offset+16, *desired[1:5])
    struct.pack_into('<ii', data, offset+24, *desired[5:])
    return path, before if exists else None, bytes(data), desired


def commit(root, plan):
    if not plan:
        return
    path, before, data, desired = plan
    if (path.read_bytes() if path.exists() else None) != before:
        raise ValueError(f'{path.name} changed while exporting')
    backup = path.with_suffix('.BIN.pre-fog.bak')
    if before is not None and not backup.exists():
        _write_atomic(backup, before)
    _write_atomic(path, data)
    root['nfs_fog_last'] = list(desired)


def write_track(root, destination, payload):
    plan = prepare(root, destination)
    if not plan:
        _write_atomic(destination, payload)
        return
    previous = destination.read_bytes() if destination.exists() else None
    _write_atomic(destination, payload)
    try:
        commit(root, plan)
    except Exception:
        if previous is None:
            destination.unlink(missing_ok=True)
        else:
            _write_atomic(destination, previous)
        raise


class NFS_OT_chunk_fog(bpy.types.Operator):
    bl_idname = 'nfs.chunk_fog'
    bl_label = 'Preview from Selected Chunk'
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        root = track_lighting.collection(context)
        return root is not None and ORIGINAL in root

    def execute(self, context):
        root = track_lighting.collection(context)
        if not root.get('nfs_fog_profile_ready'):
            init_preview(root)
        elif context.active_object and 'nfs_fog_slice' in context.active_object:
            s = root.nfs_track_fog
            s.road_slice = context.active_object['nfs_fog_slice']
            s.mode = 'SLICE'
        return {'FINISHED'}


class NFS_OT_load_fog(bpy.types.Operator):
    bl_idname = 'nfs.load_track_fog'
    bl_label = 'Load Fog from BIN'
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        root = track_lighting.collection(context)
        return root is not None and track_lighting.GROUP in root

    def execute(self, context):
        root = track_lighting.collection(context)
        try:
            if ORIGINAL not in root:
                setup(root, {m for obj in root.all_objects if obj.type == 'MESH' for m in obj.data.materials})
            else:
                reset(root)
        except (ValueError, OSError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NFS_OT_export_fog(bpy.types.Operator, ExportHelper):
    bl_idname = 'export_scene.nfs_track_fog'
    bl_label = 'Export Fog Only'
    filename_ext = '.BIN'
    filter_glob: StringProperty(default='*.BIN', options={'HIDDEN'})

    @classmethod
    def poll(cls, context):
        root = track_lighting.collection(context)
        return root is not None and ORIGINAL in root

    def invoke(self, context, event):
        self.filepath = str(location(track_lighting.collection(context))[0])
        return ExportHelper.invoke(self, context, event)

    def execute(self, context):
        root = track_lighting.collection(context)
        try:
            dest = Path(self.filepath)
            path, index = location(root)
            if dest.name.upper() != path.name:
                raise ValueError(f'Export as {path.name}')
            commit(root, prepare(root, dest, explicit=True))
            self.report({'INFO'}, f'{path.name} · {VARIANTS[index]} fog exported')
            return {'FINISHED'}
        except (OSError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class NFS_PT_track_fog(bpy.types.Panel):
    bl_label = 'Track Fog'
    bl_idname = 'NFS_PT_track_fog'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'NFS4'

    @classmethod
    def poll(cls, context):
        root = track_lighting.collection(context)
        return root is not None and track_lighting.GROUP in root

    def draw(self, context):
        root = track_lighting.collection(context)
        layout = self.layout
        if ORIGINAL not in root:
            layout.operator('nfs.load_track_fog')
            return
        s = root.nfs_track_fog
        path, variant = location(root)
        layout.label(text=f'{path.name} · {VARIANTS[variant]}')
        if not root.get('nfs_fog_profile_ready'):
            layout.operator('nfs.chunk_fog', text='Load Chunk Preview')
        if BACKUP in root:
            layout.prop(s, 'backup')
            if s.backup:
                layout.label(text='Preview only · Export uses edits', icon='INFO')
                if not root[BACKUP][0]:
                    layout.label(text='Fog disabled in backup')
        layout.prop(s, 'enabled')
        layout.prop(s, 'color')
        layout.label(text='#%02X%02X%02X' % tuple(round(c*255) for c in s.color))
        layout.prop(s, 'density', slider=True)
        if KEYS in root:
            keys = root[KEYS]
            index = min(s.section, len(keys)//2-1)
            if PROFILE in root:
                layout.prop(s, 'mode')
                obj = context.active_object
                if obj and 'nfs_fog_slice' in obj:
                    pos = obj['nfs_fog_slice']
                    layout.label(text=f"Slice {pos} · Start {root[PROFILE][pos]}")
                    layout.operator('nfs.chunk_fog')
                if s.mode == 'SLICE':
                    layout.prop(s, 'road_slice')
            if PROFILE not in root or s.mode == 'KEY':
                layout.prop(s, 'section')
                layout.label(text=f'Key {index} / {len(keys)//2-1} · Slice {keys[index*2]}')
        else:
            layout.label(text='One fog preset for all chunks')
            layout.prop(s, 'start')
        layout.prop(s, 'falloff')
        if s.enabled and s.density > 0 and not s.backup:
            if PROFILE in root and s.mode == 'CHUNKS':
                layout.label(text='Start range: %d – %d' % (min(root[PROFILE]), max(root[PROFILE])))
            else:
                near = max(0, preview_start(s)) * 8 * root['nfs_track_scale']
                far = near + 7.5 * (1 << s.falloff) * root['nfs_track_scale']
                layout.label(text=f'Fog ramp: {near:.2f} – {far:.2f} Blender units')
        if context.space_data.shading.type not in {'MATERIAL','RENDERED'}:
            layout.label(text='Use Material Preview or Rendered', icon='INFO')
        layout.operator('nfs.load_track_fog', text='Reset to Imported Fog')
        layout.operator('export_scene.nfs_track_fog', icon='EXPORT')


classes = (NFS_TrackFog, NFS_OT_chunk_fog, NFS_OT_load_fog, NFS_OT_export_fog, NFS_PT_track_fog)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Collection.nfs_track_fog = PointerProperty(type=NFS_TrackFog)


def unregister():
    del bpy.types.Collection.nfs_track_fog
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
