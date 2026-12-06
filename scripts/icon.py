from pathlib import Path
import struct
import sys
import zlib

SIZE = 180
navy = (16, 38, 69)
orange = (239, 120, 36)
cream = (255, 244, 232)
cells = [bytearray(navy * SIZE) for _ in range(SIZE)]


def line(x1, y1, x2, y2, color, width=7):
    steps = max(abs(x2 - x1), abs(y2 - y1), 1)
    for step in range(steps + 1):
        x = round(x1 + step * (x2 - x1) / steps)
        y = round(y1 + step * (y2 - y1) / steps)
        for row in range(y - width // 2, y + width // 2 + 1):
            for col in range(x - width // 2, x + width // 2 + 1):
                if 0 <= row < SIZE and 0 <= col < SIZE:
                    cells[row][3 * col:3 * col + 3] = bytes(color)


def chunk(name, payload):
    return struct.pack(">I", len(payload)) + name + payload + struct.pack(">I", zlib.crc32(name + payload))


for y, left, right in [(63, 24, 156), (128, 24, 156), (146, 56, 124)]:
    line(left, y, right, y, orange)
for segment in [(45, 111, 45, 80), (45, 80, 71, 80), (71, 80, 71, 96),
                (71, 96, 45, 96), (87, 111, 87, 80), (87, 80, 105, 97),
                (105, 97, 123, 80), (123, 80, 123, 111)]:
    line(*segment, cream)
png = bytes.fromhex("89504e470d0a1a0a")
png += chunk(b"IHDR", struct.pack(">IIBBBBB", SIZE, SIZE, 8, 2, 0, 0, 0))
png += chunk(b"IDAT", zlib.compress(b"".join(b"\0" + row for row in cells)))
Path(sys.argv[1]).write_bytes(png + chunk(b"IEND", b""))
