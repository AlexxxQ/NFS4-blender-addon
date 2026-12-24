"""Export edits to an imported PS1 track variant for the HD port."""

from collections import defaultdict
import base64
import math
from pathlib import Path
import struct
import zlib

import bpy
import numpy as np
from bpy.props import BoolProperty, StringProperty
from bpy.types import Operator
from bpy_extras.io_utils import ExportHelper
from mathutils import Matrix
from mathutils.kdtree import KDTree

from . import track_lighting, track_override, track_fog, track_halos
from . import import_nfshs_ps1_tracks as track
from .menu_assets import _read_pixels
from .track_override import (
    ATLAS_SIZES, EXTENSION, FACE_NORMALS, FACE_UV, FLIP_DIAGONAL, HEADER,
    KEEP_SOURCE_UV, MAGIC, MAGIC_EXTENDED, MATERIAL_UV, TRIANGULATED, WELD, from_words,
)


def _collection(context):
    return track_lighting.collection(context)


def _uv_words(uvs):
    uvs = tuple(uvs)
    if not all(math.isfinite(value) and -1e-6 <= value <= 1 + 1e-6 for uv in uvs for value in uv):
        raise ValueError('Track UV coordinates must stay inside the atlas (0 to 1).')
    return tuple(round(min(max(value, 0), 1) * 65535) for u, v in uvs for value in (u, 1 - v))


def _default_uvs(source, persistent, psh):
    group = track._first(persistent, 2)
    start, end = track._payload(source, group)
    rectangles = track._read_shape_rects(str(psh))
    uvs = []
    for offset in range(start, end - 9, 10):
        shape, flags, uv_flags = struct.unpack_from('<hBB', source, offset)
        rect = rectangles.get(shape)
        if rect is None or flags & 0x86:
            # Keep PS1 sampling for animated and palette-swapped materials.
            uvs.append(None)
            continue
        uvs.append(_uv_words(track._shape_uvs(rect, uv_flags)))
    if not 0 < len(uvs) <= 1024:
        raise ValueError('Unsupported GRP material count.')
    return uvs


def _vertices(mesh, matrix, scale, center, offsets, vertex_map, output):
    for index, offset in zip(vertex_map, offsets):
        position = matrix @ mesh.vertices[index].co
        coords = [round(position[axis] / scale - center[axis] / 1024) for axis in range(3)]
        if any(value < -32768 or value > 32767 for value in coords):
            raise ValueError(f'{mesh.name}: vertex {index} exceeds the GRP coordinate range.')
        struct.pack_into('<3h', output, offset, *coords)


def _ring_key(corners):
    ring = tuple(point for i, point in enumerate(corners) if point != corners[i - 1])
    return min((ring[i:] + ring[:i] for i in range(len(ring))), default=())


def _material_index(mesh, polygon):
    material = mesh.materials[polygon.material_index] if mesh.materials else None
    return material.get('nfs_track_material_id', -1) if material is not None else -1


def _split_quad(mesh, corners, triangles, positions, material):
    layer = mesh.uv_layers.active
    for flipped, halves in enumerate((((0, 1, 3), (1, 2, 3)), ((0, 1, 2), (0, 2, 3)))):
        first_key, second_key = (_ring_key(tuple(corners[i] for i in half)) for half in halves)
        first_choices = sorted(triangles.get(first_key, ()), key=lambda polygon: _material_index(mesh, polygon) != material)
        for first in first_choices:
            for second in triangles.get(second_key, ()):
                if _material_index(mesh, first) != _material_index(mesh, second):
                    continue
                loops_by_position = {}
                compatible = True
                for polygon in (first, second):
                    for vertex, loop in zip(polygon.vertices, polygon.loop_indices):
                        point = positions[vertex]
                        previous = loops_by_position.setdefault(point, loop)
                        if layer is not None and (layer.data[previous].uv - layer.data[loop].uv).length > 1 / 65535:
                            compatible = False
                if compatible:
                    triangles[first_key].remove(first)
                    triangles[second_key].remove(second)
                    flags = FLIP_DIAGONAL if flipped else TRIANGULATED
                    return first, tuple(loops_by_position[point] for point in corners), flags
    return None


def _indexed_faces(mesh, faces):
    # Keep exports of older scenes that still contain the original quad slots.
    if len(mesh.polygons) == len(faces) and all(
        tuple(polygon.vertices) == face for polygon, face in zip(mesh.polygons, faces)
    ):
        return [(polygon, tuple(polygon.loop_indices), 0) for polygon in mesh.polygons]

    polygons = iter(mesh.polygons)
    matches = []
    for face in faces:
        parts = track._face_corners(face)
        if len(parts) != 1:
            return None
        corners = parts[0]
        polygon = next(polygons, None)
        if polygon is None or tuple(polygon.vertices) != tuple(face[i] for i in corners):
            return None
        loops = [None] * 4
        for corner, loop in zip(corners, polygon.loop_indices):
            loops[corner] = loop
        matches.append((polygon, loops, 0))
    return matches if next(polygons, None) is None else None


def _mesh_mapping(mesh, source_vertices, faces, base_materials, metadata=None):
    imported = (mesh if metadata is None else metadata).get('nfs_track_weld_map')
    if imported is not None and len(imported) == len(source_vertices) and max(imported, default=-1) < len(mesh.vertices):
        display_faces = [tuple(imported[index] for index in face) for face in faces]
        indexed = _indexed_faces(mesh, display_faces)
        if indexed is not None:
            return imported, indexed
    else:
        imported = None
    if len(mesh.vertices) == len(source_vertices):
        indexed = _indexed_faces(mesh, faces)
        if indexed is not None:
            return range(len(mesh.vertices)), indexed
    topology_error = f'{mesh.name}: geometry could not be matched to the original GRP.'
    if not mesh.vertices or len(mesh.vertices) > len(source_vertices):
        raise ValueError(topology_error)

    # Old .blend files have no source IDs. Recover welded corners using the
    # positions of the vertices retained by Blender, including unselected seams.
    positions = [tuple(vertex.co) for vertex in mesh.vertices]
    if imported is not None:
        vertex_map = imported
    elif mesh.get('nfs_track_trh_vertex_order') and len(positions) == len(source_vertices):
        vertex_map = range(len(positions))
    else:
        tree = KDTree(len(positions))
        for index, point in enumerate(positions):
            tree.insert(point, index)
        tree.balance()
        vertex_map = [tree.find(point)[1] for point in source_vertices]
    source_corners = [tuple(positions[vertex_map[index]] for index in face) for face in faces]
    keys = [_ring_key(corners) for corners in source_corners]
    candidates = defaultdict(list)
    for index, key in enumerate(keys):
        candidates[key].append(index)

    face_map = [None] * len(faces)
    surviving = set()
    triangles = defaultdict(list)
    for polygon in mesh.polygons:
        corners = tuple(positions[index] for index in polygon.vertices)
        if len(corners) not in (3, 4):
            raise ValueError(topology_error)
        key = _ring_key(corners)
        choices = candidates[key]
        if not choices:
            if len(corners) == 3:
                triangles[key].append(polygon)
                continue
            raise ValueError(f'{topology_error} Polygon {polygon.index} does not match the GRP.')
        material = _material_index(mesh, polygon)
        index = min(choices, key=lambda source_index: (material != base_materials[source_index], source_index))
        choices.remove(index)
        surviving.add(key)

        # A quad that collapsed into a triangle uses the remaining corner's
        # UV at both coincident positions. Preserve separate UVs of intact quads.
        original = source_corners[index]
        loops = tuple(polygon.loop_indices)
        rotation = next((i for i in range(len(corners)) if corners[i:] + corners[:i] == original), None)
        if rotation is not None:
            mapped_loops = loops[rotation:] + loops[:rotation]
        else:
            loop_by_position = dict(zip(corners, loops))
            mapped_loops = tuple(loop_by_position[position] for position in original)
            effective_face = tuple(imported[vertex] for vertex in faces[index]) if imported is not None else faces[index]
            if len(set(effective_face)) < 4:
                # The unused corner of a PS1 triangle keeps its source UV.
                visible = {corner for part in track._face_corners(effective_face) for corner in part}
                mapped_loops = tuple(loop if corner in visible else None for corner, loop in enumerate(mapped_loops))
        face_map[index] = (polygon, mapped_loops, 0)

    # Welding can split a quad into two triangles even when all four corners
    # survive. Preserve the selected diagonal when both halves share a material and UVs.
    for index, key in enumerate(keys):
        if face_map[index] is None and len(set(key)) == len(key) == 4:
            match = _split_quad(mesh, source_corners[index], triangles, positions, base_materials[index])
            if match is not None:
                face_map[index] = match
                surviving.add(key)
    unmatched = next((items[0] for items in triangles.values() if items), None)
    if unmatched is not None:
        raise ValueError(f'{topology_error} Triangle {unmatched.index} has no compatible pair.')

    for index, match in enumerate(face_map):
        if match is not None:
            continue
        key = keys[index]
        repeated_index = len(set(faces[index])) < len(faces[index])
        collapsed = len(set(key)) < max(3, len(key))
        if not (repeated_index or collapsed or key in surviving or _ring_key(key[::-1]) in surviving):
            raise ValueError(f'{topology_error} Source polygon {index} is missing.')
    return vertex_map, face_map


def _weld_vertices(mesh, vertex_map, faces, face_map):
    if len(mesh.vertices) == len(vertex_map):
        return vertex_map, {}
    # Face corners disambiguate coincident vertices that Blender kept separate.
    mapping = list(vertex_map)
    for source, match in zip(faces, face_map):
        if match is not None:
            for index, loop in zip(source, match[1]):
                if loop is not None:
                    mapping[index] = mesh.loops[loop].vertex_index
    representatives, welds = {}, {}
    for index, target in enumerate(mapping):
        representative = representatives.setdefault(target, index)
        if index != representative:
            welds[index] = representative
    return mapping, welds


def _evaluated_mesh(obj, depsgraph):
    mesh = obj.data
    evaluated = obj.evaluated_get(depsgraph).data
    same_topology = (len(evaluated.vertices) == len(mesh.vertices)
                     and len(evaluated.polygons) == len(mesh.polygons)
                     and all(tuple(before.vertices) == tuple(after.vertices)
                             for before, after in zip(mesh.polygons, evaluated.polygons)))
    # Match deformed meshes through their editable indices. Topology changes
    # such as Weld are instead matched using the evaluated faces and vertices.
    return evaluated, mesh if same_topology else evaluated


def _shade_face(mesh, transform, face, loops):
    if not face.use_smooth and not mesh.has_custom_normals:
        return None
    values = [mesh.corner_normals[loop].vector if loop is not None else face.normal for loop in loops]
    if not face.use_smooth and all((normal - face.normal).length < 0.0001 for normal in values):
        return None
    packed = tuple(round(axis * 32767) for normal in values for axis in (transform @ normal).normalized())
    return int(face.use_smooth), packed


def _faces(mesh, face_map, records, base_materials, owner, defaults, overrides, output, normal_matrix, normals, metadata):
    layer = mesh.uv_layers.active
    triangle_uvs = metadata.get('nfs_track_triangle_uvs', {})
    for match, (ordinal, offset), base_material in zip(face_map, records, base_materials):
        if match is None:
            # Keep strip offsets stable. Both renderers skip this material ID.
            struct.pack_into('<h', output, offset, -1)
            continue
        polygon, loops, flags = match
        polygon = mesh.polygons[polygon.index]
        index = _material_index(mesh, polygon)
        if not 0 <= index < len(defaults):
            raise ValueError(f'{mesh.name}: polygon {polygon.index} requires an imported track material.')
        if index != base_material:
            struct.pack_into('<h', output, offset, index)
        default = defaults[index]
        if ordinal is None:
            if flags:
                raise ValueError(f'{mesh.name}: polygon {polygon.index} has no HD face for its triangulation.')
            continue
        key = (owner << 16) | ordinal
        shading_record = _shade_face(mesh, normal_matrix, polygon, (loops[0], loops[1], loops[3], loops[2]))
        if shading_record is not None:
            normals[key] = shading_record
        if layer is None or default is None:
            if flags or shading_record is not None:
                overrides[key] = (index | flags | KEEP_SOURCE_UV,) + (0,) * 8
            continue
        imported_uv = triangle_uvs.get(str(ordinal))
        fallback_uv = imported_uv[1:] if imported_uv is not None and imported_uv[0] == index else default
        uv = _uv_words(
            layer.data[loop].uv if loop is not None else fallback
            for loop, fallback in zip((loops[0], loops[1], loops[3], loops[2]), from_words(fallback_uv))
        )
        changed = any(abs(a - b) > 1 for a, b in zip(uv, default))
        if changed:
            overrides[key] = (index | flags, *uv)
        elif flags or shading_record is not None:
            overrides[key] = (index | flags | KEEP_SOURCE_UV,) + (0,) * 8


def _instance_position(obj, inverse, scale, record, output):
    transform = inverse @ obj.matrix_world
    position = tuple(round(value / scale * 1024) for value in transform.translation)
    # At long distances Blender's float transforms have limited precision. Preserve
    # the exact source position when it has not moved at visible precision.
    if any(abs(a - b) > max(2, abs(b) / 8388608) for a, b in zip(position, record['position'])):
        struct.pack_into('<3i', output, record['offset'] + 8, *position)
    rotation = record['rotation']
    original = (rotation.to_matrix().to_4x4() if rotation else Matrix.Identity(4)) @ Matrix.Diagonal((*record['scale'], 1))
    if max(abs(transform[row][col] - original[row][col]) for row in range(3) for col in range(3)) < 1e-5:
        return
    _, quaternion, scale_vector = transform.decompose()
    recomposed = quaternion.to_matrix().to_4x4() @ Matrix.Diagonal((*scale_vector, 1))
    if max(abs(transform[row][col] - recomposed[row][col]) for row in range(3) for col in range(3)) > 1e-4:
        raise ValueError(f'{obj.name}: the game cannot store sheared instance transforms.')
    q = tuple(round(value * 16384) for value in (quaternion.x, quaternion.y, quaternion.z, quaternion.w))
    sizes = tuple(round(value * 256) for value in scale_vector)
    offset = record['offset']
    if record['type'] in (2, 5):
        struct.pack_into('<7h', output, offset + 20, *q, *sizes)
    elif record['type'] == 9 and sizes[0] == sizes[2] and abs(quaternion.x) < 1e-5 and abs(quaternion.z) < 1e-5:
        angle = round(math.atan2(quaternion.y, quaternion.w) * 4096 / math.pi) & 4095
        if record['flags'] & 1 and angle:
            raise ValueError(f'{obj.name}: camera-facing props support position and scale edits.')
        struct.pack_into('<3h', output, offset + 20, angle, sizes[1], sizes[0])
    else:
        raise ValueError(f'{obj.name}: this instance type cannot store that rotation or scale.')


def _atlas_bytes(image):
    pixels = np.rint(np.clip(_read_pixels(image), 0, 1) * 255).astype(np.uint8)
    pixels[:, :, :3] = ((pixels[:, :, :3].astype(np.uint16) * pixels[:, :, 3:4] + 127) // 255)
    return pixels.tobytes()


def _atlas(collection, filepath, stock_psh):
    if filepath:
        image = bpy.data.images.load(bpy.path.abspath(filepath), check_existing=False)
        temporary = True
    else:
        stock = collection.get('nfs_track_atlas')
        native_preview = collection.get('nfs_track_native_image')
        replacements = {node.image for obj in collection.all_objects if obj.type == 'MESH'
                        for material in obj.data.materials if material and material.node_tree
                        for node in material.node_tree.nodes if node.type == 'TEX_IMAGE'
                        and node.label == 'NFS PS1 track PSH atlas' and node.image
                        and node.image not in (stock, native_preview)}
        if len(replacements) > 1:
            raise ValueError('Select one replacement PNG for the track atlas in the export options.')
        image = next(iter(replacements), stock)
        temporary = False
    if image is None:
        return 0, 0, b'', True
    try:
        width, height = image.size
        if (width, height) not in ATLAS_SIZES:
            raise ValueError('Use the complete 4096 × 768 atlas or its 2× upscale (8192 × 1536).')
        pixels = _atlas_bytes(image)
        original = False
        if (width, height) == (track.TRACK_ATLAS_WIDTH, track.TRACK_ATLAS_HEIGHT):
            native = track._read_track_psh_atlas(str(stock_psh))
            if native is not None:
                try:
                    original = pixels == _atlas_bytes(native)
                finally:
                    bpy.data.images.remove(native)
        return width, height, pixels, original
    finally:
        if temporary:
            bpy.data.images.remove(image)


def _lighting_payload(collection, destination, source, persistent):
    # Keep every existing UV, atlas, weld and normal byte intact.
    path = destination if destination.is_file() else Path(collection.get('nfs_track_trh', ''))
    if path.is_file():
        overlay = track_override.read_overlay(path, source)
        data = path.read_bytes()
        header = list(HEADER.unpack_from(data))
        return overlay.geometry or source, header, data[HEADER.size + header[3]:]
    start, end = track._payload(source, track._first(persistent, 2))
    count = (end - start) // 10
    if not 0 < count <= 1024:
        raise ValueError('Unsupported GRP material count.')
    return source, [MAGIC, len(source), zlib.crc32(source), 0, 0, 0, count, 0, 0], bytes(count * MATERIAL_UV.size)


def export_track(context, collection, destination, atlas_path='', lighting_only=False, report=None):
    if context.object and context.object.mode != 'OBJECT':
        bpy.ops.object.mode_set(mode='OBJECT')
    source_path = Path(collection['nfs_track_source'])
    if destination.name.casefold() != source_path.with_suffix('.TRH').name.casefold():
        raise ValueError(f'Export this variant as {source_path.stem.upper()}.TRH.')
    source = source_path.read_bytes()
    reference = source
    reimported = bool(collection.get('nfs_track_trh'))
    if reimported and int(collection['nfs_track_source_crc']) != zlib.crc32(source):
        raise ValueError('The original GRP has changed since this TRH was imported.')
    if 'nfs_track_imported_geometry' in collection:
        reference = zlib.decompress(base64.b64decode(collection['nfs_track_imported_geometry']))
    if 'nfs_track_light_crc' in collection and int(collection['nfs_track_light_crc']) != zlib.crc32(source):
        raise ValueError('Source GRP changed since import. Reimport this variant.')
    if lighting_only and not collection.get(track_lighting.GROUP):
        raise ValueError('Reimport this track to enable lighting.')
    root = struct.unpack_from('<4i', source)
    groups = track._children(source, (root[0], 0, root[1], root[3]))
    chunks = [group for group in groups if group[0] == 0x1d]
    centers_group = track._first(groups, 0x20)
    start, end = track._payload(source, centers_group)
    centers = list(struct.iter_unpack('<3i', source[start:end]))
    persistent = track._children(source, track._first(groups, 0x21))
    if lighting_only:
        base, header, tail = _lighting_payload(collection, destination, source, persistent)
    else:
        base = reference
    output = bytearray(base)
    lighting = track_lighting.Bake(collection, output, groups, reference)
    scale = collection['nfs_track_scale']
    axes = list(collection['nfs_track_axes'])
    inverse = Matrix(tuple(axes[i:i+4] for i in range(0, 16, 4))).inverted()
    definitions = track._read_object_definitions(reference, persistent, scale, skip_hidden=reimported)
    stock_psh = source_path.with_name(source_path.stem + '0.PSH')
    if not lighting_only:
        defaults = _default_uvs(source, persistent, stock_psh)
        width, height, pixels, original_atlas = _atlas(collection, atlas_path, stock_psh)
    overrides = {}
    welds, normals = {}, {}
    depsgraph = context.evaluated_depsgraph_get()
    shading_objects = {}
    for obj in collection.all_objects:
        if 'nfs_track_instance_offset' in obj and any(modifier.show_viewport for modifier in obj.modifiers):
            shading_objects.setdefault(obj['nfs_definition_index'], obj)
    instances = {}
    for groups_, kinds in [(persistent, (7, 0x24))] + [(track._children(source, g), (3, 0x15)) for g in chunks]:
        for kind in kinds:
            for record in track._iter_instance_records(reference, track._first(groups_, kind)):
                instances[record['offset']] = record
    seen_chunks, seen_instances, mesh_by_definition = set(), set(), {}
    for obj in collection.all_objects:
        if obj.type != 'MESH':
            continue
        if 'nfs_track_instance_offset' in obj:
            offset = obj['nfs_track_instance_offset']
            index = obj['nfs_definition_index']
            if offset not in instances or offset in seen_instances or instances[offset]['definition_index'] != index:
                raise ValueError(f'{obj.name}: duplicate or invalid source instance.')
            seen_instances.add(offset)
            if not lighting_only:
                _instance_position(obj, inverse, scale, instances[offset], output)
            if index in mesh_by_definition:
                if mesh_by_definition[index] != obj.data:
                    raise ValueError(f'{obj.name}: keep instances of a track mesh linked.')
                continue
            mesh_by_definition[index] = obj.data
            definition = definitions[index]
            identity = Matrix.Identity(4)
            evaluated, matching = _evaluated_mesh(shading_objects.get(index, obj), depsgraph)
            vertex_map, face_map = _mesh_mapping(matching, definition['vertices'], definition['faces'],
                                                definition['material_ids'], obj.data)
            owner = 0x8000 | index
            vertex_map, welds[owner] = _weld_vertices(evaluated, vertex_map, definition['faces'], face_map)
            lighting.paint(evaluated, definition['vertex_offsets'], vertex_map)
            if lighting_only:
                continue
            _vertices(evaluated, identity, scale, (0, 0, 0), definition['vertex_offsets'], vertex_map, output)
            _faces(evaluated, face_map, definition['face_records'], definition['material_ids'],
                   owner, defaults, overrides, output, identity.to_3x3(), normals, obj.data)
        elif 'nfs_track_chunk' in obj:
            index = obj['nfs_track_chunk']
            if not 0 <= index < len(chunks) or index in seen_chunks:
                raise ValueError(f'{obj.name}: duplicate or invalid source chunk.')
            seen_chunks.add(index)
            center = centers[index]
            vertices, faces, materials, vertex_offsets, face_records = track._decode_geometry(
                reference, chunks[index], index, center, scale, skip_hidden=reimported)
            evaluated, matching = _evaluated_mesh(obj, depsgraph)
            vertex_map, face_map = _mesh_mapping(matching, vertices, faces, materials, obj.data)
            matrix = inverse @ obj.matrix_world
            vertex_map, welds[index] = _weld_vertices(evaluated, vertex_map, faces, face_map)
            lighting.paint(evaluated, vertex_offsets, vertex_map)
            if lighting_only:
                continue
            _vertices(evaluated, matrix, scale, center, vertex_offsets, vertex_map, output)
            _faces(evaluated, face_map, face_records, materials, index, defaults, overrides, output,
                   matrix.to_3x3().inverted_safe().transposed(), normals, obj.data)
    if not seen_chunks:
        raise ValueError('Select the imported track collection.')
    if lighting.approximated and report:
        report({'WARNING'}, f'{lighting.approximated} painted vertices matched to nearest track palette colors')
    if lighting_only:
        geometry = bytes(output) if output != source else b''
        header[3] = len(geometry)
        payload = geometry + tail
        header[-1] = zlib.crc32(payload)
        track_halos.write_track(collection, destination, HEADER.pack(*header) + payload)
        return len(seen_chunks), len(seen_instances), 0, 0, 0
    if len(overrides) > 64512:
        raise ValueError('Too many individually edited UV polygons in one track.')
    geometry = bytes(output) if output != source else b''
    # A stock atlas is needed only for explicit per-face UV edits. Every
    # unedited material should keep the game's native texture and palette.
    if original_atlas and not any((record[0] & KEEP_SOURCE_UV) == 0 for record in overrides.values()):
        width, height, pixels = 0, 0, b''
    material_bytes = b''.join(MATERIAL_UV.pack(*(uv if uv and not original_atlas else (0,) * 8)) for uv in defaults)
    override_bytes = b''.join(FACE_UV.pack(key, *overrides[key]) for key in sorted(overrides))
    payload = geometry + material_bytes + override_bytes + pixels
    weld_count = sum(len(mesh_welds) for mesh_welds in welds.values())
    magic = MAGIC
    if weld_count or normals:
        if weld_count > 1048576:
            raise ValueError('Too many welded track vertices.')
        magic = MAGIC_EXTENDED
        payload += EXTENSION.pack(weld_count, len(normals))
        payload += b''.join(WELD.pack(owner, vertex, representative)
                            for owner in sorted(welds) for vertex, representative in welds[owner].items())
        payload += b''.join(FACE_NORMALS.pack(key, normals[key][0], *normals[key][1]) for key in sorted(normals))
    header = HEADER.pack(magic, len(source), zlib.crc32(source), len(geometry),
                         width, height, len(defaults), len(overrides), zlib.crc32(payload))
    track_halos.write_track(collection, destination, header + payload)
    uv_count = sum((record[0] & KEEP_SOURCE_UV) == 0 for record in overrides.values())
    return len(seen_chunks), len(seen_instances), uv_count, weld_count, len(normals)


class EXPORT_OT_nfshs_ps1_track(Operator, ExportHelper):
    bl_idname = 'export_scene.nfshs_ps1_track'
    bl_label = 'Export NFS HS PS1 HD Track'
    filename_ext = '.TRH'
    filter_glob: StringProperty(default='*.TRH', options={'HIDDEN'})
    lighting_only: BoolProperty(name="Lighting Only", default=False, options={'SKIP_SAVE'})
    atlas_path: StringProperty(name='HD Atlas PNG', subtype='FILE_PATH',
                               description='Optional PNG for the full atlas. Otherwise uses the atlas assigned in the scene')

    def invoke(self, context, event):
        collection = _collection(context)
        if collection is None:
            self.report({'ERROR'}, 'Select a track collection imported with the current add-on.')
            return {'CANCELLED'}
        self.filepath = str(Path(collection['nfs_track_source']).with_suffix('.TRH'))
        return ExportHelper.invoke(self, context, event)

    def draw(self, context):
        self.layout.prop(self, 'lighting_only')
        root = _collection(context)
        if root and root.get('nfs_halos'):
            self.layout.label(text='Halo edits update the adjacent .LGT', icon='INFO')
        if root and track_fog.ORIGINAL in root:
            path, index = track_fog.location(root)
            self.layout.label(text=f'Fog edits update {path.name} · {track_fog.VARIANTS[index]}', icon='INFO')
        if not self.lighting_only:
            self.layout.prop(self, 'atlas_path')

    def execute(self, context):
        try:
            collection = _collection(context)
            if collection is None:
                raise ValueError('Select a track collection imported with the current add-on.')
            chunks, objects, uvs, welds, normals = export_track(context, collection, Path(self.filepath), self.atlas_path, self.lighting_only, self.report)
            self.report({'INFO'}, f'Exported {chunks} chunks, {objects} instances, {uvs} UV overrides, '
                                  f'{welds} welded vertices and {normals} faces with authored normals')
            return {'FINISHED'}
        except (OSError, ValueError, IndexError, KeyError, struct.error, zlib.error) as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}


def menu_export(self, context):
    self.layout.operator(EXPORT_OT_nfshs_ps1_track.bl_idname, text='NFS High Stakes PS1 HD Track (.TRH)')


def register():
    bpy.utils.register_class(EXPORT_OT_nfshs_ps1_track)
    bpy.types.TOPBAR_MT_file_export.append(menu_export)


def unregister():
    bpy.types.TOPBAR_MT_file_export.remove(menu_export)
    bpy.utils.unregister_class(EXPORT_OT_nfshs_ps1_track)
