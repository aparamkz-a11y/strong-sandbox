#!/bin/bash
# STRONG · T-0009, запуск 3: почему исполнитель счёл команды отклонёнными. Только чтение, запуск от root.
# Итог — /var/lib/strong/selftest/t9-check.txt (root:strong-build, 640). Базы открываются только на чтение
# (mode=ro), файлы — только обычные и без перехода по ссылкам; pickle не распаковывается (только поиск текста).
set -eu
umask 077
OUT=/var/lib/strong/selftest/t9-check.txt
python3 -I - > "$OUT" <<'EOF'
import base64, glob, json, os, sqlite3, stat, time

A, B = 1796505810, 1796505870          # 2026-12-05 21:23:30–21:24:30 UTC: T-0009, запуск 3 (exec1)
hm = lambda t: time.strftime("%H:%M:%S", time.gmtime(t))


def read_regular(path, limit=50_000_000):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
            raise OSError("не обычный файл или слишком большой")
        data = b""
        while chunk := os.read(fd, 1 << 20):
            data += chunk
        return data
    finally:
        os.close(fd)


print("== 1. Журнал хука exec1: T-0009, запуск 3 (записи целиком)")
try:
    for line in read_regular("/var/log/strong/actions-exec1.log").decode(errors="replace").splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict) and e.get("task") == "T-0009" and A <= e.get("ts", 0) <= B:
            print(json.dumps(e, ensure_ascii=False)[:3000])
except OSError as e:
    print("не прочитан:", e)

print("== 2. Ответ роли T-0009-exec3 (файл out, если остался)")
try:
    d = json.loads(read_regular("/var/lib/strong/out/exec1/T-0009-exec3.json"))
    for k in ("ok", "error", "error_text", "num_turns", "seconds", "denials"):
        print(k, ":", json.dumps(d.get(k), ensure_ascii=False)[:1500])
    print("result :", str(d.get("result", ""))[:4000])
except (OSError, ValueError) as e:
    print("нет или не прочитан:", type(e).__name__)

print("== 3. Базы ядра: шаги процесса T-0009 с текстом об отказе (поиск текста, без распаковки)")
NEEDLES = ["отклон", "denied", "permission", "разрешени", "не запускался"]
for db in sorted(glob.glob("/var/lib/strong/core/*.sqlite")):
    try:
        c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        if "operation_outputs" not in tables:
            continue
        cols = [r[1] for r in c.execute("PRAGMA table_info(operation_outputs)")]
        print("база", os.path.basename(db), "| столбцы:", cols)
        for row in c.execute("SELECT * FROM operation_outputs"):
            r = dict(zip(cols, row))
            if "T-0009" not in str(r.get("workflow_uuid", "")):
                continue
            out = r.get("output") or ""
            raw = out.encode() if isinstance(out, str) else bytes(out)
            blobs = [raw]
            try:
                blobs.append(base64.b64decode(raw, validate=True))
            except Exception:
                pass
            for blob in blobs:
                text = blob.decode(errors="replace")
                hits = [n for n in NEEDLES if n in text]
                if hits:
                    print("-----", r.get("workflow_uuid"), "шаг", r.get("function_id"), r.get("function_name"),
                          "| длина", len(text), "| найдено:", hits)
                    i = min(text.find(n) for n in hits)
                    print(text[max(0, i - 1500):i + 1500])
                    break
        c.close()
    except sqlite3.Error as e:
        print(os.path.basename(db), "не прочитана:", e)
EOF
chown root:strong-build "$OUT"
chmod 640 "$OUT"
echo "готово: $OUT"
