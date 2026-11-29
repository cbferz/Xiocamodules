#!/usr/bin/env python3
"""Безопасно добавляет поддержку CAPTCHA callback в Xioca events.py."""

from __future__ import annotations

import argparse
import datetime as dt
import shutil
import sys
from pathlib import Path

OLD = """        if user_id not in {owner_id, *allowed}:
"""
NEW = """        is_captcha_callback = bool(call.data and call.data.startswith("xcap:"))
        if user_id not in {owner_id, *allowed} and not is_captcha_callback:
"""


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Разрешить только callback с префиксом xcap: для капчи Xioca."
    )
    parser.add_argument(
        "events_file",
        nargs="?",
        default="xioca/bot/events.py",
        help="Путь к xioca/bot/events.py (по умолчанию: xioca/bot/events.py)",
    )
    args = parser.parse_args()
    path = Path(args.events_file).expanduser().resolve()

    if not path.is_file():
        print(f"ОШИБКА: файл не найден: {path}", file=sys.stderr)
        return 2

    source = path.read_text(encoding="utf-8")
    if NEW in source:
        print("Уже применено: callback xcap: разрешён.")
        return 0

    if source.count(OLD) != 1:
        print(
            "ОШИБКА: ожидаемая проверка доступа не найдена ровно один раз. "
            "Файл не изменён; проверьте версию Xioca.",
            file=sys.stderr,
        )
        return 3

    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = path.with_name(path.name + f".bak-{stamp}")
    shutil.copy2(path, backup)

    updated = source.replace(OLD, NEW, 1)
    path.write_text(updated, encoding="utf-8")
    print(f"Готово: {path}")
    print(f"Резервная копия: {backup}")
    print("Разрешены только callback с префиксом xcap:; остальные ограничения сохранены.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
