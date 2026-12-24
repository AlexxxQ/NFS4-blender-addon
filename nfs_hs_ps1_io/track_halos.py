"""Static GRP glare sources and optional HD light overrides."""
import math
import struct
import zlib
from pathlib import Path

import bpy
import numpy as np
from bpy.props import BoolProperty, EnumProperty, FloatProperty, FloatVectorProperty, PointerProperty, StringProperty
from bpy_extras.io_utils import ExportHelper
from mathutils import Matrix, Vector
from . import track_lighting
from .menu_assets import _write_atomic

HEADER = struct.Struct('<8sIII')
ROW = struct.Struct('<4I17f')
MAGIC = b'NFS4LGT1'
CUSTOM = 0xffffffff
# Packed RGB and nominal sprite scale from Flare::gType
STYLES = ((8421504, 1024), (3158064, 0), (526440, 1), (8421504, 0), (4222912, 0), (4222912, 0), (7368816, 0), (526464, 0), (526464, 0), (557184, 0), (8390664, 0), (3158064, 0), (526440, 2), (8421504, 1), (4222912, 1), (4222912, 1), (7368816, 1), (526464, 1), (526464, 1), (557184, 1), (8390664, 1), (526464, 0), (662658, 675), (48830, 0), (12632256, 770), (3688552, 1795), (6314040, 3594), (2123920, 3594), (2123920, 1281), (6318248, 734), (13158600, 16384), (2123920, 1281), (7572224, 1024), (16711680, 256))
FIELDS = ('kind','mode','original','color','power','radius','falloff','angle','blend','specular','size','glow')
MODES = {'SPEC':4, 'CARS':5, 'WORLD':2, 'FULL':7}


def sources(data):
    from . import import_nfshs_ps1_tracks as track
    chunks = (g for g in track._groups(data, 0, len(data)) if g[0] == 29)
    for chunk, group in enumerate(chunks):
        effects = track._first(track._children(data, group), 10)
        if not effects:
            continue
        _, start, length, count = effects
        if length < 16 + count*16:
            raise ValueError('Truncated GRP effects')
        records = list(struct.iter_unpack('<3ihH', data[start+16:start+16+16*count]))
        for index, (x, y, z, kind, pad) in enumerate(records):
            if kind == 100:
                break
            if (pad and not pad & 0x8000) or not 0 <= kind < len(STYLES):
                continue
            yield (chunk, index, kind), Vector((x,y,z))/1024


def basis(root):
    axes = list(root['nfs_track_axes'])
    return Matrix([axes[j:j+4] for j in range(0,16,4)])


def light(obj):
    if obj and obj.get('nfs_halo_sprite'):
        obj = obj.parent
    return obj if obj and 'nfs_halo_id' in obj else None


def owner(context):
    obj = light(context.active_object)
    return obj.get('nfs_halo_root') if obj else track_lighting.collection(context)


def color(obj):
    s = obj.nfs_halo
    kind = obj['nfs_halo_id'][2]
    if kind >= 0 and s.original:
        word = STYLES[kind][0]
        rgb = [(word >> i) & 255 for i in (0,8,16)]
        return tuple(v/max(1,max(rgb)) for v in rgb)
    return tuple(s.color)


def update(s, context):
    obj = s.id_data
    root = obj.get('nfs_halo_root')
    if not root or obj.get('nfs_halo_busy'):
        return
    lamp = obj.data
    lamp.type = 'SPOT' if s.kind == 'SPOT' else 'POINT'
    lamp = obj.data
    lamp.use_shadow = False
    lamp.color = color(obj)
    lamp.use_custom_distance = True
    lamp.cutoff_distance = s.radius
    lamp.energy = s.power * s.radius**2 * 4 if s.kind != 'NONE' and root.nfs_preview_halos else 0
    lamp.diffuse_factor = 0 if s.mode == 'SPEC' else 1
    lamp.specular_factor = s.specular if s.mode != 'WORLD' else 0
    if s.kind == 'SPOT':
        lamp.spot_size = s.angle
        lamp.spot_blend = s.blend
    sprite = obj.get('nfs_sprite')
    if sprite:
        sprite.empty_display_size = max(.01, obj['nfs_sprite_scale'] * s.size)
        word = STYLES[obj['nfs_halo_id'][2]][0]
        tint = [(word >> i) & 255 for i in (0,8,16)]
        sprite.color = (*(c/max(1,max(tint)) for c in tint), min(1,s.glow*.65) if s.size else 0)
    tree = root.get('nfs_lamp_tree')
    if tree and not root.get('nfs_halo_batch'):
        sync(root, obj)


class NFS_Halo(bpy.types.PropertyGroup):
    kind: EnumProperty(name="Light Type", items=[('NONE','Halo Only',''),('POINT','Point',''),('SPOT','Spot','')], update=update)
    mode: EnumProperty(name="Affect", items=[('SPEC','Specular Only','Vehicle highlights'),
        ('CARS','Vehicles Only','Diffuse and highlights'),('WORLD','Track Only','Scenery only'),
        ('FULL','Full Lighting','Vehicles and scenery')], default='CARS', update=update)
    original: BoolProperty(name="Original Halo Color", default=True, update=update)
    color: FloatVectorProperty(name="Color", subtype='COLOR_GAMMA', size=3, default=(1,.8,.5), min=0, max=1, update=update)
    power: FloatProperty(name="Intensity", min=0, max=100, soft_max=5, default=1.5, update=update)
    radius: FloatProperty(name="Radius", min=.01, max=1000, soft_max=30, default=10, subtype='DISTANCE', update=update)
    falloff: FloatProperty(name="Falloff", min=.1, max=16, default=2, update=update)
    angle: FloatProperty(name="Spot Angle", min=.02, max=math.pi, default=math.pi/2, subtype='ANGLE', update=update)
    blend: FloatProperty(name="Spot Blend", min=0, max=1, default=.3, update=update)
    specular: FloatProperty(name="Specular", min=0, max=10, default=1, update=update)
    size: FloatProperty(name="Halo Size", min=0, max=10, default=1, update=update)
    glow: FloatProperty(name="Halo Intensity", min=0, max=10, default=1, update=update)


def marker_image():
    image = bpy.data.images.get('NFS Halo Marker')
    if not image:
        image = bpy.data.images.new('NFS Halo Marker', width=64, height=64, alpha=True)
        pixels = np.ones((64,64,4), dtype=np.float32)
        y,x = np.ogrid[-32:32,-32:32]
        pixels[:,:,3] = np.clip(1-np.sqrt(x*x+y*y)/32,0,1)**2
        image.pixels.foreach_set(pixels.ravel())
        image.update()
        image.pack()
    return image


def create(root, key, position, row=None):
    chunk,index,kind = key
    name = f'Halo_C{chunk:03}_{index:03}' if chunk>=0 else f'Custom Light {index:03}'
    group = root['nfs_halos']
    lamp = bpy.data.lights.new(name, 'POINT')
    obj = bpy.data.objects.new(name, lamp)
    group.objects.link(obj)
    obj['nfs_halo_busy'] = True
    obj['nfs_halo_id'] = list(key)
    obj['nfs_halo_root'] = root
    obj.location = position
    obj.show_name = False
    obj.lock_scale = (True,)*3
    obj.show_in_front = True
    scale = root['nfs_track_scale']
    s = obj.nfs_halo
    s.radius = 900*scale
    if kind>=0:
        sprite = bpy.data.objects.new(name+' Glow', None)
        sprite.empty_display_type = 'IMAGE'
        sprite.data = marker_image()
        sprite.empty_image_depth = 'FRONT'
        sprite.rotation_euler.x = math.pi/2
        sprite['nfs_halo_sprite'] = True
        sprite.parent = obj
        sprite.lock_location = sprite.lock_scale = sprite.lock_rotation = (True,)*3
        group.objects.link(sprite)
        obj['nfs_sprite'] = sprite
        obj['nfs_sprite_scale'] = max(.25, STYLES[kind][1]/1024)*scale*100
    else:
        s.original = False
        s.kind = 'POINT'
    if row:
        flags = row[3]
        mat = basis(root)
        obj.location = mat @ (Vector(row[4:7])*scale)
        obj.rotation_euler = (mat.to_3x3() @ Vector(row[8:11])).to_track_quat('-Z','Y').to_euler()
        s.radius = row[7]*scale
        s.kind = ('SPOT' if flags & 8 else 'POINT') if flags & 7 else 'NONE'
        s.mode = next((mode for mode,val in MODES.items() if val == flags & 7),'CARS')
        s.angle = 2*math.acos(max(-1,min(1,row[11])))
        s.blend = 1 - math.acos(max(-1,min(1,row[18])))*2/s.angle
        s.color = row[12:15]
        s.original = kind>=0 and all(abs(a-b)<1e-5 for a,b in zip(s.color,color(obj)))
        s.power,s.falloff,s.specular,s.size,s.glow = row[15:18]+row[19:21]
    del obj['nfs_halo_busy']
    update(s,None)
    return obj


def read(path, crc):
    if not path.is_file():
        return {}
    raw = path.read_bytes()
    if len(raw)<HEADER.size:
        raise ValueError('Incomplete LGT header')
    magic, source, count, checksum = HEADER.unpack_from(raw)
    payload = raw[HEADER.size:]
    if (magic!=MAGIC or crc!=source or count>1024 or len(payload)!=count*ROW.size
            or checksum!=zlib.crc32(payload)):
        raise ValueError(f'{path.name}: damaged or wrong GRP variant')
    rows = {}
    for row in ROW.iter_unpack(payload):
        key = tuple(-1 if i==CUSTOM else i for i in row[:3])
        if key in rows or not all(math.isfinite(x) for x in row[4:]) or row[3]>15:
            raise ValueError('Invalid LGT record')
        rows[key] = row
    return rows


def load(root, path=None):
    src = Path(root['nfs_track_source'])
    data = src.read_bytes()
    if int(root['nfs_track_light_crc'])!=zlib.crc32(data):
        raise ValueError('GRP changed since import')
    sidecar = (path or src).with_suffix('.LGT')
    if not sidecar.exists():
        sidecar = src.with_suffix('.LGT')
    rows = read(sidecar,zlib.crc32(data))
    markers = dict(sources(data))
    if any(key not in markers and (key[0]!=-1 or key[2]!=-1) for key in rows):
        raise ValueError('Unknown halo in LGT')
    group = bpy.data.collections.new(src.stem+' Halos')
    root.children.link(group)
    root['nfs_halos'] = group
    root['nfs_halo_batch'] = True
    root['nfs_lgt_loaded'] = sidecar.is_file()
    axis = basis(root)
    for key, pos in markers.items():
        create(root,key,axis @ (pos*root['nfs_track_scale']),rows.get(key))
    for key,row in rows.items():
        if key[0]==-1:
            create(root,key,(0,0,0),row)
    del root['nfs_halo_batch']
    preview(root)
    sync(root)


def encode(root):
    source = Path(root['nfs_track_source']).read_bytes()
    crc = zlib.crc32(source)
    if crc != int(root['nfs_track_light_crc']):
        raise ValueError('GRP changed since import')
    valid = dict(sources(source))
    inverse = basis(root).inverted()
    scale = root['nfs_track_scale']
    rows = {}
    seen = set()
    for obj in root['nfs_halos'].all_objects:
        if light(obj)!=obj:
            continue
        key = tuple(obj['nfs_halo_id'])
        if key in seen or (key[0]!=-1 and key not in valid):
            raise ValueError(f'{obj.name}: invalid or duplicate ID. Use Add Custom Light.')
        seen.add(key)
        s = obj.nfs_halo
        if s.kind=='NONE' and (key[0]<0 or (s.size==1 and s.glow==1)):
            continue
        m = inverse @ obj.matrix_world
        direction = (m.to_3x3() @ Vector((0,0,-1))).normalized()
        flags = MODES[s.mode] | (8 if s.kind=='SPOT' else 0) if s.kind!='NONE' else 0
        vals = (*(m.translation/scale),s.radius/scale,*direction,math.cos(s.angle/2),
                *color(obj),s.power,s.falloff,s.specular,math.cos(s.angle*(1-s.blend)/2),s.size,s.glow)
        if not all(math.isfinite(v) and abs(v)<=1e7 for v in vals) or direction.length<.99:
            raise ValueError(f'{obj.name}: invalid light transform')
        rows[key] = ROW.pack(*(i & CUSTOM for i in key),flags,*vals)
    if len(rows)>1024:
        raise ValueError('At most 1024 LGT overrides per variant')
    payload = b''.join(rows[key] for key in sorted(rows))
    return HEADER.pack(MAGIC,crc,len(rows),zlib.crc32(payload))+payload


def write_track(root, dest, payload):
    from . import track_fog
    if not root.get('nfs_halos'):
        return track_fog.write_track(root,dest,payload)
    path = dest.with_suffix('.LGT')
    lights = encode(root)
    if len(lights)==HEADER.size and not root.get('nfs_lgt_loaded'):
        return track_fog.write_track(root,dest,payload)
    prev = path.read_bytes() if path.exists() else None
    _write_atomic(path,lights)
    try:
        track_fog.write_track(root,dest,payload)
    except Exception:
        if prev is None:
            path.unlink(missing_ok=True)
        else:
            _write_atomic(path,prev)
        raise
    root['nfs_lgt_loaded'] = True

def preview(root):
    # The imported track uses emission. Add local lighting before the fog mix.
    tree = bpy.data.node_groups.new(root.name+' Local Lights','ShaderNodeTree')
    root['nfs_lamp_tree'] = tree
    for direction in ('INPUT','OUTPUT'):
        tree.interface.new_socket(name='Color',in_out=direction,socket_type='NodeSocketColor')
    mats = {m for obj in root.all_objects if obj.type=='MESH' for m in obj.data.materials}
    for mat in mats:
        if not mat or not mat.node_tree:
            continue
        nodes = mat.node_tree.nodes
        if not any(n.type=='GROUP' and n.node_tree==root.get(track_lighting.GROUP) for n in nodes):
            continue
        target = next((n for n in nodes if n.type=='GROUP' and n.node_tree==root.get('nfs_fog_preview')),None)
        if not target:
            target = next((n for n in nodes if n.type=='EMISSION'),None)
        if not target or not target.inputs[0].is_linked:
            continue
        original = target.inputs[0].links[0].from_socket
        node = nodes.new('ShaderNodeGroup')
        node.node_tree = tree
        node.location = (target.location.x-100,target.location.y-410)
        mat.node_tree.links.new(original,node.inputs[0])
        mat.node_tree.links.new(node.outputs[0],target.inputs[0])


def circuit(tree,count):
    nodes = tree.nodes
    nodes.clear()
    link = tree.links.new
    def add(kind,x,y,op=None):
        n = nodes.new(kind)
        n.location = (x,y)
        if op:
            n.operation = op
        return n
    result = add('NodeGroupInput',0,400).outputs[0]
    for i in range(count):
        y = -480*i
        def slot(kind,key,x,dy=0,op=None):
            n = add(kind,x,y+dy,op)
            n.name = key+str(i)
            return n
        coords = slot('ShaderNodeTexCoord','Pos',-1240)
        dist = slot('ShaderNodeVectorMath','Length',-1030,0,'LENGTH')
        link(coords.outputs['Object'],dist.inputs[0])
        fade = slot('ShaderNodeMapRange','Range',-830)
        link(dist.outputs['Value'],fade.inputs[0])
        fade.inputs[3].default_value = 1
        fade.inputs[4].default_value = 0
        power = slot('ShaderNodeMath','Falloff',-610,0,'POWER')
        link(fade.outputs[0],power.inputs[0])
        unit = slot('ShaderNodeVectorMath','Direction',-1030,-210,'NORMALIZE')
        link(coords.outputs['Object'],unit.inputs[0])
        dot = slot('ShaderNodeVectorMath','Dot',-620,-200,'DOT_PRODUCT')
        dot.inputs[1].default_value = (0,0,-1)
        link(unit.outputs[0],dot.inputs[0])
        cone = slot('ShaderNodeMapRange','Cone',-410,-170)
        cone.interpolation_type = 'SMOOTHSTEP'
        link(dot.outputs['Value'],cone.inputs[0])
        product = slot('ShaderNodeMath','Attenuation',-180,0,'MULTIPLY')
        link(cone.outputs[0],product.inputs[0])
        link(power.outputs[0],product.inputs[1])
        energy = slot('ShaderNodeVectorMath','Energy',30,0,'SCALE')
        link(product.outputs[0],energy.inputs['Scale'])
        combine = slot('ShaderNodeVectorMath','Add',240,0,'ADD')
        link(result,combine.inputs[0])
        link(energy.outputs[0],combine.inputs[1])
        result = combine.outputs[0]
    link(result,add('NodeGroupOutput',480,200).inputs[0])
    tree['slots'] = count


def sync(root, focus=None):
    tree = root['nfs_lamp_tree']
    active = [o for o in root['nfs_halos'].objects if light(o)==o and o.nfs_halo.kind!='NONE'
              and o.nfs_halo.mode in ('FULL','WORLD')] if root.nfs_preview_halos else []
    if focus:
        active.sort(key=lambda o:(o.location-focus.location).length_squared)
    active = active[:8]
    if tree.get('slots') != len(active):
        circuit(tree,len(active))
    for i,obj in enumerate(active):
        def node(key):
            return tree.nodes[key+str(i)]
        s = obj.nfs_halo
        node('Pos').object = obj
        node('Range').inputs[2].default_value = s.radius
        node('Falloff').inputs[1].default_value = s.falloff
        spot = s.kind=='SPOT'
        outer = math.cos(s.angle/2) if spot else -3
        node('Cone').inputs[1].default_value = outer
        node('Cone').inputs[2].default_value = max(outer+.00001,math.cos(s.angle*(1-s.blend)/2)) if spot else -2
        node('Energy').inputs[0].default_value = tuple(c*s.power*.3 for c in color(obj))


def refresh_preview(root,context):
    if not root.get('nfs_halos'):
        return
    root['nfs_halo_batch'] = True
    try:
        for obj in root['nfs_halos'].objects:
            if light(obj)==obj:
                update(obj.nfs_halo,context)
    finally:
        del root['nfs_halo_batch']
    sync(root,light(context.active_object))


class NFS_OT_halo_tools(bpy.types.Operator):
    bl_idname = 'nfs.halo_tools'
    bl_label = 'Halo Lighting'
    bl_options = {'UNDO'}
    action: StringProperty()

    @classmethod
    def poll(cls,context):
        return owner(context) is not None

    def execute(self,context):
        root = owner(context)
        obj = light(context.active_object)
        try:
            if not root.get('nfs_halos'):
                load(root,Path(root.get('nfs_track_trh',root['nfs_track_source'])))
            group = root['nfs_halos']
            if self.action=='SELECT' and obj:
                for other in context.selected_objects:
                    other.select_set(False)
                obj.select_set(True)
                context.view_layer.objects.active = obj
            elif self.action=='ADD':
                index = max((o['nfs_halo_id'][1] for o in group.objects if light(o)==o and o['nfs_halo_id'][0]<0),default=-1)+1
                new = create(root,(-1,index,-1),context.scene.cursor.location)
                for item in context.selected_objects:
                    item.select_set(False)
                new.select_set(True)
                context.view_layer.objects.active = new
            elif self.action in ('COPY','TYPE') and obj:
                targets = {light(o) for o in context.selected_objects} if self.action=='COPY' else {
                    o for o in group.objects if light(o)==o and o['nfs_halo_id'][2]==obj['nfs_halo_id'][2]}
                root['nfs_halo_batch'] = True
                try:
                    for dst in targets:
                        if not dst or dst==obj or dst.name not in group.objects:
                            continue
                        dst['nfs_halo_busy'] = True
                        for field in FIELDS:
                            setattr(dst.nfs_halo,field,getattr(obj.nfs_halo,field))
                        del dst['nfs_halo_busy']
                        update(dst.nfs_halo,context)
                finally:
                    del root['nfs_halo_batch']
                sync(root,obj)
            elif self.action=='FOCUS':
                sync(root,obj)
            return {'FINISHED'}
        except (ValueError,OSError) as exc:
            self.report({'ERROR'},str(exc))
            return {'CANCELLED'}


class NFS_OT_export_lights(bpy.types.Operator,ExportHelper):
    bl_idname = 'export_scene.nfs_halo_lights'
    bl_label = 'Export Lights Only'
    filename_ext = '.LGT'
    filter_glob: StringProperty(default='*.LGT',options={'HIDDEN'})

    @classmethod
    def poll(cls,context):
        root = owner(context)
        return root is not None and bool(root.get('nfs_halos'))

    def invoke(self,context,event):
        self.filepath = str(Path(owner(context)['nfs_track_source']).with_suffix('.LGT'))
        return ExportHelper.invoke(self,context,event)

    def execute(self,context):
        root = owner(context)
        path = Path(self.filepath)
        try:
            if path.name.upper()!=Path(root['nfs_track_source']).with_suffix('.LGT').name.upper():
                raise ValueError('Use the original track variant name')
            _write_atomic(path,encode(root))
            root['nfs_lgt_loaded'] = True
            return {'FINISHED'}
        except (ValueError,OSError) as exc:
            self.report({'ERROR'},str(exc))
            return {'CANCELLED'}


class NFS_PT_halos(bpy.types.Panel):
    bl_label = 'Halo Lighting'
    bl_idname = 'NFS_PT_halos'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'NFS4'

    @classmethod
    def poll(cls,context):
        root = owner(context)
        return root is not None and 'nfs_track_light_crc' in root

    def draw(self,context):
        root = owner(context)
        layout = self.layout
        def button(label,op):
            layout.operator('nfs.halo_tools',text=label).action = op
        if not root.get('nfs_halos'):
            button('Import Halos','LOAD')
            return
        layout.label(text=Path(root['nfs_track_source']).stem+' · '+str(sum(1 for o in root['nfs_halos'].objects if light(o)==o and o.nfs_halo.kind!='NONE'))+' active')
        layout.prop(root,'nfs_preview_halos')
        button('Add Custom Light at Cursor','ADD')
        obj = light(context.active_object)
        if obj:
            s = obj.nfs_halo
            chunk,index,kind = obj['nfs_halo_id']
            layout.label(text=f'Chunk {chunk} · ID {index} · Type {kind}' if kind>=0 else f'Custom {index}')
            if context.active_object != obj:
                button('Select Light for Rotation','SELECT')
            layout.prop(s,'kind')
            if s.kind!='NONE':
                layout.prop(s,'mode')
                if kind>=0:
                    layout.prop(s,'original')
                if not s.original or kind<0:
                    layout.prop(s,'color')
                for name in ('power','radius','falloff','specular'):
                    layout.prop(s,name)
                if s.kind=='SPOT':
                    layout.prop(s,'angle')
                    layout.prop(s,'blend')
                    layout.label(text='Rotate the light along local -Z')
                if s.mode in ('CARS','SPEC'):
                    layout.label(text='Vehicles only · track stays unlit',icon='INFO')
                if s.mode in ('FULL','WORLD'):
                    button('Preview Nearby Lights','FOCUS')
            if kind>=0:
                layout.prop(s,'size')
                layout.prop(s,'glow')
                button('Apply to Same Type','TYPE')
            button('Copy Light Settings to Selected','COPY')
        else:
            layout.label(text='Select a halo or light')
        layout.operator('export_scene.nfs_halo_lights',icon='EXPORT')


CLASSES = (NFS_Halo,NFS_OT_halo_tools,NFS_OT_export_lights,NFS_PT_halos)


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.Object.nfs_halo = PointerProperty(type=NFS_Halo)
    bpy.types.Collection.nfs_preview_halos = BoolProperty(name='Preview Lights',default=True,update=refresh_preview)


def unregister():
    del bpy.types.Collection.nfs_preview_halos
    del bpy.types.Object.nfs_halo
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
