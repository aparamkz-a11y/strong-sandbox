"""Правило совместимости процессов DBOS (core/recovery.py).

Версия приложения постоянная (recovery.APP_VERSION), поэтому после обновления ядра DBOS доигрывает идущие процессы
на НОВОМ коде по записанным результатам шагов. Отсюда правило: правка кода процесса (@DBOS.workflow) не меняет
порядок шагов у уже идущих процессов. Новый шаг — только под DBOS.patch (образец ниже); иначе — новая версия
приложения и перенос ждущих процессов в том же PR.

Сторож правила — отпечаток исходников всех процессов (tests/workflows.fingerprint): изменился код любого процесса —
тест падает, пока отпечаток не обновлён (STRONG_FINGERPRINT_WRITE=1). В описании коммита — «порядок шагов
не менялся» или какой DBOS.patch добавлен.
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PRINT = ROOT / "tests" / "workflows.fingerprint"


def _workflows() -> dict[str, str]:
    """Процессы (@DBOS.workflow) и всё, что они вызывают, кроме шагов (@DBOS.step): эти функции задают порядок
    шагов. Вызовы ищутся по имени в том же модуле и как «модуль.функция» по модулям core."""
    mods, steps = {}, set()
    for f in sorted((ROOT / "core").glob("*.py")):
        src = f.read_text()
        funcs = {n.name: n for n in ast.parse(src).body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        mods[f.stem] = (src, funcs)
        for name, node in funcs.items():
            if any(".step" in ast.unparse(d) or ".transaction" in ast.unparse(d) for d in node.decorator_list):
                steps.add((f.stem, name))
    todo = [(m, n) for m, (_, funcs) in mods.items() for n, node in funcs.items()
            if any("DBOS.workflow" in ast.unparse(d) for d in node.decorator_list)]
    seen = set()
    while todo:
        m, n = todo.pop()
        if (m, n) in seen or (m, n) in steps:
            continue
        seen.add((m, n))
        for c in ast.walk(mods[m][1][n]):
            if not isinstance(c, ast.Call):
                continue
            fn = c.func
            if isinstance(fn, ast.Name) and fn.id in mods[m][1]:
                todo.append((m, fn.id))
            elif isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name) and fn.value.id in mods \
                    and fn.attr in mods[fn.value.id][1]:
                todo.append((fn.value.id, fn.attr))
    return {f"core/{m}.py:{n}": hashlib.sha256(ast.get_source_segment(mods[m][0], mods[m][1][n]).encode())
            .hexdigest()[:16] for m, n in seen}


def test_workflow_sources_match_fingerprint():
    now = _workflows()
    text = "".join(f"{k} {v}\n" for k, v in sorted(now.items()))
    if os.environ.get("STRONG_FINGERPRINT_WRITE") == "1":
        PRINT.write_text(text)
    was = dict(line.split() for line in PRINT.read_text().splitlines() if line.strip())
    changed = sorted(k for k in set(now) | set(was) if now.get(k) != was.get(k))
    assert not changed, (
        "Изменился код процессов DBOS: " + ", ".join(changed) + ". Порядок шагов у идущих процессов менять нельзя: "
        "новый шаг — под DBOS.patch (tests/test_workflow_rules.py), иначе новая версия приложения и перенос "
        "в том же PR. Затем STRONG_FINGERPRINT_WRITE=1 pytest tests/test_workflow_rules.py и в описании коммита: "
        "«порядок шагов не менялся» или какой DBOS.patch добавлен.")


SAMPLE = r'''
import json, os, sys, time
from dbos import DBOS, SetWorkflowID
db, phase = sys.argv[1], sys.argv[2]
DBOS(config={"name": "sample", "system_database_url": f"sqlite:///{db}", "application_version": "sample-1"})

@DBOS.step()
def a(): return "a"

@DBOS.step()
def c(): return "c"

@DBOS.step()
def b(): return "b"

@DBOS.workflow()
def flow():
    out = [a()]
    if phase == "new" and DBOS.patch("sample-new-step"):   # новый шаг — только под DBOS.patch
        out.append(c())
    DBOS.recv("go", timeout_seconds=120)
    out.append(b())
    return out

DBOS.launch()
if phase == "old":                     # «старый код»: процесс дошёл до ожидания, ядро остановили
    with SetWorkflowID("w-old"):
        DBOS.start_workflow(flow)
    for _ in range(400):
        if len(DBOS.list_workflow_steps("w-old")) >= 2:
            break
        time.sleep(0.05)
    os._exit(0)
DBOS.send("w-old", "go", topic="go")   # «новый код»: тот же процесс поднят после перезапуска
old = DBOS.retrieve_workflow("w-old").get_result()
with SetWorkflowID("w-new"):
    h = DBOS.start_workflow(flow)
DBOS.send("w-new", "go", topic="go")
print(json.dumps({"old": old, "new": h.get_result()}), flush=True)
os._exit(0)
'''


def test_patch_sample_running_workflow_keeps_old_step_order(tmp_path):
    """Образец: процесс, начатый на старом коде, после перезапуска на новом доигрывает прежний порядок шагов;
    новый процесс идёт с новым шагом."""
    script = tmp_path / "sample.py"
    script.write_text(SAMPLE)
    db = tmp_path / "s.sqlite"
    env = dict(os.environ, PYTHONPATH="")
    subprocess.run([sys.executable, str(script), str(db), "old"], check=True, timeout=120, env=env, cwd=tmp_path)
    r = subprocess.run([sys.executable, str(script), str(db), "new"], check=True, timeout=180, env=env, cwd=tmp_path,
                       capture_output=True, text=True)
    res = json.loads(r.stdout.strip().splitlines()[-1])
    assert res == {"old": ["a", "b"], "new": ["a", "c", "b"]}
