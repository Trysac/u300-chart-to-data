"""PNG loading, using PNG files encoded here with zlib."""

import struct
import zlib

import pytest

from chart_to_data import Calibration, ChartError, extract_bars, load_image

SIGNATURE = b"\x89PNG\r\n\x1a\n"
WHITE, BLUE = (255, 255, 255), (31, 119, 180)


def _chunk(kind: bytes, body: bytes) -> bytes:
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))


def _filtered(rows: list[bytes], bpp: int) -> bytes:
    """Apply filter types 0 to 4 in turn, one per row."""
    out, previous = bytearray(), bytes(len(rows[0]))
    for y, row in enumerate(rows):
        kind = y % 5
        out.append(kind)
        for i, value in enumerate(row):
            a = row[i - bpp] if i >= bpp else 0
            b = previous[i]
            c = previous[i - bpp] if i >= bpp else 0
            p = a + b - c
            paeth = min((abs(p - a), 0, a), (abs(p - b), 1, b), (abs(p - c), 2, c))[2]
            out.append((value - (0, a, b, (a + b) // 2, paeth)[kind]) & 0xFF)
        previous = row
    return bytes(out)


def _png(
    rows: list[bytes],
    width: int,
    color_type: int,
    *,
    depth: int = 8,
    interlace: int = 0,
    palette: bytes = b"",
    transparency: bytes = b"",
) -> bytes:
    bpp = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color_type]
    header = struct.pack(">IIBBBBB", width, len(rows), depth, color_type, 0, 0, interlace)
    data = SIGNATURE + _chunk(b"IHDR", header)
    if palette:
        data += _chunk(b"PLTE", palette)
    if transparency:
        data += _chunk(b"tRNS", transparency)
    return data + _chunk(b"IDAT", zlib.compress(_filtered(rows, bpp))) + _chunk(b"IEND", b"")


def _chart() -> list[list[tuple[int, int, int]]]:
    pixels = [[WHITE] * 100 for _ in range(100)]
    for left, right, top in ((20, 30, 50), (40, 50, 30), (60, 70, 70)):
        for y in range(top, 90):
            pixels[y][left:right] = [BLUE] * (right - left)
    return pixels


@pytest.mark.parametrize("color_type", [2, 3, 6])
def test_bars_are_read_from_a_png_chart(color_type: int) -> None:
    pixels = _chart()
    if color_type == 3:
        rows = [bytes(int(p == BLUE) for p in row) for row in pixels]
        data = _png(rows, 100, 3, palette=bytes(WHITE + BLUE))
    else:
        alpha = (255,) if color_type == 6 else ()
        rows = [bytes(v for p in row for v in (*p, *alpha)) for row in pixels]
        data = _png(rows, 100, color_type)
    image = load_image(data)
    assert image.pixels == bytes(v for row in pixels for p in row for v in p)
    calibration = Calibration.from_points((90, 0.0), (10, 100.0))
    bars = extract_bars(image, (10, 10, 90, 90), calibration, BLUE)
    assert [bar.value for bar in bars] == [50.0, 75.0, 25.0]


def test_gray_and_transparency_are_composited_over_white() -> None:
    assert load_image(_png([bytes([0, 200])], 2, 0)).pixels == bytes([0] * 3 + [200] * 3)
    assert load_image(_png([bytes([0, 0, 0, 255])], 2, 4)).pixels == bytes([255] * 3 + [0] * 3)
    assert load_image(_png([bytes([0, 0, 0, 0])], 1, 6)).pixels == bytes([255] * 3)
    indexed = _png([bytes([0, 1])], 2, 3, palette=bytes(6), transparency=bytes([0]))
    assert load_image(indexed).pixels == bytes([255] * 3 + [0] * 3)


GOOD = _png([bytes(3)], 1, 2)


@pytest.mark.parametrize(
    ("data", "code"),
    [
        (_png([bytes(3)], 1, 2, depth=16), "unsupported_image"),
        (_png([bytes(3)], 1, 2, interlace=1), "unsupported_image"),
        (_png([bytes(1)], 1, 3), "invalid_image"),
        (_png([bytes([5])], 1, 3, palette=bytes(3)), "invalid_image"),
        (GOOD[:30], "invalid_image"),
        (GOOD[:-20] + bytes(20), "invalid_image"),
        (
            _png([bytes(3), bytes(3)], 1, 2).replace(
                b"\x00\x00\x00\x02\x08", b"\x00\x00\x00\x01\x08"
            ),
            "invalid_image",
        ),
        (SIGNATURE, "invalid_image"),
    ],
)
def test_bad_or_unsupported_png_is_refused(data: bytes, code: str) -> None:
    with pytest.raises(ChartError) as caught:
        load_image(data)
    assert caught.value.code == code


def test_pixel_limit_applies_before_inflating() -> None:
    with pytest.raises(ChartError) as caught:
        load_image(_png([bytes(30)] * 10, 10, 2), max_pixels=99)
    assert caught.value.code == "image_too_large"


@pytest.mark.parametrize("depth", [1, 2, 4])
def test_low_bit_depth_palette_and_gray_are_unpacked(depth: int) -> None:
    """Encoders write palette images with few colors using 1, 2 or 4 bits per pixel."""
    values = [0, 1, 1, 0, 1, 0, 0, 1, 1]
    bits = "".join(format(v, f"0{depth}b") for v in values)
    bits += "0" * (-len(bits) % 8)
    row = int(bits, 2).to_bytes(len(bits) // 8, "big")
    palette = bytes(WHITE + BLUE)
    indexed = load_image(_png([row, row], 9, 3, depth=depth, palette=palette))
    assert indexed.pixels == bytes(c for v in values * 2 for c in (WHITE, BLUE)[v])
    gray = load_image(_png([row], 9, 0, depth=depth))
    step = 255 // (2**depth - 1)
    assert gray.pixels == bytes(v * step for v in values for _ in range(3))


@pytest.mark.parametrize(("color_type", "depth"), [(0, 1), (0, 8), (2, 8), (3, 8)])
def test_empty_transparency_chunk_never_escapes_as_another_error(
    color_type: int, depth: int
) -> None:
    row = bytes(3) if color_type == 2 else bytes(1)
    data = _png([row], 1, color_type, depth=depth, palette=bytes(3))
    broken = data.replace(
        _chunk(b"PLTE", bytes(3)), _chunk(b"tRNS", b"") + _chunk(b"PLTE", bytes(3))
    )
    assert load_image(broken).pixels == bytes(3)
