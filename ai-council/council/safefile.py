"""Надёжная запись файлов настроек (аудит F-01, F-04).

* ``write_atomic`` — временный файл рядом и переименование: при обрыве записи (нет места, выключили сервер)
  остаётся прежний файл целиком, а не половина нового.
* ``write_in_place`` — для config.yaml: он подключён в контейнер отдельным томом (один файл), его нельзя
  заменить переименованием. Поэтому: проверяем свободное место, пишем поверх, сбрасываем на диск, перечитываем
  и сверяем; если что-то пошло не так — возвращаем прежний текст.
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

SPACE_MARGIN = 64 * 1024  # запас свободного места сверх размера файла


class WriteError(OSError):
    pass


def _fsync(f) -> None:
    f.flush()
    try:
        os.fsync(f.fileno())
    except OSError:  # не все файловые системы это умеют — не повод отказываться от записи
        pass


def write_atomic(path: str | Path, text: str) -> None:
    path = Path(path)
    tmp = path.with_name(f".{path.name}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            _fsync(f)
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def free_space(path: str | Path) -> int | None:
    try:
        return shutil.disk_usage(Path(path)).free
    except OSError:
        return None


def write_in_place(path: str | Path, text: str, old: str | None = None) -> None:
    """Пишет ``text`` поверх ``path``. ``old`` — прежнее содержимое: вернём его, если запись не удалась.

    Ошибка — ``WriteError`` (с пояснением, удалось ли вернуть прежний текст) или ``PermissionError``.
    """
    path = Path(path)
    need = len(text.encode("utf-8"))
    have = len(old.encode("utf-8")) if old is not None else 0
    free = free_space(path)
    if free is not None and free + have < need + SPACE_MARGIN:
        raise WriteError(f"на диске мало места ({free // 1024} КБ свободно) — {path.name} не изменён")
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
            _fsync(f)
        if path.read_text(encoding="utf-8") == text:
            return
        problem = "после записи файл прочитался не так, как записан"
    except PermissionError:
        raise
    except (OSError, UnicodeDecodeError) as e:
        problem = str(e)
    if old is None:
        raise WriteError(f"{path.name} записан не полностью: {problem}")
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(old)
            _fsync(f)
    except OSError as e:
        raise WriteError(f"{path.name} записан не полностью ({problem}), и прежний текст вернуть не удалось: {e}. "
                         "Программа работает на последних исправных настройках; восстановите файл из резервной "
                         "копии («Настройки → Программа → Резервные копии настроек»)") from e
    raise WriteError(f"не удалось записать {path.name} ({problem}) — оставлены прежние настройки")
