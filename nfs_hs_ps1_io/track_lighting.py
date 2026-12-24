"""PS1 track lighting. A collection owns one palette and one preview shader."""
import struct
from pathlib import Path

import bpy
import numpy as np
from bpy.props import FloatProperty, FloatVectorProperty, PointerProperty

PAINT = "Track Lighting"
BASE = "NFS Imported Light"
GROUP = "nfs_track_light_shader"


def collection(context):
    obj = context.active_object
    if obj and obj.get('nfs_halo_sprite'):
        obj = obj.parent
    if obj and obj.get('nfs_halo_root'):
        return obj['nfs_halo_root']
    if obj and ('nfs_track_instance_offset' in obj or 'nfs_track_chunk' in obj):
        for root in context.scene.collection.children_recursive:
            if 'nfs_track_source' in root and obj.name in root.all_objects:
                return root
    root = context.collection
    while root:
        if 'nfs_track_source' in root:
            return root
        root = next((c for c in bpy.data.collections if root.name in c.children), None)


def palette(data, groups):
    group = next((g for g in groups if g[0] == 0x23), None)
    if not group or not 20 <= group[2] <= 1040 or group[2] % 4:
        raise ValueError("Missing or invalid track light table")
    return np.frombuffer(data, np.uint8, group[2]-16, group[1]+16).reshape(-1, 4)[:, :3]


def transform(settings):
    # Work in game byte space. Contrast pivots around neutral PS1 light.
    sat = settings.saturation
    matrix = sat * np.eye(3) + (1-sat) * np.array([.2126, .7152, .0722])
    gain = np.array(settings.tint) * settings.brightness
    return matrix * (gain * settings.contrast)[:, None], gain * (1-settings.contrast) * 128


def refresh(settings, context):
    tree = settings.id_data.get(GROUP)
    if not tree:
        return
    matrix, offset = transform(settings)
    for i in range(3):
        tree.nodes[f"Channel {i}"].inputs[1].default_value = matrix[i]
    tree.nodes["Bias"].inputs[1].default_value = offset / 255


class NFS_TrackLighting(bpy.types.PropertyGroup):
    tint: FloatVectorProperty(name="Global Tint", subtype='COLOR_GAMMA', size=3, min=0, max=1,
                              default=(1, 1, 1), update=refresh)
    brightness: FloatProperty(name="Brightness", default=1, min=0, max=4, update=refresh)
    contrast: FloatProperty(name="Contrast", default=1, min=0, max=3, update=refresh)
    saturation: FloatProperty(name="Saturation", default=1, min=0, max=3, update=refresh)


def preview(root):
    tree = bpy.data.node_groups.new(root.name + " Lighting", 'ShaderNodeTree')
    root[GROUP] = tree
    tree.interface.new_socket(name="Light", in_out='OUTPUT', socket_type='NodeSocketVector')
    def node(kind, x, y, operation=None):
        n = tree.nodes.new(kind)
        n.location = (x, y)
        if operation:
            n.operation = operation
        return n
    link = tree.links.new
    paint = node('ShaderNodeVertexColor', -850, 0)
    paint.layer_name = PAINT
    rgb = node('ShaderNodeCombineXYZ', -400, 0)
    for i in range(3):
        dot = node('ShaderNodeVectorMath', -630, 220-i*220, 'DOT_PRODUCT')
        dot.name = f"Channel {i}"
        link(paint.outputs[0], dot.inputs[0])
        link(dot.outputs['Value'], rgb.inputs[i])
    bias = node('ShaderNodeVectorMath', -200, 0, 'ADD')
    bias.name = "Bias"
    link(rgb.outputs[0], bias.inputs[0])
    clamp = node('ShaderNodeVectorMath', 0, 0, 'MAXIMUM')
    link(bias.outputs[0], clamp.inputs[0])
    upper = node('ShaderNodeVectorMath', 200, 0, 'MINIMUM')
    upper.inputs[1].default_value = (1, 1, 1)
    link(clamp.outputs[0], upper.inputs[0])
    scale = node('ShaderNodeVectorMath', 400, 0, 'SCALE')
    scale.inputs['Scale'].default_value = 255 / 128
    link(upper.outputs[0], scale.inputs[0])
    link(scale.outputs[0], node('NodeGroupOutput', 600, 0).inputs[0])
    refresh(root.nfs_track_lighting, None)
    return tree


def material(mat, tree):
    if not mat.node_tree:
        return
    nodes, links = mat.node_tree.nodes, mat.node_tree.links
    tex = next((n for n in nodes if n.type == 'TEX_IMAGE'), None)
    if not tex:
        return
    output = nodes.get("Material Output")
    nodes.remove(nodes.get("Principled BSDF"))
    def node(kind, x, y):
        n = nodes.new(kind)
        n.location = (x, y)
        return n
    tex.location = (-1050, 300)
    light = node('ShaderNodeGroup', -760, -80)
    light.node_tree = tree
    # Approximate the game's encoded texture multiplication in Blender linear space.
    gamma = node('ShaderNodeGamma', -560, -80)
    gamma.inputs[1].default_value = 2.2
    links.new(light.outputs[0], gamma.inputs[0])
    mult = node('ShaderNodeMixRGB', -340, 300)
    mult.blend_type = 'MULTIPLY'
    mult.use_clamp = True
    mult.inputs[0].default_value = 1
    links.new(tex.outputs[0], mult.inputs[1])
    links.new(gamma.outputs[0], mult.inputs[2])
    emission = node('ShaderNodeEmission', -130, 300)
    links.new(mult.outputs[0], emission.inputs[0])
    mix = node('ShaderNodeMixShader', 90, 300)
    links.new(tex.outputs['Alpha'], mix.inputs[0])
    links.new(node('ShaderNodeBsdfTransparent', -130, 70).outputs[0], mix.inputs[1])
    links.new(emission.outputs[0], mix.inputs[2])
    output.location = (320, 300)
    links.new(mix.outputs[0], output.inputs[0])


def attach(mesh, offsets, data, table):
    indices = np.frombuffer(data, '<u2')[np.asarray(offsets, dtype=int)//2 + 3]
    remap = mesh.get('nfs_track_weld_map')
    if remap is not None:
        indices = indices[np.unique(remap, return_index=True)[1]]
    rgba = np.ones((len(indices), 4), dtype=np.float32)
    rgba[:, :3] = 128 / 255
    valid = indices < len(table)
    rgba[valid, :3] = table[indices[valid]] / 255
    for name in (BASE, PAINT):
        attr = mesh.color_attributes.new(name=name, type='FLOAT_COLOR', domain='POINT')
        attr.data.foreach_set('color', rgba.ravel())
    mesh.color_attributes.active_color = mesh.color_attributes[PAINT]


def colors(mesh, name):
    attr = mesh.color_attributes.get(name)
    if not attr or attr.domain != 'POINT':
        raise ValueError(f"{mesh.name}: missing point color attribute {name}")
    rgba = np.empty((len(mesh.vertices), 4), dtype=np.float32)
    attr.data.foreach_get('color', rgba.ravel())
    return rgba


def nearest(table, rgb):
    delta = table.astype(np.int32) - rgb
    return int(np.argmin((delta**2).sum(axis=1)))


def grade(rgb, matrix, bias):
    return np.clip(np.rint(rgb @ matrix.T + bias), 0, 255).astype(np.uint8)


class Bake:
    def __init__(self, root, output, groups, reference):
        self.active = bool(root.get(GROUP))
        self.approximated = 0
        if not self.active:
            return
        self.matrix, self.bias = transform(root.nfs_track_lighting)
        self.table = palette(output, groups)
        self.table[:] = self.grade(palette(reference, groups))
        self.reference = reference
        self.output = output
        self.cache = {}

    def grade(self, rgb):
        return grade(rgb, self.matrix, self.bias)

    def paint(self, mesh, offsets, mapping):
        if not self.active:
            return
        # Always bake from the imported variant, even after repeated exports.
        positions = np.asarray(offsets, dtype=int)//2 + 3
        np.frombuffer(self.output, '<u2')[positions] = np.frombuffer(self.reference, '<u2')[positions]
        raw = colors(mesh, PAINT)[:, :3]
        changed = np.any(raw != colors(mesh, BASE)[:, :3], axis=1)
        if not changed.any():
            return
        target = self.grade(raw * 255)
        for offset, index in zip(offsets, mapping):
            if not changed[index]:
                continue
            rgb = tuple(target[index])
            if rgb not in self.cache:
                self.cache[rgb] = nearest(self.table, rgb)
            slot = self.cache[rgb]
            self.approximated += int(tuple(self.table[slot]) != rgb)
            struct.pack_into('<H', self.output, offset+6, slot)


class NFS_OT_snap_track_light(bpy.types.Operator):
    bl_idname = "nfs.snap_track_light"
    bl_label = "Match Paint to Game Palette"
    bl_description = "Apply the export palette to painted vertices on the active mesh, including its linked instances"
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        root = collection(context)
        return (context.mode == 'OBJECT' and obj is not None and obj.type == 'MESH'
                and PAINT in obj.data.color_attributes and root is not None
                and 'nfs_light_palette' in root and obj.name in root.all_objects)

    def execute(self, context):
        root = collection(context)
        mesh = context.active_object.data
        original = np.array(root['nfs_light_palette']).reshape(-1, 3)
        matrix, bias = transform(root.nfs_track_lighting)
        table = grade(original, matrix, bias)
        rgba = colors(mesh, PAINT)
        changed = np.any(rgba[:, :3] != colors(mesh, BASE)[:, :3], axis=1)
        targets = grade(rgba[changed, :3] * 255, matrix, bias)
        slots = [nearest(table, rgb) for rgb in targets]
        rgba[changed, :3] = original[slots] / 255
        mesh.color_attributes[PAINT].data.foreach_set('color', rgba.ravel())
        mesh.update()
        self.report({'INFO'}, f"Matched {len(slots)} painted vertices")
        return {'FINISHED'}


class NFS_OT_reset_track_light(bpy.types.Operator):
    bl_idname = "nfs.reset_track_light"
    bl_label = "Reset to Imported Lighting"
    bl_options = {'UNDO'}

    def execute(self, context):
        root = collection(context)
        settings = root.nfs_track_lighting
        settings.tint = (1, 1, 1)
        settings.brightness = settings.contrast = settings.saturation = 1
        for mesh in {o.data for o in root.all_objects if o.type == 'MESH' and BASE in o.data.color_attributes}:
            mesh.color_attributes[PAINT].data.foreach_set('color', colors(mesh, BASE).ravel())
            mesh.update()
        return {'FINISHED'}


class NFS_PT_track_lighting(bpy.types.Panel):
    bl_label = "Track Lighting"
    bl_idname = "NFS_PT_track_lighting"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'NFS4'

    @classmethod
    def poll(cls, context):
        root = collection(context)
        return root is not None and GROUP in root

    def draw(self, context):
        root = collection(context)
        layout = self.layout
        layout.label(text=Path(root['nfs_track_source']).stem, icon='LIGHT_SUN')
        s = root.nfs_track_lighting
        layout.prop(s, "tint")
        layout.label(text="#%02X%02X%02X" % tuple(round(c*255) for c in s.tint))
        for key in ("brightness", "contrast", "saturation"):
            layout.prop(s, key, slider=True)
        if context.space_data.shading.type not in {'MATERIAL', 'RENDERED'}:
            layout.label(text="Use Material Preview or Rendered", icon='INFO')
        layout.label(text="Vertex Paint: Track Lighting")
        layout.label(text="Paint snaps to palette on export")
        layout.operator("nfs.snap_track_light")
        row = layout.row()
        row.enabled = context.mode == 'OBJECT'
        row.operator("nfs.reset_track_light")
        layout.operator("export_scene.nfshs_ps1_track", text="Export Lighting Only", icon='EXPORT').lighting_only = True
        layout.operator("export_scene.nfshs_ps1_track", text="Export Full Track", icon='EXPORT').lighting_only = False


classes = (NFS_TrackLighting, NFS_OT_snap_track_light, NFS_OT_reset_track_light, NFS_PT_track_lighting)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Collection.nfs_track_lighting = PointerProperty(type=NFS_TrackLighting)


def unregister():
    del bpy.types.Collection.nfs_track_lighting
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
