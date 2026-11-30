"""Проверка, что код проекта соберётся на Python 3.11 (Railway), хотя локально 3.12.
Запуск из корня проекта: python -X utf8 tests/check_py311.py

1) compile() с feature_version=(3, 11) — ловит синтаксис новее 3.11 (кроме f-строк).
2) Обход AST: у каждого выражения внутри f-строки смотрим исходный текст —
   обратный слэш и повторное использование тех же кавычек разрешены только с 3.12
   (PEP 701), и флаг feature_version их НЕ ловит.
3) Комментарий (#) внутри выражения f-строки — тоже только 3.12.
4) Грубый поиск API стандартной библиотеки, которых нет в 3.11.
"""
import ast
import pathlib
import re
import sys

ROOT = pathlib.Path(sys.argv[1]) if len(sys.argv) > 1 else pathlib.Path(__file__).resolve().parent.parent
SKIP = {".venv", "__pycache__", ".git"}

NEW_API = [
    r"itertools\.batched", r"\bbatched\(", r"typing\.override", r"from typing import .*\boverride\b",
    r"Path\.walk\(", r"\.walk\(\)", r"sys\.monitoring", r"calendar\.Month\b", r"calendar\.Day\b",
    r"\btype\s+\w+\s*=", r"def \w+\[", r"class \w+\[",
]

problems = []
files = [p for p in ROOT.rglob("*.py") if not (set(p.relative_to(ROOT).parts) & SKIP)]
for path in files:
    src = path.read_text(encoding="utf-8")
    rel = path.relative_to(ROOT)
    try:
        tree = ast.parse(src, filename=str(rel), feature_version=(3, 11))
    except SyntaxError as e:
        problems.append(f"{rel}:{e.lineno}: синтаксис новее 3.11: {e.msg}")
        continue
    lines = src.splitlines(keepends=True)
    for node in ast.walk(tree):
        if not isinstance(node, ast.JoinedStr):
            continue
        outer = ast.get_source_segment(src, node) or ""
        # кавычка f-строки: пропускаем префикс (f, rf, fr, F...)
        m = re.match(r"[rRfFbBuU]*('''|\"\"\"|'|\")", outer)
        quote = m.group(1) if m else ""
        for value in node.values:
            if not isinstance(value, ast.FormattedValue):
                continue
            expr = ast.get_source_segment(src, value.value) or ""
            if "\\" in expr:
                problems.append(f"{rel}:{value.lineno}: обратный слэш внутри выражения f-строки: {expr!r}")
            if quote and len(quote) == 1 and quote in expr:
                problems.append(f"{rel}:{value.lineno}: те же кавычки ({quote}) внутри f-строки: {expr!r}")
            if "#" in expr and not re.search(r"(['\"]).*#.*\1", expr):
                problems.append(f"{rel}:{value.lineno}: комментарий внутри выражения f-строки: {expr!r}")
            # спецификатор формата тоже может содержать выражения
            if value.format_spec is not None:
                spec = ast.get_source_segment(src, value.format_spec) or ""
                if "\\" in spec:
                    problems.append(f"{rel}:{value.lineno}: обратный слэш в формате f-строки: {spec!r}")
    for pattern in NEW_API:
        for mm in re.finditer(pattern, src):
            line_no = src.count("\n", 0, mm.start()) + 1
            problems.append(f"{rel}:{line_no}: возможно API/синтаксис 3.12+: {mm.group(0)!r}")

print(f"проверено файлов: {len(files)}")
if problems:
    print("ПРОБЛЕМЫ:")
    for p in problems:
        print("  " + p)
    sys.exit(1)
print("OK: несовместимостей с 3.11 не найдено")
