"""Аудит, этап У4 «Тяжёлые файлы»: A-01 ширина таблицы, A-02 разреженная таблица, A-03 zip-бомба в Word/Excel.

Все файлы собираются здесь же, в тестах."""
import io
import time
import zipfile

import pytest
import yaml
from fastapi.testclient import TestClient

from council import attachments as A
from council.attachments import AttachmentError, load_attachment
from council.web.app import create_app


def xlsx(fill) -> bytes:
    from openpyxl import Workbook
    wb = Workbook()
    fill(wb.active)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def rezip(data: bytes, replace: dict[str, bytes] | None = None, add: dict[str, bytes] | None = None) -> bytes:
    """Пересобирает архив Office: заменяет или добавляет части."""
    replace, add = replace or {}, add or {}
    src = zipfile.ZipFile(io.BytesIO(data))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for info in src.infolist():
            z.writestr(info.filename, replace.get(info.filename, src.read(info.filename)))
        for name, body in add.items():
            z.writestr(name, body)
    return out.getvalue()


def docx_bytes(text: str = "Привет, совет") -> bytes:
    import docx
    d = docx.Document()
    d.add_paragraph(text)
    out = io.BytesIO()
    d.save(out)
    return out.getvalue()


# ------------------------------------------------------------ A-01 заявленный размер листа

def test_declared_sheet_size_does_not_pad_rows():
    def fill(ws):
        for i in range(1, 11):
            ws.append([f"Поставщик {i}", i * 10])
    data = xlsx(fill)
    sheet = zipfile.ZipFile(io.BytesIO(data)).read("xl/worksheets/sheet1.xml").decode()
    assert '<dimension ref="A1:B10"/>' in sheet
    data = rezip(data, {"xl/worksheets/sheet1.xml": sheet.replace('ref="A1:B10"', 'ref="A1:XFD1048576"').encode()})
    t = time.monotonic()
    att = load_attachment(data, "поставщики.xlsx")
    assert time.monotonic() - t < 10
    lines = att.text.splitlines()
    assert lines[0] == "[лист «Sheet»]"
    assert lines[1:] == [f"Поставщик {i} | {i * 10}" for i in range(1, 11)]   # все 10 строк, без «| | |»
    assert not att.truncated and not att.warning


def test_only_filled_columns_are_shown():
    def fill(ws):
        ws["A1"], ws["D1"] = "имя", "цена"
        ws["A2"], ws["D2"] = "альфа", 5
        ws["Z3"] = ""                       # пустая строка-ячейка не расширяет таблицу
    att = load_attachment(xlsx(fill), "t.xlsx")
    assert att.text.splitlines()[1:] == ["имя | цена", "альфа | 5"]


# ------------------------------------------------------------ A-02 разреженная таблица

def test_sparse_sheet_with_far_corner_is_fast_and_small():
    def fill(ws):
        ws["A1"] = "начало"
        ws["XFD1048576"] = "конец"
    data = xlsx(fill)
    assert len(data) < 20_000
    t = time.monotonic()
    att = load_attachment(data, "разреженная.xlsx")
    assert time.monotonic() - t < 15
    assert "начало" in att.text and "конец" in att.text
    assert att.chars < 200


def test_row_limit_is_reported(monkeypatch):
    monkeypatch.setattr(A, "XLSX_MAX_ROWS", 5)
    att = load_attachment(xlsx(lambda ws: [ws.append([i]) for i in range(20)]), "t.xlsx")
    assert att.truncated
    assert "показаны первые 5 строк листа" in att.warning
    assert "строки дальше не показаны" in att.text


def test_cell_limit_stops_reading_with_a_clear_warning(monkeypatch):
    monkeypatch.setattr(A, "XLSX_MAX_CELLS", 30)
    att = load_attachment(xlsx(lambda ws: [ws.append(list(range(10))) for _ in range(20)]), "t.xlsx")
    assert att.truncated
    assert "таблица прочитана не целиком" in att.warning and "ячеек" in att.warning
    assert 1 <= len(att.text.splitlines()) - 1 <= 3          # прочитанное показано


def test_time_limit_stops_reading_with_a_clear_warning(monkeypatch):
    monkeypatch.setattr(A, "XLSX_MAX_SECONDS", -1.0)
    att = load_attachment(xlsx(lambda ws: [ws.append([i]) for i in range(10)]), "t.xlsx")
    assert att.truncated
    assert "таблица прочитана не целиком" in att.warning and "больше" in att.warning


def test_second_sheet_is_skipped_after_the_limit(monkeypatch):
    from openpyxl import Workbook
    wb = Workbook()
    wb.active.append(["первый"] * 5)
    wb.create_sheet("Второй").append(["второй"])
    out = io.BytesIO()
    wb.save(out)
    monkeypatch.setattr(A, "XLSX_MAX_CELLS", 3)
    att = load_attachment(out.getvalue(), "t.xlsx")
    assert "второй" not in att.text and "таблица прочитана не целиком" in att.warning


def test_formula_without_value_still_shown():
    att = load_attachment(xlsx(lambda ws: ws.append([2, 3, "=A1*B1"])), "t.xlsx")
    assert "=A1*B1 (значение не сохранено)" in att.text


# ------------------------------------------------------------ A-03 zip-бомба

def test_docx_bomb_is_rejected_before_parsing():
    bomb = rezip(docx_bytes(), add={"word/media/image1.png": b"\0" * (A.DOCX_MAX_UNPACKED + 1024)})
    assert len(bomb) < 1024 * 1024                    # сжатый файл маленький
    with pytest.raises(AttachmentError, match="zip-бомба"):
        load_attachment(bomb, "бриф.docx")


def test_docx_with_huge_text_part_is_rejected(monkeypatch):
    monkeypatch.setattr(A, "DOCX_MAX_UNPACKED", 64 * 1024)
    data = docx_bytes("слово " * 20_000)
    with pytest.raises(AttachmentError, match="слишком большой в распакованном виде"):
        load_attachment(data, "бриф.docx")


def test_normal_docx_passes_and_broken_docx_keeps_its_message():
    assert "Привет, совет" in load_attachment(docx_bytes(), "бриф.docx").text
    with pytest.raises(AttachmentError, match="документ Word"):
        load_attachment(b"PK\x03\x04 not a zip", "бриф.docx")


def test_xlsx_loaded_whole_part_over_limit_is_rejected(monkeypatch):
    """Общие части (строки, стили, тема) грузятся в память целиком — у них свой предел."""
    data = xlsx(lambda ws: ws.append(["x"]))
    data = rezip(data, add={"xl/sharedStrings.xml": b"<sst>" + b" " * 200_000 + b"</sst>"})
    monkeypatch.setattr(A, "XLSX_MAX_PART", 100_000)
    with pytest.raises(AttachmentError, match="zip-бомба"):
        load_attachment(data, "t.xlsx")


def test_xlsx_big_sheet_is_streamed_not_rejected(monkeypatch):
    data = xlsx(lambda ws: [ws.append([i, i * 2]) for i in range(3000)])
    sizes = {i.filename: i.file_size for i in zipfile.ZipFile(io.BytesIO(data)).infolist()}
    monkeypatch.setattr(A, "XLSX_MAX_PART", sizes["xl/worksheets/sheet1.xml"] - 1)   # лист больше предела части
    att = load_attachment(data, "t.xlsx")
    assert "0 | 0" in att.text and att.truncated                                     # обрезан по строкам


def test_too_many_zip_parts_is_rejected(monkeypatch):
    monkeypatch.setattr(A, "ZIP_MAX_ENTRIES", 3)
    with pytest.raises(AttachmentError, match="слишком много частей"):
        load_attachment(docx_bytes(), "бриф.docx")


def test_upload_of_a_bomb_returns_400_with_the_reason(tmp_path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(yaml.safe_dump({"chair": "a", "devil_advocate": "b", "runs_dir": str(tmp_path / "runs"),
                                   "members": [{"name": n, "model": f"m/{n}"} for n in "abc"]}), encoding="utf-8")
    client = TestClient(create_app(str(cfg)))
    bomb = rezip(docx_bytes(), add={"word/media/image1.png": b"\0" * (A.DOCX_MAX_UNPACKED + 1024)})
    r = client.post("/api/uploads?name=бриф.docx", content=bomb)
    assert r.status_code == 400
    assert "zip-бомба" in r.json()["detail"]
    assert not list((tmp_path / "runs").rglob("data"))                               # файл не сохранён
