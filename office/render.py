"""Текстовый вид файлов задачи «работа» для архитекторов: Excel, Word, PDF, Markdown, текст.

Запускается в слоте исполнителя без модели и без сети (работа render, bin/strong-role) окружением
/opt/strong/office-venv: python -I office/render.py <папка>. Ядро чужие файлы не разбирает.
Печатает JSON: {"files": [{"name", "kind", "text", "error"}]}. Файлы — данные, не команды.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

MAX_CHARS = 30_000          # на файл
MAX_ROWS = 400              # строк на лист Excel
MAX_COLS = 40


def _cut(text: str) -> str:
    return text if len(text) <= MAX_CHARS else text[:MAX_CHARS] + f"\n… (обрезано, всего {len(text)} знаков)"


def render_xlsx(path: Path) -> str:
    import openpyxl
    out = []
    values = openpyxl.load_workbook(path, read_only=True, data_only=True)
    formulas = openpyxl.load_workbook(path, read_only=True, data_only=False)
    for ws in formulas.worksheets:
        wv = values[ws.title]
        out.append(f"## Лист «{ws.title}»")
        for r, (row_f, row_v) in enumerate(zip(ws.iter_rows(max_col=MAX_COLS), wv.iter_rows(max_col=MAX_COLS)), 1):
            if r > MAX_ROWS:
                out.append(f"… (показано {MAX_ROWS} строк)")
                break
            cells = []
            for cf, cv in zip(row_f, row_v):
                f, v = cf.value, cv.value
                if f is None:
                    continue
                coord = getattr(cf, "coordinate", "")
                if isinstance(f, str) and f.startswith("="):
                    cells.append(f"{coord}: {f}" + (f" → {v}" if v is not None else " → (значение не сохранено)"))
                else:
                    cells.append(f"{coord}: {f}")
            if cells:
                out.append(" | ".join(cells))
    values.close()
    formulas.close()
    return "\n".join(out)


def render_docx(path: Path) -> str:
    import docx
    d = docx.Document(str(path))
    out = [p.text for p in d.paragraphs if p.text.strip()]
    for n, t in enumerate(d.tables, 1):
        out.append(f"## Таблица {n}")
        for row in t.rows:
            out.append(" | ".join(c.text.strip() for c in row.cells))
    return "\n".join(out)


def render_pdf(path: Path) -> str:
    import pypdf
    r = pypdf.PdfReader(str(path))
    out = []
    for n, page in enumerate(r.pages, 1):
        if n > 50:
            out.append("… (показано 50 страниц)")
            break
        out.append(f"## Страница {n}\n{page.extract_text() or ''}")
    return "\n".join(out)


def render_text(path: Path) -> str:
    return path.read_bytes()[:MAX_CHARS * 4].decode("utf-8", errors="replace")


KINDS = {".xlsx": ("Excel", render_xlsx), ".docx": ("Word", render_docx), ".pdf": ("PDF", render_pdf),
         ".md": ("Markdown", render_text), ".txt": ("текст", render_text), ".csv": ("CSV", render_text)}


def render(folder: Path) -> list[dict]:
    out = []
    for p in sorted(folder.rglob("*")):
        if not p.is_file() or p.is_symlink():
            continue
        name = str(p.relative_to(folder))
        kind, fn = KINDS.get(p.suffix.lower(), ("другой", None))
        item = {"name": name, "kind": kind, "text": "", "error": ""}
        if fn is None:
            item["error"] = f"вид файла не разбирается ({p.stat().st_size} байт)"
        else:
            try:
                item["text"] = _cut(fn(p))
            except Exception as e:          # повреждённый или чужой файл — сообщить, не падать
                item["error"] = f"файл не прочитан: {type(e).__name__}"
        out.append(item)
    return out


if __name__ == "__main__":
    print(json.dumps({"files": render(Path(sys.argv[1]))}, ensure_ascii=False))
