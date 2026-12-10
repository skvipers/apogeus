"""Собрать PDF из HTML-файла целиком в .preview/<имя>.pdf и напечатать число страниц и проблемы вёрстки.
  python tools/_pdf_try.py документ.html
Первая страница картинкой — `python tools/preview.py документ.html`."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apogeus.media import attachments as att  # noqa: E402

if len(sys.argv) != 2:
    print(__doc__)
    sys.exit(2)
src = Path(sys.argv[1])
html = src.read_text(encoding="utf-8")
data = att.render_pdf(html)
out = Path.cwd() / ".preview"
out.mkdir(exist_ok=True)
(out / f"{src.stem}.pdf").write_bytes(data)
print(f"{out / (src.stem + '.pdf')}: {att.pdf_pages(data)} стр.; проблемы: {att.pdf_layout_problems(html, data) or 'нет'}")
