"""Track overlay format shared by the GRP/TRH importer and exporter."""

from dataclasses import dataclass
import struct
import zlib


MAGIC = b'NFS4TRH1'
MAGIC_EXTENDED = b'NFS4TRH2'
HEADER = struct.Struct('<8s8I')
MATERIAL_UV = struct.Struct('<8H')
FACE_UV = struct.Struct('<II8H')
EXTENSION = struct.Struct('<2I')
WELD = struct.Struct('<I2H')
FACE_NORMALS = struct.Struct('<II12h')
FLIP_DIAGONAL = 1 << 31
KEEP_SOURCE_UV = 1 << 30
TRIANGULATED = 1 << 29
FACE_FLAGS = FLIP_DIAGONAL | KEEP_SOURCE_UV | TRIANGULATED
ATLAS_SIZES = {(4096, 768), (8192, 1536)}


@dataclass
class TrackOverride:
    geometry: bytes
    width: int
    height: int
    defaults: list
    faces: dict
    pixels: memoryview
    welds: dict
    normals: dict


def read_overlay(path, source):
    data = memoryview(path.read_bytes())
    if len(data) < HEADER.size:
        raise ValueError(f'{path.name}: incomplete TRH header.')
    magic, source_size, source_crc, geometry_size, width, height, count, face_count, crc = HEADER.unpack_from(data)
    if magic not in (MAGIC, MAGIC_EXTENDED):
        raise ValueError(f'{path.name}: unsupported TRH format.')
    if (source_size, source_crc) != (len(source), zlib.crc32(source)):
        raise ValueError(f'{path.name}: select its original GRP variant.')
    if (geometry_size not in (0, len(source)) or geometry_size % 4
            or ((width, height) != (0, 0) and (width, height) not in ATLAS_SIZES)
            or not 0 < count <= 1024 or face_count > 64512):
        raise ValueError(f'{path.name}: invalid TRH dimensions or counts.')
    payload = data[HEADER.size:]
    faces_start = geometry_size + count * MATERIAL_UV.size
    pixels_start = faces_start + face_count * FACE_UV.size
    pixels_end = pixels_start + width * height * 4
    if len(payload) < pixels_end or zlib.crc32(payload) != crc:
        raise ValueError(f'{path.name}: damaged TRH payload.')

    defaults = [uv if any(uv) else None for uv in MATERIAL_UV.iter_unpack(payload[geometry_size:faces_start])]
    faces = {}
    previous = -1
    for key, material, *uv in FACE_UV.iter_unpack(payload[faces_start:pixels_start]):
        if key <= previous or (material & ~FACE_FLAGS) >= count:
            raise ValueError(f'{path.name}: invalid TRH face record.')
        faces[key] = (material, uv)
        previous = key
    welds, normals = {}, {}
    if magic == MAGIC_EXTENDED:
        extension = payload[pixels_end:]
        if len(extension) < EXTENSION.size:
            raise ValueError(f'{path.name}: incomplete TRH extension.')
        weld_count, normal_count = EXTENSION.unpack_from(extension)
        normals_start = EXTENSION.size + weld_count * WELD.size
        if weld_count > 1048576 or normal_count > face_count or len(extension) != normals_start + normal_count * FACE_NORMALS.size:
            raise ValueError(f'{path.name}: invalid TRH extension counts.')
        previous_weld = (-1, -1)
        for owner, vertex, representative in WELD.iter_unpack(extension[EXTENSION.size:normals_start]):
            lookup = welds.setdefault(owner, {})
            if owner > 65535 or (owner, vertex) <= previous_weld or representative >= vertex or representative in lookup:
                raise ValueError(f'{path.name}: invalid vertex weld.')
            lookup[vertex] = representative
            previous_weld = (owner, vertex)
        for key, smooth, *values in FACE_NORMALS.iter_unpack(extension[normals_start:]):
            if key not in faces or key in normals or smooth > 1:
                raise ValueError(f'{path.name}: invalid corner normals.')
            normals[key] = (smooth, values)
    elif len(payload) != pixels_end:
        raise ValueError(f'{path.name}: unexpected data after the TRH atlas.')
    return TrackOverride(bytes(payload[:geometry_size]), width, height, defaults, faces,
                         payload[pixels_start:pixels_end], welds, normals)


def from_words(words):
    return tuple((words[i] / 65535, 1 - words[i + 1] / 65535) for i in range(0, 8, 2))
