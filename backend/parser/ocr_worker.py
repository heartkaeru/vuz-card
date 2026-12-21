"""Render and recognize one PDF page in a short-lived, time-limited process."""

import math
from pathlib import Path
import os
import sys


def main():
    import pypdfium2 as pdfium
    import tesserocr

    languages = os.getenv("PARSER_OCR_LANG", "rus+eng")
    local = Path(sys.prefix) / "tessdata"
    path = os.getenv("TESSDATA_PREFIX") or str(
        local if local.is_dir() else "/usr/share/tesseract-ocr/5/tessdata"
    )
    if not all((Path(path) / (lang + ".traineddata")).is_file() for lang in languages.split("+")):
        return 2
    with pdfium.PdfDocument(sys.stdin.buffer.read()) as pdf:
        page = pdf[int(sys.argv[1]) - 1]
        width, height = page.get_size()
        # 250 DPI for a typical sheet, bounded even for very large media boxes.
        scale = min(250 / 72, math.sqrt(8_000_000 / (width * height)), 5000 / max(width, height))
        bitmap = page.render(scale=scale, grayscale=True)
        with tesserocr.PyTessBaseAPI(path=path, lang=languages, psm=tesserocr.PSM.AUTO) as api:
            api.SetImage(bitmap.to_pil())
            sys.stdout.buffer.write(api.GetUTF8Text().strip().encode("utf-8"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
