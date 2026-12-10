"""Binary formats for frontend sprites, PS1 bitmap fonts and strings."""

import struct
from collections import Counter
from dataclasses import dataclass

import numpy as np


SPRITE_DEPTHS = {0x40: 4, 0x41: 8, 0x42: 16}
SHADOW_MAGIC = b"NFS4SHD1"
GLYPH = struct.Struct("<HBBHHbbb")
WORD = struct.Struct("<4shhI")


def _uint24(data, offset):
    return int.from_bytes(data[offset:offset + 3], "little")


def _unpack_refpack(data, minimum):
    if data[:2] != b"\x10\xfb" or len(data) < 6:
        raise ValueError("Unsupported PSH compression")
    size = int.from_bytes(data[2:5], "big")
    if not minimum <= size <= minimum + 6:
        raise ValueError("Invalid compressed PSH size")
    result = bytearray()
    cursor = 5
    while cursor < len(data):
        token = data[cursor]
        cursor += 1
        distance = length = 0
        if token < 0x80:
            literal = token & 3
            length = ((token >> 2) & 7) + 3
            distance = ((token & 0x60) << 3) + data[cursor] + 1
            cursor += 1
        elif token < 0xC0:
            a, b = data[cursor:cursor + 2]
            cursor += 2
            literal = a >> 6
            length = (token & 63) + 4
            distance = ((a & 63) << 8) + b + 1
        elif token < 0xE0:
            a, b, c = data[cursor:cursor + 3]
            cursor += 3
            literal = token & 3
            length = ((token & 12) << 6) + c + 5
            distance = ((token & 16) << 12) + (a << 8) + b + 1
        else:
            literal = (token & 3) if token >= 0xFC else ((token & 31) + 1) * 4
        if cursor + literal > len(data) or len(result) + literal + length > size:
            break
        result.extend(data[cursor:cursor + literal])
        cursor += literal
        if token >= 0xFC and len(result) == size:
            return bytes(result)
        if distance > len(result):
            break
        if length:
            block = result[-distance:]
            result.extend((block * ((length + distance - 1) // distance))[:length])
    raise ValueError("Truncated or invalid RefPack stream")


def _pack_refpack(data):
    """Write a valid RefPack stream using literal blocks."""
    out = bytearray(b"\x10\xfb" + len(data).to_bytes(3, "big"))
    end = len(data) & ~3
    for start in range(0, end, 112):
        block = data[start:min(end, start + 112)]
        out.append(0xE0 + len(block) // 4 - 1)
        out.extend(block)
    out.append(0xFC + len(data) - end)
    out.extend(data[end:])
    return bytes(out)


def _read_pixels(data, width, height, stride, depth, high_nibble=False):
    rows = np.frombuffer(data, np.uint8, stride * height).reshape(height, stride)
    if depth == 16:
        return rows.view("<u2")[:, :width]
    if depth == 8:
        return rows[:, :width]
    packed = rows[:, :(width + 1) // 2]
    samples = np.empty((height, packed.shape[1] * 2), dtype=np.uint8)
    samples[:, int(high_nibble)::2] = packed & 15
    samples[:, int(not high_nibble)::2] = packed >> 4
    return samples[:, :width]


def _write_pixels(original, values, stride, depth, high_nibble=False):
    height, width = values.shape
    result = bytearray(original)
    rows = np.frombuffer(result, np.uint8, stride * height).reshape(height, stride)
    if depth == 16:
        rows.view("<u2")[:, :width] = values
    elif depth == 8:
        rows[:, :width] = values
    else:
        first = 4 if high_nibble else 0
        even, odd = values[:, ::2], values[:, 1::2]
        for column, shift in ((even, first), (odd, 4 - first)):
            region = rows[:, :column.shape[1]]
            region[:] = (region & (255 ^ (15 << shift))) | (column << shift)
    return bytes(result)


def _rgba(words):
    result = np.empty((*words.shape, 4), dtype=np.float32)
    for channel, shift in enumerate((0, 5, 10)):
        result[..., channel] = ((words >> shift) & 31) / 31
    result[..., 3] = np.where(words == 0, 0, np.where(words & 0x8000, .5, 1))
    return result


def _rgb555(rgba):
    colors = np.rint(np.clip(rgba[..., :3], 0, 1) * 31).astype(np.uint16)
    words = colors[..., 0] | (colors[..., 1] << 5) | (colors[..., 2] << 10)
    alpha = rgba[..., 3]
    return np.where(alpha < .125, 0, np.where(alpha < .75, words | 0x8000, np.maximum(words, 1)))


def _indexed_pixels(old_indices, palette, words):
    indices = old_indices.copy()
    changed = palette[old_indices] != words
    replacement = palette.copy()
    used = set(int(index) for index in old_indices[~changed])
    color_to_index = {}
    for index, value in enumerate(palette):
        color_to_index[int(value)] = index
    counts = Counter(int(word) for word in words[changed])
    used.update(color_to_index[word] for word in counts if word in color_to_index)
    free = [index for index in reversed(range(len(palette))) if index not in used]
    unresolved = []
    for word, _ in counts.most_common():
        if word in color_to_index:
            continue
        if free:
            index = free.pop()
            color_to_index[word] = index
            replacement[index] = word
        else:
            unresolved.append(word)
    if unresolved:
        choices = _rgba(replacement)
        for word, color in zip(unresolved, _rgba(np.array(unresolved, dtype=np.uint16))):
            distance = (choices - color) ** 2
            distance[:, 3] *= 32
            color_to_index[word] = int(np.argmin(distance.sum(axis=1)))
    lookup = np.zeros(65536, dtype=np.uint8)
    for word in counts:
        lookup[word] = color_to_index[word]
    indices[changed] = lookup[words[changed]]
    return indices, replacement


@dataclass(frozen=True)
class Sprite:
    index: int
    tag: str
    start: int
    end: int
    width: int
    height: int
    depth: int
    palette_offset: int
    compressed: bool

    @property
    def stride(self):
        return ((self.width * self.depth + 15) // 16) * 2

    def _planes(self, block):
        if self.compressed:
            pixels = _unpack_refpack(block[16:self.palette_offset], self.stride * self.height)
        else:
            pixels = block[16:self.palette_offset or len(block)]
        values = _read_pixels(pixels, self.width, self.height, self.stride, self.depth)
        palette = None
        if self.depth < 16:
            pos = self.palette_offset
            palette_width = struct.unpack_from("<H", block, pos + 4)[0]
            if not (pos >= 16 and block[pos] & 0xF7 == 0x23 and 0 < palette_width <= 1 << self.depth):
                raise ValueError(f"{self.tag}: unsupported PSH palette")
            palette = np.frombuffer(block, "<u2", palette_width, pos + 16)
            if values.max() >= len(palette):
                raise ValueError(f"{self.tag}: PSH palette index out of bounds")
        return pixels, values, palette

    def decode(self, data):
        _, values, palette = self._planes(data[self.start:self.end])
        return _rgba(values if palette is None else palette[values])

    def encode(self, data, image, pivot):
        block = data[self.start:self.end]
        pixels, values, palette = self._planes(block)
        words = _rgb555(image)
        original_words = values if palette is None else palette[values]
        if not np.array_equal(words, original_words):
            if palette is not None:
                words, colors = _indexed_pixels(values, palette, words)
            encoded = _write_pixels(pixels, words, self.stride, self.depth)
            tail = bytearray(block[self.palette_offset:]) if self.palette_offset else bytearray()
            if palette is not None:
                tail[16:16 + colors.nbytes] = colors.tobytes()
            header = bytearray(block[:16])
            if self.compressed:
                encoded = _pack_refpack(encoded)
                region_size = max(self.palette_offset - 16, (len(encoded) + 7) & ~7)
                encoded = encoded.ljust(region_size, b"\0")
            if self.palette_offset:
                header[1:4] = (16 + len(encoded)).to_bytes(3, "little")
            block = header + encoded + tail
        if pivot != struct.unpack_from("<hh", block, 8):
            block = bytearray(block)
            struct.pack_into("<hh", block, 8, *pivot)
        return block


def psh_directory(data):
    if data[:4] != b"SHPP" or len(data) < 16:
        raise ValueError("Expected a PS1 SHPP texture bank")
    size, count = struct.unpack_from("<II", data, 4)
    table_end = 16 + 8 * count
    if not table_end <= size <= len(data):
        raise ValueError("Invalid PSH directory")
    entries = [struct.unpack_from("<4sI", data, 16 + 8 * i) for i in range(count)]
    offsets = sorted(set(offset for _, offset in entries))
    boundaries = dict(zip(offsets, offsets[1:] + [size]))
    sprites = []
    for index, (tag, start) in enumerate(entries):
        end = boundaries[start]
        if not table_end <= start <= end - 16:
            raise ValueError("Invalid PSH sprite offset")
        kind = data[start]
        depth = SPRITE_DEPTHS.get(kind & 0x77)
        width, height = struct.unpack_from("<HH", data, start + 4)
        palette = _uint24(data, start + 1)
        if depth is None or not 0 < width <= 4096 or not 0 < height <= 4096:
            raise ValueError(f"Unsupported PSH sprite #{index}: 0x{kind:02X}")
        if palette and not 16 <= palette <= end - start - 16:
            raise ValueError(f"Invalid palette offset in PSH sprite #{index}")
        sprites.append(Sprite(index, tag.decode("ascii", "replace").rstrip(), start, end,
                              width, height, depth, palette, bool(kind & 128)))
    return size, sprites


def rebuild_psh(data, size, sprites, edited, trailer):
    if not edited:
        return data[:size] + trailer
    by_offset = {sprites[index].start: block for index, block in edited.items()}
    offsets = sorted({sprite.start: sprite.end for sprite in sprites}.items())
    result = bytearray(data[:offsets[0][0]])
    new_offsets = {}
    for old_start, old_end in offsets:
        new_offsets[old_start] = len(result)
        result.extend(by_offset.get(old_start, data[old_start:old_end]))
    for sprite in sprites:
        struct.pack_into("<I", result, 20 + 8 * sprite.index, new_offsets[sprite.start])
    struct.pack_into("<I", result, 4, len(result))
    return bytes(result) + trailer


def shadow_image(trailer):
    if not trailer.startswith(SHADOW_MAGIC) or len(trailer) < 12:
        return None
    width, height = struct.unpack_from("<HH", trailer, 8)
    if not 0 < width <= 1024 or not 0 < height <= 1024 or len(trailer) < 12 + width * height:
        raise ValueError("Invalid showroom HD shadow")
    alpha = np.frombuffer(trailer, np.uint8, width * height, 12).reshape(height, width)
    rgba = np.zeros((height, width, 4), dtype=np.float32)
    rgba[..., 3] = alpha / 255
    return rgba


def font_directory(data):
    if data[:4] != b"FNTP" or len(data) < 32:
        raise ValueError("Expected a PS1 FNTP bitmap font")
    count = struct.unpack_from("<H", data, 10)[0]
    table, _, shape = struct.unpack_from("<III", data, 20)
    if not 32 <= table <= table + count * GLYPH.size <= shape <= len(data) - 16:
        raise ValueError("Invalid PFN offsets")
    width, height = struct.unpack_from("<HH", data, shape + 4)
    stride = ((width * 4 + 31) // 32) * 4
    if data[shape] & 0x77 != 0x40 or not width or not height or shape + 16 + stride * height > len(data):
        raise ValueError("Unsupported PFN atlas")
    glyphs = [GLYPH.unpack_from(data, table + n * GLYPH.size) for n in range(count)]
    return width, height, stride, shape + 16, table, glyphs


def font_pixels(samples, threshold):
    rgba = np.empty((*samples.shape, 4), dtype=np.float32)
    rgba[..., :3] = np.where(samples < threshold, 0, samples / 15)[..., None]
    rgba[..., 3] = samples >= threshold
    return rgba


def read_font_pixels(data, font):
    width, height, stride, pixels, _, _ = font
    return _read_pixels(data[pixels:], width, height, stride, 4, high_nibble=True)


def edit_font(data, font, image, glyphs, threshold):
    width, height, stride, pos, table, original_glyphs = font
    samples = read_font_pixels(data, font)
    preview = font_pixels(samples, threshold)
    changed = np.max(np.abs(image - preview), axis=2) > 1 / 255
    intensity = np.max(image[..., :3], axis=2) * image[..., 3]
    levels = np.rint(np.clip(intensity, 0, 1) * 15).astype(np.uint8)
    values = np.where(changed, levels, samples)
    end = pos + stride * height
    out = bytearray(data)
    out[pos:end] = _write_pixels(data[pos:end], values, stride, 4, high_nibble=True)
    if len(glyphs) != len(original_glyphs):
        raise ValueError("Keep the original number of glyphs")
    for index, (original, glyph) in enumerate(zip(original_glyphs, glyphs)):
        code, w, h, u, v, *_ = glyph
        if code != original[0]:
            raise ValueError(f"Keep the original glyph code at row {index}")
        if glyph != original and (u + w > width or v + h > height):
            raise ValueError(f"Glyph {code} extends beyond the atlas")
        GLYPH.pack_into(out, table + index * GLYPH.size, *glyph)
    return bytes(out)


def word_directory(data):
    if len(data) < WORD.size:
        raise ValueError("Expected an NFS4 menu text table")
    end = WORD.unpack_from(data)[3]
    if not WORD.size <= end < len(data) or end % WORD.size:
        raise ValueError("Invalid menu text directory")
    rows = []
    for record in range(0, end, WORD.size):
        _, x, y, offset = WORD.unpack_from(data, record)
        stop = data.find(b"\0", offset)
        if offset < end or stop < 0:
            raise ValueError("Invalid menu string offset")
        rows.append((x, y, data[offset:stop].decode("latin-1")))
    return rows


def edit_words(data, rows):
    original_rows = word_directory(data)
    if len(rows) != len(original_rows):
        raise ValueError("Keep the original number of menu strings")
    out = bytearray(data)
    pool_start = len(rows) * WORD.size
    pool_shift = 0
    for index, ((_, _, original_text), (x, y, string)) in enumerate(zip(original_rows, rows)):
        if not isinstance(string, str) or "\0" in string:
            raise ValueError(f"Invalid text for menu string {index}")
        record = index * WORD.size
        prefix, _, _, offset = WORD.unpack_from(data, record)
        offset += pool_shift
        if string != original_text:
            new_text = string.encode("latin-1") + b"\0"
            if index == 0:
                # The first offset also marks the end of the record table.
                pool_shift = len(new_text)
                out[pool_start:pool_start] = new_text
            else:
                offset = len(out)
                out.extend(new_text)
        WORD.pack_into(out, record, prefix, x, y, offset)
    return bytes(out)
