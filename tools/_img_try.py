"""Настоящий прогон ClaudeCodeProvider с картинкой (платный, ручной): python tools/_img_try.py [файл.png]"""
import struct
import sys
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from apogeus.llm.providers import ClaudeCodeProvider  # noqa: E402


def red_png(w=64, h=64) -> bytes:
    raw = b"".join(b"\x00" + b"\xff\x00\x00" * w for _ in range(h))

    def chunk(t, d):
        c = struct.pack(">I", len(d)) + t + d
        return c + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


data = Path(sys.argv[1]).read_bytes() if len(sys.argv) > 1 else red_png()
p = ClaudeCodeProvider(model="haiku", timeout_s=120, workdir=Path(__file__).resolve().parent.parent / ".preview" / "claude_tmp")
c = p.complete("Отвечай по-русски одной короткой фразой.", "Какого цвета картинка?", images=[("image/png", data)])
print(repr(c.text), c.cost_usd)
